"""Device-authenticated claim, renewal and receipt for Operations tasks."""
import hashlib
import hmac
import re
import time
from dataclasses import replace
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.rpa_queue import recheck
from app.sourcing import jiancent, jiancent_pool
from app.selection.center_client import CenterClient, CenterError
from app.selection.schemas import Input
from app.rpa_queue.models import RpaRetryReceipt, RpaTask
from app.rpa_queue.service import QueueConflict, claim as claim_task, current, pending_state, renew as renew_task
from app.selection.worker_delivery import Terminal, _reject_sensitive_keys, _safe_origin, _session, apply_selection_result, worker_transaction
from app.store_products.worker_delivery import apply_store_result
from app.marketing.delivery import apply_marketing_result
from app.warehouse.delivery import apply_warehouse_result


router = APIRouter(prefix='/internal/worker/v1/direct', tags=['operations-direct-worker'])
MAX_BODY = 10 * 1024 * 1024


def _identity(authorization: str | None, device_header: str | None) -> tuple[UUID, str, str]:
    if not authorization or not authorization.startswith('Bearer '):
        raise HTTPException(401, '设备认证无效')
    token = authorization[7:]
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,256}', token):
        raise HTTPException(401, '设备认证无效')
    try:
        device_id = UUID(device_header or '')
    except (ValueError, TypeError):
        raise HTTPException(401, '设备认证无效') from None
    return device_id, token, hashlib.sha256(token.encode('utf-8')).hexdigest()


def _attempt(value: str | None) -> int:
    if not value or not re.fullmatch(r'[1-9][0-9]{0,8}', value):
        raise HTTPException(422, '任务尝试次数无效')
    return int(value)


async def _authenticate(request: Request, device_id: UUID, token: str, *,
                        workstation: tuple[UUID, int] | None = None) -> None:
    try:
        origin = _safe_origin(request.app.state.settings.center_origin)
        transport = getattr(request.app.state, 'center_transport', None)
        async with httpx.AsyncClient(timeout=8, follow_redirects=False, trust_env=False, transport=transport) as client:
            path = '/api/v1/workstations/identity' if workstation else '/api/v1/worker/provisioning'
            params = {'instance_id': str(workstation[0]), 'generation': workstation[1]} if workstation else None
            response = await client.get(origin + path, params=params,
                headers={'Authorization': f'Bearer {token}', 'X-Device-ID': str(device_id), 'Cache-Control': 'no-store'})
        if workstation and response.status_code == 409:
            raise HTTPException(409, '工作站状态已过期')
        if response.status_code in (401, 403, 404):
            raise HTTPException(403, '设备未获授权')
        if response.status_code != 200 or 'no-store' not in response.headers.get('cache-control', '').lower():
            raise HTTPException(503, '设备身份暂不可用')
        payload = response.json()
        if (not isinstance(payload, dict) or payload.get('device_id') != str(device_id)
                or payload.get('device_enabled') is not True):
            raise HTTPException(403, '设备未获授权')
    except HTTPException:
        raise
    except (httpx.HTTPError, OSError, ValueError, TypeError):
        raise HTTPException(503, '设备身份暂不可用') from None


def _workstation(instance, generation):
    try:
        if not generation or not re.fullmatch(r'[1-9][0-9]{0,18}', generation) or int(generation) > 2**63 - 1:
            raise ValueError
        return (UUID(instance or ''), int(generation))
    except (ValueError, TypeError):
        raise HTTPException(422, '工作站实例无效') from None


class VerifiedShop(Input):
    local: str = Field(pattern=r'^[\w-]{1,160}$')
    platform: jiancent.ID
    searchable: bool = Field(default=True, strict=True)


class VerifiedPool(Input):
    sequence: int = Field(strict=True, ge=1, le=2**53 - 1)
    shops: list[VerifiedShop]


@router.post('/jiancent/pool')
async def report_pool(request: Request, response: Response, session: Annotated[Session, Depends(_session)]):
    settings = request.app.state.settings
    headers = request.headers
    device, token, _ = _identity(headers.get('Authorization'), headers.get('X-Device-ID'))
    scope = jiancent_pool.pilot(settings, background=True)
    if not scope or scope.items is not None:
        raise HTTPException(404, '当前未启用工作站动态店铺池')
    if str(device) not in (scope.device, scope.peer_device) or headers.get('X-Executor-Kind') != 'workstation':
        raise HTTPException(403, '设备未获授权')
    # Keep the standby inventory fresh under its own device ID. The claim path
    # still uses the single primary specified in settings.
    if str(device) == scope.peer_device:
        scope = replace(scope, device=str(device), shops=(), peer_device=None)
    binding = _workstation(headers.get('X-Workstation-Instance'), headers.get('X-Workstation-Generation'))
    await _authenticate(request, device, token, workstation=binding)
    try:
        report = VerifiedPool.model_validate(await request.json())
    except (ValueError, TypeError):
        raise HTTPException(422, '店铺池快照无效') from None
    pairs = [(s.local, s.platform) for s in report.shops]
    if len({a for a, _ in pairs}) != len(pairs) or len({b for _, b in pairs}) != len(pairs):
        raise HTTPException(422, '店铺绑定重复')
    if pairs:
        center = CenterClient(settings, transport=getattr(request.app.state, 'center_transport', None))
        try:
            inventory = await center.workstation_bindings(scope.device)
        except CenterError:
            raise HTTPException(503, '暂无法核对工作站绑定') from None
        pairs = [pair for pair in pairs if pair in inventory]
    empty = {s.platform for s in report.shops if not s.searchable}
    accepted = await worker_transaction(session, jiancent_pool.publish, scope, str(binding[0]),
                                        binding[1], report.sequence, pairs, int(time.time()), empty)
    if not accepted:
        raise HTTPException(409, '工作站快照已过期')
    response.headers['Cache-Control'] = 'no-store'
    return dict(sequence=report.sequence, shopCount=len(pairs))


@router.post('/claim')
async def claim(request: Request, response: Response, session: Annotated[Session, Depends(_session)],
                authorization: str | None = Header(default=None),
                device: str | None = Header(default=None, alias='X-Device-ID'),
                executor: str | None = Header(default=None, alias='X-Executor-Kind'),
                instance: str | None = Header(default=None, alias='X-Workstation-Instance'),
                generation: str | None = Header(default=None, alias='X-Workstation-Generation'),
                jiancent_shop: str | None = Header(default=None, alias='X-Jiancent-Shadow-Shop'),
                capability: str | None = Header(default=None, alias='X-Operations-Capability'),
                capability_version: str | None = Header(default=None, alias='X-Operations-Capability-Version')):
    if not request.app.state.settings.direct_rpa_enabled:
        raise HTTPException(404, '接口不存在')
    device_id, token, digest = _identity(authorization, device)
    if executor not in (None, 'workstation'):
        raise HTTPException(422, '执行端类型无效')
    # Marketing capability is workstation-only (v2 gift, v3 single-discount).
    # Warehouse writes ride merchant_products v2 on either executor kind;
    # executors that do not declare it never see pending_wh tasks.
    if capability == 'douyin.marketing':
        capability_ok = executor == 'workstation' and capability_version in (None, '2', '3')
    elif capability == 'douyin.merchant_products':
        capability_ok = capability_version == '2'
    else:
        capability_ok = capability is None and capability_version is None
    if not capability_ok:
        raise HTTPException(422, '执行端能力无效')
    workstation = None
    if executor == 'workstation':
        if not request.app.state.settings.native_workstation_operations_enabled:
            return Response(status_code=204, headers={'Cache-Control': 'no-store'})
        workstation = _workstation(instance, generation)
    elif instance is not None or generation is not None:
        raise HTTPException(422, '工作站实例无效')
    await _authenticate(request, device_id, token, workstation=workstation)
    # A cut-over device must not let the old process take newly queued work.
    # Existing attempts can still renew and deliver through their unchanged APIs.
    if (executor is None and request.app.state.settings.native_workstation_operations_enabled
            and str(device_id) in request.app.state.settings.native_workstation_only_devices):
        return Response(status_code=204, headers={'Cache-Control': 'no-store'})
    gift = executor == 'workstation' and capability == 'douyin.marketing' and capability_version in ('2', '3')
    single = executor == 'workstation' and capability == 'douyin.marketing' and capability_version == '3'
    warehouse = capability == 'douyin.merchant_products' and capability_version == '2'
    coupon = single and request.headers.get('X-Operations-Product-Coupon') == '1'
    task = await worker_transaction(session, claim_task, str(device_id), digest,
                      allow_marketing=executor == 'workstation' and capability == 'douyin.marketing',
                      allow_gift=gift, allow_single=single, allow_coupon=coupon, allow_warehouse=warehouse,
                      workstation=executor == 'workstation',
                      jiancent_direct=executor == 'workstation' and request.headers.get('X-Jiancent-Mode') == 'direct-v1',
                      jiancent_shop=jiancent.claim_scope(request.app.state.settings, str(device_id), jiancent_shop,
                                                        request.headers.get('X-Jiancent-Results'), workstation,
                                                        request.headers.get('X-Jiancent-Pool-Sequence')))
    response.headers['Cache-Control'] = 'no-store'
    if coupon:
        response.headers['X-Operations-Product-Coupon'] = '1'
    if gift or warehouse:
        response.headers['X-Operations-Capability-Version'] = capability_version
    return task if task else Response(status_code=204, headers=dict(response.headers))


@router.post('/{task_id}/renew')
async def renew(task_id: UUID, response: Response, session: Annotated[Session, Depends(_session)],
                authorization: str | None = Header(default=None),
                device: str | None = Header(default=None, alias='X-Device-ID'),
                attempt: str | None = Header(default=None, alias='X-Operations-Attempt')):
    device_id, _, digest = _identity(authorization, device)
    try:
        until = await worker_transaction(session, renew_task, str(task_id), str(device_id), digest, _attempt(attempt))
    except QueueConflict:
        raise HTTPException(409, '任务已失效') from None
    response.headers['Cache-Control'] = 'no-store'
    return {'lease_until': datetime.fromtimestamp(until, UTC).isoformat()}


@router.post('/{task_id}/result')
async def receive(task_id: UUID, request: Request, response: Response,
                  session: Annotated[Session, Depends(_session)],
                  authorization: str | None = Header(default=None),
                  device: str | None = Header(default=None, alias='X-Device-ID'),
                  attempt: str | None = Header(default=None, alias='X-Operations-Attempt')):
    device_id, _, credential_hash = _identity(authorization, device)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY:
            raise HTTPException(413, '结果过大')
    try:
        terminal = Terminal.model_validate_json(body)
        _reject_sensitive_keys(terminal.result)
    except (ValueError, ValidationError, RecursionError):
        raise HTTPException(422, '结果格式无效') from None
    digest = hashlib.sha256(body).hexdigest()
    try:
        await worker_transaction(session, _save_receipt, task_id, device_id, credential_hash,
                                 _attempt(attempt), terminal, digest, request.app.state.settings)
    except QueueConflict:
        raise HTTPException(409, '任务已失效') from None
    except IntegrityError:
        raise HTTPException(409, '任务回执冲突') from None
    response.headers['Cache-Control'] = 'no-store'
    return {'task_id': str(task_id), 'accepted': True, 'payload_sha256': digest}


def _save_receipt(session, task_id, device_id, credential_hash, attempt_number, terminal, digest, settings):
    # Serialize duplicate receipts, even when the task has since been
    # reassigned or a newer attempt is already running.
    task = session.scalar(select(RpaTask).where(RpaTask.id == str(task_id)).with_for_update())
    receipt = session.get(RpaRetryReceipt, (str(task_id), attempt_number))
    if receipt is not None:
        if (receipt.device_id != str(device_id)
                or not hmac.compare_digest(receipt.credential_hash, credential_hash)
                or not hmac.compare_digest(receipt.payload_sha256, digest)):
            raise HTTPException(409, '结果与已有回执不一致')
    else:
        task = current(session, str(task_id), str(device_id), credential_hash, attempt_number,
                       allow_done=True, allow_expired=True)
    if receipt is not None:
        pass
    elif task.payload_sha256 is not None:
        if task.payload_sha256 != digest:
            raise HTTPException(409, '结果与已有回执不一致')
    elif task.kind == 'jiancent':
        jiancent.accept(session, task, terminal)
        task.state, task.payload_sha256 = 'done', digest
        task.finished_at = task.updated_at = int(time.time())
        if task.request.get('protocol') == 'pool-v1':
            from app.sourcing.jiancent_route import received
            received(session, task, terminal, settings)
    elif task.pace_scope == recheck.RECHECK:
        now = int(time.time())
        session.add(RpaRetryReceipt(task_id=task.id, attempt=attempt_number, device_id=task.device_id,
            credential_hash=credential_hash, payload_sha256=digest, created_at=now))
        recheck.accept(session, task, terminal, now)
    elif (terminal.status == 'failed' and terminal.error_code == 'SIGNER_UNAVAILABLE'
          and task.kind != 'warehouse'
          and not (task.kind == 'marketing'
                   and task.request.get('operation') in ('add', 'create', 'remove'))):
        # No platform request has occurred. Keep the same dispatch and
        # shop; remember this receipt before safely making it claimable.
        now = int(time.time())
        delay = min(300, 15 * (2 ** min(attempt_number - 1, 5)))
        session.add(RpaRetryReceipt(task_id=str(task_id), attempt=attempt_number,
            device_id=str(device_id), credential_hash=credential_hash,
            payload_sha256=digest, created_at=now))
        task.state = pending_state(task.kind, task.request)
        task.credential_hash, task.lease_until, task.updated_at = None, now + delay, now
    else:
        context = {'correlation_id': task.dispatch_id, 'operation': task.request.get('operation'),
                   'product_id': task.request.get('product_id'),
                   'local_shop_id': task.local_shop_id, 'platform_shop_id': task.platform_shop_id}
        if task.kind == 'selection':
            apply_selection_result(session, task_id, device_id, context, terminal, digest)
        elif task.kind == 'store':
            apply_store_result(session, task_id, device_id, context, terminal, digest)
        elif task.kind in ('marketing', 'warehouse'):
            # A late original receipt and its verification take the same
            # locks in the same order. Never reopen a settled run.
            previous = (session.get(RpaTask, recheck.recheck_id(task), with_for_update=True)
                        if task.state == 'done' else None)
            run = recheck.locked_run(session, task)
            if not (task.state == 'done' and run and run.state == 'resolved'):
                started = run.updated_at if run else None
                apply = apply_marketing_result if task.kind == 'marketing' else apply_warehouse_result
                apply(session, device_id, context, terminal)
                if run and run.state == 'unknown':
                    recheck.schedule(session, task, run, started, int(time.time()),
                                     terminal=terminal, previous=previous)
                elif previous and previous.state == 'done':
                    previous.lease_until = None
        else:
            raise HTTPException(409, '任务类型无效')
        task.state, task.payload_sha256 = 'done', digest
        task.finished_at = task.updated_at = int(time.time())
