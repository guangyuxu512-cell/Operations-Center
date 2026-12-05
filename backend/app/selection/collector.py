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
            'errorCode': row.error_code, 'message': row.message, 'relayMode': row.relay_mode, 'browserId': row.browser_id,
            'browserName': row.browser_name, 'updatedAt': row.updated_at}


def _authorized_candidate(service: SelectionService, principal: Principal, candidate_id: str):
    # Explicit collection is allowed while sourcing; it does not move a group
    # or confirm a supplier. The candidate's group scope still applies.
    return service.candidate(principal, candidate_id)


async def _request(settings: Settings, method: str, path: str, *, mode='legacy', body=None, transport=None):
    token = settings.collector_dispatch_token if mode == 'dispatch' else settings.collector_submit_token
    if not settings.collector_enabled or not token:
        raise DomainError(503, '采集服务尚未接入')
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
    if response.status_code == 409 and mode == 'dispatch':
        raise DomainError(409, '采集窗口或目标分组尚未就绪，请选择商品库分组或等待窗口上线')
    if response.status_code == 404 and mode == 'dispatch':
        raise DomainError(404, '指定采集窗口不存在')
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
    item_message, wait_reason = item.get('message', ''), value.get('waitReason', '')
    if (not isinstance(item_message, str) or len(item_message) > 300
            or not isinstance(wait_reason, str) or len(wait_reason) > 200):
        raise DomainError(503, '采集服务返回无效')
    message = '；'.join(part for part in (item_message, wait_reason) if part)[:300]
    browser_id, browser_name = value.get('browserId'), value.get('browserName')
    if ((browser_id is not None and (not isinstance(browser_id, str) or not _TASK_ID.fullmatch(browser_id)))
            or (browser_name is not None and (not isinstance(browser_name, str) or len(browser_name) > 120))):
        raise DomainError(503, '采集服务返回的窗口无效')
    if row.requested_browser_id and browser_id and row.requested_browser_id != browser_id:
        raise DomainError(503, '采集服务返回的窗口不匹配')
    if row.requested_group_id and value.get('groupId') not in (None, row.requested_group_id):
        raise DomainError(503, '采集服务返回的分组不匹配')
    updated = value.get('updatedAt')
    if updated is not None and (not isinstance(updated, int) or isinstance(updated, bool)):
        raise DomainError(503, '采集服务更新时间无效')
    if updated is not None and row.relay_updated_at is not None and updated < row.relay_updated_at:
        return
    row.collector_task_id, row.state = value['taskId'], value['status']
    row.item_status, row.product_library_id = item['status'], cloud_id or None
    row.message = re.sub(r'(?i)https?://\S+|bearer\s+\S+|pdc_[A-Za-z0-9_-]+', '[已隐藏]', message) or None
    row.browser_id, row.browser_name = browser_id, browser_name
    if updated is not None:
        row.relay_updated_at = updated
    row.error_code, row.updated_at = None, int(time.time())


def _report_result(session, candidate, row):
    if row.item_status not in ('saved', 'failed', 'skipped') or not row.collector_task_id:
        return
    from app.reporting.events import item_result
    state = {'saved':'completed', 'failed':'failed', 'skipped':'paused'}[row.item_status]
    item_result(session, candidate, 'collection.' + row.item_status,
                'collection:' + row.collector_task_id + ':' + row.item_status,
                status=state, detail={'relayMode':row.relay_mode, 'itemStatus':row.item_status})


async def _new_task_mode(settings: Settings, browser_id, group_id, transport):
    if not settings.collector_dispatch_token:
        if browser_id or group_id:
            raise DomainError(503, '采集多窗口调度尚未启用')
        return 'legacy'
    if browser_id or group_id or not settings.collector_submit_token:
        return 'dispatch'

    # Preserve the old single-window entry point only until a new plugin has
    # registered a heartbeat. Once upgraded, offline windows must never cause
    # silent fallback to a different browser or target group.
    result = await _request(settings, 'GET', '/dispatch/workers', mode='dispatch', transport=transport)
    if not isinstance(result, dict) or not isinstance(result.get('items'), list):
        raise DomainError(503, '采集窗口状态无效')
    for item in result['items']:
        if (not isinstance(item, dict) or 'lastSeen' not in item
                or (item['lastSeen'] is not None and type(item['lastSeen']) is not int)):
            raise DomainError(503, '采集窗口状态无效')
    return 'dispatch' if any(item['lastSeen'] is not None for item in result['items']) else 'legacy'


async def submit(service: SelectionService, principal: Principal, candidate_id: str,
                 settings: Settings, *, browser_id=None, group_id=None, retry=False, transport=None):
    if not settings.collector_enabled:
        raise DomainError(503, '采集服务尚未接入')
    if settings.native_collector_enabled:
        from app.selection.native_collector import submit as native_submit
        return native_submit(service, principal, candidate_id, browser_id=browser_id, group_id=group_id, retry=retry,
                             process_images=settings.capture_image_processing_enabled)
    if retry:
        raise DomainError(503, '当前采集模式不支持此重试方式')
    candidate = _authorized_candidate(service, principal, candidate_id)
    if not re.fullmatch(r'[0-9]{5,30}', candidate.product_id):
        raise DomainError(422, '商品 ID 不符合采集服务要求')
    session = service.session
    row = session.scalar(select(CollectionSubmission).where(CollectionSubmission.candidate_id == candidate.id))
    if row is None:
        mode = await _new_task_mode(settings, browser_id, group_id, transport)
        now = int(time.time())
        row = CollectionSubmission(id=str(uuid4()), candidate_id=candidate.id, state='submitting',
                                   relay_mode=mode, requested_browser_id=browser_id, requested_group_id=group_id,
                                   created_at=now, updated_at=now)
        session.add(row)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            row = session.scalar(select(CollectionSubmission).where(CollectionSubmission.candidate_id == candidate.id))
            if row is None:
                raise DomainError(409, '采集请求状态冲突') from None
    if ((browser_id and browser_id != row.requested_browser_id)
            or (group_id and group_id != row.requested_group_id)):
        if row.collector_task_id or row.error_code != 'ROUTING_REQUIRED':
            raise DomainError(409, '该商品已有采集任务，不能更改窗口或分组')
        row.requested_browser_id, row.requested_group_id = browser_id, group_id
        row.state, row.error_code, row.message = 'submitting', None, None
        session.commit()
    if row.collector_task_id:
        return _read(row)
    body = {'requestId': 'ops-' + row.id, 'productIds': [candidate.product_id]}
    if row.requested_browser_id:
        body['browserId'] = row.requested_browser_id
    if row.requested_group_id:
        body['groupId'] = row.requested_group_id
    path = '/dispatch/tasks' if row.relay_mode == 'dispatch' else '/tasks'
    try:
        value = await _request(settings, 'POST', path, mode=row.relay_mode, transport=transport, body=body)
    except DomainError as error:
        if error.status in (404, 409):
            row.state, row.error_code, row.message, row.updated_at = 'attention', 'ROUTING_REQUIRED', error.message, int(time.time())
            session.commit()
        raise
    _apply(row, value, candidate.product_id)
    _report_result(session, candidate, row)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise DomainError(409, '采集任务关联冲突') from None
    return _read(row)


async def status(service: SelectionService, principal: Principal, candidate_id: str,
                 settings: Settings, *, transport=None):
    if settings.native_collector_enabled:
        from app.selection.native_collector import status as native_status
        result = native_status(service, principal, candidate_id)
        if result is not None:
            return result
    candidate = service.candidate(principal, candidate_id)
    row = service.session.scalar(select(CollectionSubmission).where(CollectionSubmission.candidate_id == candidate.id))
    if row is None:
        raise DomainError(404, '该商品尚未提交采集')
    if row.collector_task_id and row.state != 'completed':
        task_id = row.collector_task_id
        path = ('/dispatch/tasks/' if row.relay_mode == 'dispatch' else '/tasks/') + task_id
        value = await _request(settings, 'GET', path, mode=row.relay_mode, transport=transport)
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
        _report_result(service.session, candidate, row)
        service.session.commit()
    return _read(row)


async def windows(principal: Principal, settings: Settings, *, service=None, transport=None):
    if settings.native_collector_enabled:
        from app.selection.native_collector import windows as native_windows
        if service is None:
            raise DomainError(503, '采集窗口服务不可用')
        return native_windows(service, principal)
    if principal.groups is not None:
        raise DomainError(403, '查看采集窗口需要全部分组范围')
    if not settings.collector_dispatch_token:
        raise DomainError(503, '采集多窗口调度尚未启用')
    result = await _request(settings, 'GET', '/dispatch/workers', mode='dispatch', transport=transport)
    if not isinstance(result, dict) or not isinstance(result.get('items'), list):
        raise DomainError(503, '采集窗口状态无效')
    return result
