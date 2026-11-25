"""Explicit, idempotent handoff to the existing browser collection service."""
import re
import time
from uuid import uuid4

import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.config import Settings
from app.security.scoped_tokens import Principal
from app.selection.models import CollectionSubmission
from app.selection.service import DomainError, SelectionService
from app.selection.worker_delivery import _safe_origin


_TASK_ID = re.compile(r'^[0-9a-f]{32}$')
_ITEM_STATES = {'queued', 'collecting', 'pending_save', 'checking', 'creating', 'pending_verify',
                'verifying', 'saved', 'exists', 'skipped', 'failed', 'uncertain'}
_TASK_STATES = {'queued', 'running', 'completed', 'attention'}


def _read(row):
    return {'id': row.id, 'candidateId': row.candidate_id, 'taskId': row.collector_task_id,
            'state': row.state, 'itemStatus': row.item_status, 'productLibraryId': row.product_library_id,
            'errorCode': row.error_code, 'updatedAt': row.updated_at}


def _authorized_candidate(service: SelectionService, principal: Principal, candidate_id: str):
    candidate = service.candidate(principal, candidate_id)
    group = service.group(principal, candidate.group_id)
    if group.purpose != 'ready':
        raise DomainError(409, '请先将商品移入待采集分组')
    return candidate


async def _request(settings: Settings, method: str, path: str, *, body=None, transport=None):
    if not settings.collector_enabled or not settings.collector_submit_token:
        raise DomainError(503, '采集服务尚未接入')
    token = settings.collector_submit_token
    if len(token) > 4096 or any(char in token for char in '\r\n\0'):
        raise DomainError(503, '采集服务配置无效')
    try:
        origin = _safe_origin(settings.collector_origin)
        async with httpx.AsyncClient(timeout=15, trust_env=False, follow_redirects=False, transport=transport) as client:
            response = await client.request(method, origin + '/collector-api/v1' + path,
                headers={'Authorization': 'Bearer ' + token}, json=body)
    except (httpx.HTTPError, OSError):
        raise DomainError(503, '采集服务暂不可用') from None
    except HTTPException:
        raise DomainError(503, '采集服务地址无效') from None
    if response.status_code in (401, 403):
        raise DomainError(503, '采集服务授权不可用')
    if response.status_code not in (200, 202):
        raise DomainError(503, '采集服务未确认请求')
    try:
        return response.json()
    except ValueError:
        raise DomainError(503, '采集服务返回无效') from None


def _apply(row: CollectionSubmission, value, product_id: str):
    if (not isinstance(value, dict) or not isinstance(value.get('taskId'), str)
            or not _TASK_ID.fullmatch(value['taskId']) or value.get('status') not in _TASK_STATES
            or value.get('requestId') != 'ops-' + row.id or not isinstance(value.get('items'), list)
            or len(value['items']) != 1):
        raise DomainError(503, '采集服务返回无效')
    item = value['items'][0]
    if (not isinstance(item, dict) or item.get('productId') != product_id
            or item.get('status') not in _ITEM_STATES or row.collector_task_id not in (None, value['taskId'])):
        raise DomainError(503, '采集服务返回的商品不匹配')
    cloud_id = item.get('cloudProductId')
    if cloud_id is not None and (not isinstance(cloud_id, str) or len(cloud_id) > 128):
        raise DomainError(503, '采集服务返回无效')
    row.collector_task_id, row.state = value['taskId'], value['status']
    row.item_status, row.product_library_id = item['status'], cloud_id or None
    row.error_code, row.updated_at = None, int(time.time())


async def submit(service: SelectionService, principal: Principal, candidate_id: str,
                 settings: Settings, *, transport=None):
    if not settings.collector_enabled:
        raise DomainError(503, '采集服务尚未接入')
    candidate = _authorized_candidate(service, principal, candidate_id)
    if not re.fullmatch(r'[0-9]{5,30}', candidate.product_id):
        raise DomainError(422, '商品 ID 不符合采集服务要求')
    session = service.session
    row = session.scalar(select(CollectionSubmission).where(CollectionSubmission.candidate_id == candidate.id))
    if row is None:
        now = int(time.time())
        row = CollectionSubmission(id=str(uuid4()), candidate_id=candidate.id, state='submitting',
                                   created_at=now, updated_at=now)
        session.add(row)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            row = session.scalar(select(CollectionSubmission).where(CollectionSubmission.candidate_id == candidate.id))
            if row is None:
                raise DomainError(409, '采集请求状态冲突') from None
    if row.collector_task_id:
        return _read(row)
    value = await _request(settings, 'POST', '/tasks', transport=transport,
                           body={'requestId': 'ops-' + row.id, 'productIds': [candidate.product_id]})
    _apply(row, value, candidate.product_id)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise DomainError(409, '采集任务关联冲突') from None
    return _read(row)


async def status(service: SelectionService, principal: Principal, candidate_id: str,
                 settings: Settings, *, transport=None):
    candidate = service.candidate(principal, candidate_id)
    row = service.session.scalar(select(CollectionSubmission).where(CollectionSubmission.candidate_id == candidate.id))
    if row is None:
        raise DomainError(404, '该商品尚未提交采集')
    if row.collector_task_id and row.state != 'completed':
        task_id = row.collector_task_id
        value = await _request(settings, 'GET', '/tasks/' + task_id, transport=transport)
        # Another browser may have confirmed completion while this request was
        # in flight. Refresh under a row lock before applying an older reply.
        row = service.session.scalar(select(CollectionSubmission).where(CollectionSubmission.candidate_id == candidate.id)
            .with_for_update().execution_options(populate_existing=True))
        if row is None:
            raise DomainError(404, '该商品尚未提交采集')
        if row.collector_task_id != task_id:
            raise DomainError(409, '采集任务已变化，请刷新')
        if row.state == 'completed':
            return _read(row)
        _apply(row, value, candidate.product_id)
        service.session.commit()
    return _read(row)
