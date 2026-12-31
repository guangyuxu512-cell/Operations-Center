"""Receipts from the product library's own, scoped AI workflow. No business writes."""
import time
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy import select

from app import ledger_types as types
from app.ledger_rules import Strict
from app.reporting.models import ReportingOutbox
from app.selection.service import DomainError
from app.sourcing.ledger_logs import link_product
from app.task_ledger import Task, TaskType, advance, current, registration

Ref = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
Kind = Annotated[str, Field(pattern=r'^pl_[0-9a-f]{32}$')]


class Define(types.Define):
    actorRef: Ref


class Edit(types.Edit):
    actorRef: Ref


class Event(Strict):
    eventId: str = Field(pattern=r'^[a-zA-Z0-9._:-]{1,128}$')
    taskId: UUID
    kind: Kind
    productId: str = Field(pattern=r'^(?:[a-zA-Z][a-zA-Z0-9_-]{1,63}:)?[0-9]{8,}$', max_length=128)
    groupId: UUID | None
    actorRef: Ref
    attemptId: UUID
    sequence: int = Field(strict=True, ge=1)
    ruleVersion: int = Field(strict=True, ge=1)
    observedAt: int = Field(strict=True, gt=0)
    state: Literal['running', 'retry', 'review', 'completed', 'failed']
    step: str
    leaseUntil: int | None = Field(None, strict=True, gt=0)
    previousTaskId: UUID | None = None
    outcome: str | None = None
    reason: Literal['system', 'network', 'missing_data', 'rule', 'rejected', 'verify', 'expired',
                    'unconfirmed', 'conflict'] | None = None
    evidenceSha256: Ref | None = None


def permitted(policy, principal, source):
    return (principal.groups is None and principal.has('ledger.read')
            and policy.productReporters.get(source) == ('master' if principal.master else principal.token_id))


def definitions(session, source, kind):
    query = select(TaskType).where(TaskType.name_key.startswith(f'product:{source}:', autoescape=True))
    if kind:
        query = query.where(TaskType.kind == kind)
    rows = session.scalars(query.order_by(TaskType.name_key))
    return [dict(kind=row.kind, **row.definition) for row in rows if row.kind.startswith('pl_')]


def _new(session, source, body, key):
    if body.sequence != 1 or body.state != 'running':
        raise DomainError(409, '请先补传原领取事件')
    # Pin an acknowledged version, including an outbox arriving after a rule edit.
    definition = session.scalar(select(ReportingOutbox.payload).where(
        ReportingOutbox.ordering_key == 'ledger-type:' + body.kind,
        ReportingOutbox.state_sequence == body.ruleVersion, ReportingOutbox.state == 'recorded').limit(1))
    if not definition or definition['source'] != source or definition['objectType'] != 'product':
        raise DomainError(409, '商品库任务类型或版本不匹配')
    if current(session, body.kind, 'product', body.productId, source):
        raise DomainError(409, '本轮仍有未结任务')
    previous = str(body.previousTaskId) if body.previousTaskId else None
    history = select(Task.id).where(Task.kind == body.kind, Task.source_scope == source,
                                    Task.object_type == 'product', Task.object_id == body.productId,
                                    Task.shop_id == '', Task.origin == 'product-ai')
    if previous:
        prior = session.get(Task, previous)
        valid = prior and prior.closed_at is not None and (prior.source_scope, prior.kind, prior.object_id,
                 prior.origin) == (source, body.kind, body.productId, 'product-ai')
        if prior is None:  # A retained ACK can still identify a retired, completed round.
            ack = session.scalar(select(ReportingOutbox.payload).where(
                ReportingOutbox.ordering_key == 'ledger:' + previous, ReportingOutbox.state == 'recorded')
                .order_by(ReportingOutbox.state_sequence.desc()).limit(1))
            valid = (ack and ack.get('state') in ('completed', 'failed') and ack.get('source') == source
                     and ack.get('kind') == body.kind and ack.get('productId') == body.productId)
        if not valid or session.scalar(history.where(Task.detail['previousTaskId'].as_string() == previous).limit(1)):
            raise DomainError(409, '请先核对返工的上一轮结果')
    elif session.scalar(history.limit(1)):
        raise DomainError(409, '请回读原任务，返工需使用上一轮编号')
    task = registration(kind=body.kind, window=None, object_type='product', object_id=body.productId,
                        group=str(body.groupId or ''), origin='product-ai', now=body.observedAt,
                        step=definition['steps'][0], event=key)
    task.id, task.source_scope, task.rule_version = str(body.taskId), source, body.ruleVersion
    task.detail = dict(steps=definition['steps'], outcomes=definition['outcomes'],
                       typeName=definition['label'], completion=definition['completion'],
                       productLibraryId=body.productId)
    if previous:
        task.detail['previousTaskId'] = previous
    task.sequence = 0
    session.add(task)
    return task


def apply(session, source, body, key):
    now = int(time.time())
    task = session.get(Task, str(body.taskId), with_for_update=True)
    if task is None:
        task = _new(session, source, body, key)
    elif ((task.origin, task.source_scope, task.kind, task.object_id, task.rule_version)
            != ('product-ai', source, body.kind, body.productId, body.ruleVersion)
            or task.detail.get('previousTaskId') != (str(body.previousTaskId) if body.previousTaskId else None)
            or task.closed_at is not None or task.sequence + 1 != body.sequence):
        raise DomainError(409, '请核对商品、任务或补传缺失事件')
    steps, attempt = task.detail['steps'], str(body.attemptId)
    if (body.observedAt < (task.progress_at or task.created_at) or body.observedAt > now + 60
            or body.step not in steps or steps.index(body.step) < steps.index(task.step)):
        raise DomainError(409, '任务步骤或时间不一致')
    renewed = task.sequence > 0 and task.attempt_id != attempt
    if renewed:
        if body.state != 'running' or (task.lease_until or 0) > body.observedAt:
            raise DomainError(409, '当前领取未到期')
    elif task.sequence and (task.state != 'running' or task.detail['actorRef'] != body.actorRef
                            or body.observedAt >= task.lease_until):
        raise DomainError(409, '领取已过期或持有人不符')
    if ((body.state == 'running') != bool(body.leaseUntil) or (body.leaseUntil is not None
            and body.leaseUntil <= body.observedAt)
            or (body.state in ('failed', 'retry', 'review')) != bool(body.reason)
            or (body.state != 'running') != bool(body.evidenceSha256)
            or (body.state == 'completed') != (body.outcome is not None)
            or body.state == 'completed' and (body.step != steps[-1] or body.outcome not in task.detail['outcomes'])):
        raise DomainError(422, '领取、结果或核验证据不完整')
    changed = not task.sequence or renewed or body.state != task.state or body.step != task.step
    task.group_id = str(body.groupId or '')
    task.attempt_id, task.lease_until = attempt, body.leaseUntil
    task.detail = {**task.detail, 'actorRef': body.actorRef}
    advance(task, body.observedAt, body.state, body.step, body.reason,
            evidence={'digest': body.evidenceSha256} if body.evidenceSha256 else None,
            retries=task.retries + int(renewed), force=True)
    if task.sequence != body.sequence:
        raise DomainError(409, '上报序号不连续')
    if task.finished_at is not None:
        task.result_type, task.closed_at = 'executed', now
        task.detail = {**task.detail, 'outcome': body.outcome}
    if changed:
        link_product(session, task, attempt)
    return task
