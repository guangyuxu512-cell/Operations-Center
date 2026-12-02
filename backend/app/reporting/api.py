"""Explicit per-group AI status, independent of individual business tasks."""
from datetime import UTC, datetime, timedelta
import re
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import Field, StrictStr, field_validator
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

    @field_validator('actor_id', 'actor_name')
    @classmethod
    def valid_actor(cls, value):
        if value is not None and (not value.strip() or _SENSITIVE.search(value) or _OPAQUE.search(value)
                or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise ValueError('AI 标识或名称无效')
        return value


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
    request_hash = digest(body.model_dump(mode='json', by_alias=True))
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
    sequence = state.state_sequence + 1
    payload = {'schemaVersion':'1.0', 'eventId':event_id, 'eventType':'group.status', 'source':SOURCE,
        'occurredAt':now.isoformat(), 'subject':{'type':'group','id':group.id},
        'group':{'id':group.id,'name':group.name}, 'actor':{'id':body.actor_id,'name':body.actor_name},
        'status':body.status, 'detail':{'stateSequence':sequence,
        'leaseUntil':(now+timedelta(seconds=body.ttl_seconds)).isoformat()}}
    enqueue(svc.session, payload, request_sha256=request_hash,
            ordering_key=group.id+':'+body.actor_id, state_sequence=sequence)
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
