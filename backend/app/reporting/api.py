"""Explicit per-group AI status, independent of individual business tasks."""
from datetime import UTC, datetime, timedelta
import re
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime, Field, StrictStr, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.reporting.events import SOURCE, digest, enqueue
from app.reporting.models import GroupActorState, ReportingOutbox
from app.security.access import require_permission
from app.security.scoped_tokens import Principal
from app.selection.api import Service
from app.selection.schemas import Input
from app.selection.service import DomainError

router = APIRouter(prefix='/api/v1/ai-workflow', tags=['ai-workflow'])
_SENSITIVE = re.compile(r'token|password|passwd|cookie|session|secret|credential|authorization|bearer|api.?key', re.I)
_OPAQUE = re.compile(r'[A-Za-z0-9_+/=-]{40,}')


class GroupStatus(Input):
    event_id: UUID = Field(alias='eventId')
    group_id: UUID = Field(alias='groupId')
    actor_id: Annotated[StrictStr, Field(min_length=1, max_length=128, alias='actorId')]
    actor_name: Annotated[StrictStr | None, Field(default=None, min_length=1, max_length=80, alias='actorName')]
    status: Literal['working','waiting','paused','idle','offline','unknown','completed','failed']
    ttl_seconds: int = Field(default=120, strict=True, ge=30, le=3600, alias='ttlSeconds')
    work_id: Annotated[StrictStr | None, Field(default=None, min_length=1, max_length=128, alias='workId')]
    activity: Annotated[StrictStr | None, Field(default=None, min_length=1, max_length=100)]
    completed_count: int | None = Field(default=None, strict=True, ge=0, le=2147483647, alias='completedCount')
    total_count: int | None = Field(default=None, strict=True, ge=0, le=2147483647, alias='totalCount')
    reason_code: Annotated[StrictStr | None, Field(default=None, pattern=r'^[A-Za-z0-9._:-]{1,64}$', alias='reasonCode')]
    observed_at: AwareDatetime | None = Field(default=None, alias='observedAt')

    @field_validator('actor_id', 'actor_name', 'work_id', 'activity')
    @classmethod
    def valid_actor(cls, value):
        if value is not None and (not value.strip() or _SENSITIVE.search(value) or _OPAQUE.search(value)
                or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise ValueError('AI 标识或名称无效')
        return value

    @model_validator(mode='after')
    def valid_progress(self):
        if (self.activity is not None or self.completed_count is not None or self.total_count is not None) and not self.work_id:
            raise ValueError('工作内容和进度需要工作编号')
        if (self.completed_count is None) != (self.total_count is None):
            raise ValueError('已处理数和总数必须同时提供')
        if self.completed_count is not None and self.completed_count > self.total_count:
            raise ValueError('已处理数不能超过总数')
        return self


def _request_digest(body: GroupStatus):
    # Preserve the original fingerprint for old senders, including retries
    # created before these optional fields existed.
    value = body.model_dump(mode='json', by_alias=True)
    for field, alias in (('work_id', 'workId'), ('activity', 'activity'),
                         ('completed_count', 'completedCount'), ('total_count', 'totalCount'),
                         ('reason_code', 'reasonCode'), ('observed_at', 'observedAt')):
        if field not in body.model_fields_set:
            value.pop(alias, None)
    return digest(value)


def _progress_detail(body: GroupStatus, previous, now: datetime):
    if not body.work_id:
        return {'reasonCode': body.reason_code} if body.reason_code is not None else {}
    previous = previous if isinstance(previous, dict) else {}
    prior = previous.get('detail', {})
    prior = prior if isinstance(prior, dict) and prior.get('workId') == body.work_id else {}
    detail = {'workId': body.work_id}
    activity_changed = 'activity' in body.model_fields_set and body.activity != prior.get('activity')
    for field, alias in (('activity', 'activity'), ('completed_count', 'completedCount'), ('total_count', 'totalCount')):
        value = getattr(body, field) if field in body.model_fields_set else (
            None if activity_changed and field in ('completed_count', 'total_count') else prior.get(alias))
        if value is not None:
            detail[alias] = value
    keys = ('activity', 'completedCount', 'totalCount')
    if any(key in detail for key in keys):
        changed = any(detail.get(key) != prior.get(key) for key in keys)
        detail['progressAt'] = now.isoformat() if changed or not prior.get('progressAt') else prior['progressAt']
    if body.reason_code is not None:
        detail['reasonCode'] = body.reason_code
    return detail


def _receipt(row):
    payload = row.payload
    return {'eventId':row.event_id, 'groupId':payload['group']['id'], 'actorId':payload['actor']['id'],
        'actorName':payload['actor'].get('name'), 'status':payload['status'],
        'stateSequence':payload['detail']['stateSequence'], 'occurredAt':payload['occurredAt'],
        'leaseUntil':payload['detail']['leaseUntil'],
        'delivery':'delivered' if row.state == 'sent' else 'conflict' if row.state == 'conflict' else 'pending'}


@router.post('/group-status')
def report_status(body: GroupStatus, svc: Service,
                  principal: Annotated[Principal, Depends(require_permission('ai.group_status.write'))]):
    if not principal.has('group.read'):
        raise DomainError(403, '需要分组读取权限')
    group = svc.group(principal, str(body.group_id))
    request_hash = _request_digest(body)
    event_id = str(body.event_id)
    prior = svc.session.get(ReportingOutbox, event_id)
    if prior is not None:
        if prior.request_sha256 != request_hash:
            raise DomainError(409, '事件编号已用于其他状态')
        return _receipt(prior)
    values = {'group_id':group.id, 'actor_id':body.actor_id, 'state_sequence':0}
    insert = pg_insert if svc.session.get_bind().dialect.name == 'postgresql' else sqlite_insert
    svc.session.execute(insert(GroupActorState).values(**values).on_conflict_do_nothing(
        index_elements=['group_id','actor_id']))
    state = svc.session.scalar(select(GroupActorState).where(GroupActorState.group_id == group.id,
        GroupActorState.actor_id == body.actor_id).with_for_update())
    # Recheck after the per-group actor lock for concurrent identical requests.
    prior = svc.session.get(ReportingOutbox, event_id, populate_existing=True)
    if prior is not None:
        if prior.request_sha256 != request_hash:
            raise DomainError(409, '事件编号已用于其他状态')
        return _receipt(prior)
    now = datetime.now(UTC)
    occurred = body.observed_at.astimezone(UTC) if body.observed_at is not None else now
    if occurred > now + timedelta(seconds=30):
        raise DomainError(422, '上报时间超过服务器时间，请核对设备时钟')
    if body.observed_at is not None and isinstance(state.receipt, dict):
        try:
            prior_time = datetime.fromisoformat(state.receipt['occurredAt'])
            if prior_time.tzinfo is None:
                raise ValueError('missing time zone')
        except (KeyError, TypeError, ValueError):
            raise DomainError(409, '现有上报时间无法核对') from None
        if occurred <= prior_time:
            raise DomainError(409, '已有同时间或更晚的上报，请核对后重试')
    sequence = state.state_sequence + 1
    progress = _progress_detail(body, state.receipt, occurred)
    payload = {'schemaVersion':'1.0', 'eventId':event_id, 'eventType':'group.status', 'source':SOURCE,
        'occurredAt':occurred.isoformat(), 'subject':{'type':'group','id':group.id},
        'group':{'id':group.id,'name':group.name}, 'actor':{'id':body.actor_id,'name':body.actor_name},
        'status':body.status, 'detail':{'stateSequence':sequence,
        'leaseUntil':(occurred+timedelta(seconds=body.ttl_seconds)).isoformat(), **progress}}
    if not enqueue(svc.session, payload, request_sha256=request_hash,
                   ordering_key=group.id+':'+body.actor_id, state_sequence=sequence):
        # Another actor committed after our initial lookup, before enqueue's existence check.
        svc.session.rollback()
        prior = svc.session.get(ReportingOutbox, event_id)
        if prior is None or prior.request_sha256 != request_hash:
            raise DomainError(409, '事件编号已用于其他状态')
        return _receipt(prior)
    state.state_sequence, state.event_id, state.receipt = sequence, event_id, payload
    try:
        svc.commit()
    except IntegrityError:
        # An identical event ID can race across different actor locks.
        # Re-read the winner without disclosing another actor's event.
        svc.session.rollback()
        prior = svc.session.get(ReportingOutbox, event_id)
        if prior is None:
            raise
        if prior.request_sha256 != request_hash:
            raise DomainError(409, '事件编号已用于其他状态') from None
        return _receipt(prior)
    return _receipt(svc.session.get(ReportingOutbox, event_id))


@router.get('/group-status')
def read_status(svc: Service, principal: Annotated[Principal, Depends(require_permission('ai.group_status.write'))],
                group_id: Annotated[UUID, Query(alias='groupId')],
                actor_id: Annotated[str, Query(min_length=1, max_length=128, alias='actorId')]):
    if not principal.has('group.read'):
        raise DomainError(403, '需要分组读取权限')
    svc.group(principal, str(group_id))
    state = svc.session.get(GroupActorState, (str(group_id), actor_id))
    row = svc.session.get(ReportingOutbox, state.event_id) if state and state.event_id else None
    if row is None:
        raise DomainError(404, '尚无分组状态')
    result = _receipt(row)
    lease = datetime.fromisoformat(result['leaseUntil'])
    result['leaseState'] = 'active' if lease > datetime.now(UTC) else 'unconfirmed'
    return result
