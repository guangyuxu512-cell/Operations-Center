"""Receive task-bound Worker results without storing a shop session."""
from hashlib import sha256
import json
import math
import re
import time
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.selection.models import SelectionDispatch


router = APIRouter(prefix='/internal/worker/v1', tags=['worker-selection-results'])
_MAX_BODY = 3 * 1024 * 1024 + 8192
_SENSITIVE_KEYS = {'cookie', 'cookies', 'authorization', 'token', 'password', 'secret', 'session', 'sessionid'}


class Terminal(BaseModel):
    model_config = ConfigDict(extra='forbid')
    status: Literal['success', 'failed']
    result: dict[str, Any] | None = None
    error_code: str | None = Field(default=None, pattern=r'^[A-Z][A-Z0-9_]{2,63}$')
    error_message: str | None = Field(default=None, max_length=500)

    @model_validator(mode='after')
    def validate_status(self):
        if self.status == 'success' and (self.result is None or self.error_code is not None or self.error_message is not None):
            raise ValueError('invalid success')
        if self.status == 'failed' and (self.error_code is None or self.error_message is None):
            raise ValueError('invalid failure')
        return self


def _safe_origin(value: str | None) -> str:
    try:
        parsed = urlsplit(value or '')
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.port not in (None, 443)
                or re.fullmatch(r'(?:/[A-Za-z0-9_-]+)*/?', parsed.path) is None
                or len(value or '') > 2048):
            raise ValueError('invalid origin')
    except ValueError:
        raise HTTPException(503, '中控连接未配置') from None
    return (value or '').rstrip('/')


def _reject_sensitive_keys(value: Any) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if str(key).lower() in _SENSITIVE_KEYS:
                raise ValueError('sensitive result field')
            _reject_sensitive_keys(child)
    elif isinstance(value, list):
        for child in value:
            _reject_sensitive_keys(child)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError('invalid numeric result')


async def _context(request: Request, task_id: UUID, authorization: str, device_id: UUID, *,
                   skill_id='douyin.compass_selection', operations=('categories', 'rank', 'basic')) -> dict:
    settings = request.app.state.settings
    origin = _safe_origin(settings.center_origin)
    transport = getattr(request.app.state, 'center_transport', None)
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False, transport=transport) as client:
            response = await client.get(origin + f'/api/v1/worker/tasks/{task_id}/selection-delivery-context',
                                        headers={'Authorization': authorization, 'X-Device-ID': str(device_id)})
    except (httpx.HTTPError, OSError):
        raise HTTPException(503, '中控连接不可用') from None
    if response.status_code in (401, 403, 404):
        raise HTTPException(403, '设备或任务未获授权')
    if response.status_code != 200:
        raise HTTPException(503, '中控暂时无法确认任务')
    try:
        context = response.json()
        if (not isinstance(context, dict) or context.get('task_id') != str(task_id)
                or context.get('device_id') != str(device_id)
                or _safe_origin(context.get('origin')) != _safe_origin(settings.public_origin)
                or context.get('skill_id', 'douyin.compass_selection') != skill_id
                or context.get('operation') not in operations):
            raise ValueError('invalid context')
        UUID(context['correlation_id'])
        if not isinstance(context.get('local_shop_id'), str) or not isinstance(context.get('platform_shop_id'), str):
            raise ValueError('invalid shop')
        return context
    except (ValueError, TypeError, KeyError):
        raise HTTPException(503, '中控任务信息无效') from None


def _session(request: Request):
    with request.app.state.database.session() as session:
        yield session


async def worker_transaction(session: Session, operation, *args, **kwargs):
    """Run the whole synchronous transaction off the event loop, including commit."""
    def write():
        try:
            with session.begin():
                if session.get_bind().dialect.name == 'postgresql':
                    # Bound a contended lock below the workstation's 15s HTTP deadline.
                    session.execute(text("SET LOCAL lock_timeout = '5s'"))
                return operation(session, *args, **kwargs)
        except OperationalError as exc:
            if getattr(exc.orig, 'sqlstate', None) in ('55P03', '40P01'):
                # 409 would discard the workstation's durable receipt. 503 retains it.
                raise HTTPException(503, '任务记录忙，请稍后重试原请求') from None
            raise

    return await run_in_threadpool(write)


def apply_selection_result(session: Session, task_id: UUID, device_id: UUID, context: dict,
                           terminal: Terminal, digest: str) -> None:
    """Apply a verified receipt; the caller owns the encompassing transaction."""
    result = terminal.result
    if terminal.status == 'success' and (
            result is None or set(result) != {'kind', 'operation', 'platform_shop_id', 'data'}
            or result['kind'] != 'douyin.compass_selection' or result['operation'] != context['operation']
            or result['platform_shop_id'] != context['platform_shop_id'] or not isinstance(result['data'], dict)):
        raise HTTPException(422, '选品结果与任务不一致')
    if terminal.status == 'failed' and result is not None:
        if (set(result) - {'kind', 'http_status', 'platform_code'}
                or result.get('kind') != 'douyin.compass_selection'):
            raise HTTPException(422, '选品失败结果无效')
        code = result.get('platform_code')
        if code is not None and not (type(code) is int or isinstance(code, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', code)):
            raise HTTPException(422, '选品失败结果无效')
    dispatch = session.scalar(select(SelectionDispatch).where(
        SelectionDispatch.id == context['correlation_id']).with_for_update())
    if dispatch is None:
        # Task creation can finish before the creating transaction commits.
        raise HTTPException(503, '选品任务登记尚未完成')
    if (dispatch.device_id != str(device_id) or dispatch.local_shop_id != context['local_shop_id']
            or dispatch.platform_shop_id != context['platform_shop_id'] or dispatch.operation != context['operation']
            or dispatch.center_task_id not in (None, str(task_id))):
        raise HTTPException(403, '设备或任务未获授权')
    if dispatch.payload_sha256 is not None:
        if dispatch.payload_sha256 != digest:
            raise HTTPException(409, '选品回执与已有结果不一致')
    else:
        if dispatch.state not in ('creating', 'pending', 'running'):
            raise HTTPException(409, '选品任务状态已变化')
        dispatch.center_task_id = str(task_id)
        dispatch.state = terminal.status
        dispatch.result = result
        dispatch.payload_sha256 = digest
        dispatch.error_code = terminal.error_code
        # Retain only this reviewed, fixed signal. Arbitrary platform or Worker
        # messages remain discarded and never become an automatic retry rule.
        permission_denied = (terminal.status == 'failed' and context['operation'] == 'basic'
            and terminal.error_code == 'PLATFORM_BUSINESS_REJECTED'
            and isinstance(result, dict) and str(result.get('platform_code')) == '600002'
            and terminal.error_message == '平台返回无权限')
        dispatch.error_message = ('平台返回无权限' if permission_denied else '设备选品未完成') if terminal.status == 'failed' else None
        dispatch.updated_at = int(time.time())


@router.post('/selection-results/{task_id}')
async def receive_selection_result(task_id: UUID, request: Request, response: Response,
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
        if len(body) > _MAX_BODY:
            raise HTTPException(413, '选品结果过大')
    try:
        terminal = Terminal.model_validate_json(body)
        _reject_sensitive_keys(terminal.result)
    except (ValueError, ValidationError, RecursionError):
        raise HTTPException(422, '选品结果格式无效') from None
    context = await _context(request, task_id, authorization, device_id)
    digest = sha256(body).hexdigest()
    try:
        await worker_transaction(session, apply_selection_result, task_id, device_id, context, terminal, digest)
    except IntegrityError:
        raise HTTPException(409, '选品任务已关联其他回执') from None
    response.headers['Cache-Control'] = 'no-store'
    return {'task_id': str(task_id), 'accepted': True, 'payload_sha256': digest}
