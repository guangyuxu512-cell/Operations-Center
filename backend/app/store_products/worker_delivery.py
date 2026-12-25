"""Receive one task-bound merchant page directly from its Worker."""
from hashlib import sha256
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.selection.worker_delivery import Terminal, _context, _reject_sensitive_keys, _session, worker_transaction
from app.store_products.models import StoreDispatch, StoreSync
from app.store_products.schemas import MerchantResult
from app.store_products.service import SKILL_ID, accept_page, fail_dispatch


router = APIRouter(prefix='/internal/worker/v1', tags=['worker-store-product-results'])


def apply_store_result(session: Session, task_id: UUID, device_id: UUID, context: dict,
                       terminal: Terminal, digest: str) -> None:
    """Apply one authenticated page within the caller's transaction."""
    try:
        result = MerchantResult.model_validate(terminal.result) if terminal.status == 'success' else None
        if terminal.status == 'failed' and terminal.result is not None:
            raise ValueError('unexpected failed result')
    except (ValueError, ValidationError, RecursionError):
        raise HTTPException(422, '商品结果格式无效') from None
    if result and result.platform_shop_id != context['platform_shop_id']:
        raise HTTPException(422, '商品结果与店铺不一致')
    dispatch = session.scalar(select(StoreDispatch).where(StoreDispatch.id == context['correlation_id']).with_for_update())
    if dispatch is None:
        raise HTTPException(503, '商品任务登记尚未完成')
    sync = session.scalar(select(StoreSync).where(StoreSync.id == dispatch.sync_id).with_for_update())
    if (sync is None or sync.device_id != str(device_id) or sync.local_shop_id != context['local_shop_id']
            or sync.platform_shop_id != context['platform_shop_id'] or dispatch.center_task_id not in (None, str(task_id))):
        raise HTTPException(403, '设备或任务未获授权')
    if dispatch.payload_sha256 is not None:
        if dispatch.payload_sha256 != digest:
            raise HTTPException(409, '商品回执与已有结果不一致')
    else:
        dispatch.center_task_id = str(task_id)
        if dispatch.state != 'superseded':
            if terminal.status == 'success':
                accept_page(session, sync, dispatch, result.data.data)
            elif sync.state in ('queued', 'running') and dispatch.state in ('creating', 'pending'):
                fail_dispatch(session, sync, dispatch, terminal.error_code)
            else:
                raise HTTPException(409, '商品同步状态已变化')
        dispatch.payload_sha256 = digest


@router.post('/store-product-results/{task_id}')
async def receive_store_products(task_id: UUID, request: Request, response: Response,
        session: Annotated[Session, Depends(_session)],
        authorization: Annotated[str | None, Header()] = None,
        device_header: Annotated[str | None, Header(alias='X-Device-ID')] = None):
    if (authorization is None or not authorization.startswith('Bearer ') or len(authorization) > 4096
            or any(char in authorization for char in '\r\n\0')):
        raise HTTPException(401, '设备认证无效')
    try:
        device_id = UUID(device_header or '')
    except (ValueError, TypeError):
        raise HTTPException(401, '设备认证无效') from None
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 10 * 1024 * 1024:
            raise HTTPException(413, '商品结果过大')
    try:
        terminal = Terminal.model_validate_json(body)
        _reject_sensitive_keys(terminal.result)
    except (ValueError, ValidationError, RecursionError):
        raise HTTPException(422, '商品结果格式无效') from None
    context = await _context(request, task_id, authorization, device_id, skill_id=SKILL_ID, operations=('list',))
    digest = sha256(body).hexdigest()
    await worker_transaction(session, apply_store_result, task_id, device_id, context, terminal, digest)
    response.headers['Cache-Control'] = 'no-store'
    return {'task_id': str(task_id), 'accepted': True, 'payload_sha256': digest}
