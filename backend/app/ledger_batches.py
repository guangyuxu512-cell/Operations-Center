"""Fixed membership and per-item reservations inside the existing task ledger."""
import time
from uuid import UUID, uuid4

from pydantic import Field, model_validator
from sqlalchemy import func, or_, select, text

from app.ledger_recovery import pending_links
from app.ledger_rules import SOURCE, SOURCING, Strict
from app.reporting.events import digest
from app.reporting.models import ReportingOutbox
from app.selection.models import Candidate
from app.selection.service import DomainError
from app.task_ledger import Task, advance, registration, visible_state

LEASE_SECONDS = 600


class Reservation(Strict):
    eventId: str = Field(pattern=r'^[a-zA-Z0-9._:-]{1,128}$')


class BatchRequest(Reservation):
    groupId: UUID
    kind: str = Field(pattern=r'^[a-z][a-z0-9_-]{0,39}$')
    size: int = Field(strict=True, ge=1, le=500)
    objectIds: list[UUID] | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode='after')
    def unique_members(self):
        if self.objectIds is not None and not (len(set(self.objectIds)) == len(self.objectIds) == self.size):
            raise ValueError('商品编号必须唯一且与批量相符')
        return self


def create(session, body, rule, window, key, now):
    from app import ledger_actions as actions
    gid = str(body.groupId)
    query = select(Candidate.id).where(Candidate.group_id == gid)
    if body.objectIds is not None:
        query = query.where(Candidate.id.in_([str(i) for i in body.objectIds]))
    # One ordered snapshot. A concurrent move cannot replace a selected object.
    ids = session.scalars(query.order_by(Candidate.selected_at.desc(), Candidate.id)
                          .limit(body.size).with_for_update()).all()
    if len(ids) != body.size:
        raise DomainError(409, '分组内商品与要求不符，请重新核对清单')
    if session.scalar(pending_links(body.kind).where(
            ReportingOutbox.payload['candidate'].as_string().in_(ids)).limit(1)):
        raise DomainError(409, '商品有待补记的执行记录，请稍后重试')
    scope = select(Task).where(
        Task.kind == body.kind, Task.source_scope == SOURCE, Task.object_type == 'candidate',
        Task.shop_id == '')
    existing = {t.object_id: t for t in session.scalars(scope.where(Task.object_id.in_(ids), Task.closed_at.is_(None))
        .order_by(Task.object_id).with_for_update())}
    automatic = body.kind in actions.KINDS and actions.enabled(session)
    # A late batch ID is not a new business round. Explicit rework already has
    # an open child to adopt. Never silently shrink a fixed batch.
    if automatic and len(existing) < len(ids) and session.scalar(scope.with_only_columns(Task.id).where(
            Task.object_id.in_(set(ids) - existing.keys()), Task.origin == 'execution',
            Task.closed_at.is_not(None)).limit(1)):
        raise DomainError(409, '清单含已自动记账的商品，请先回读原任务。定价返工请指定原任务号')
    parent = registration(kind=body.kind, window=window, object_type='batch', object_id=key,
                          group=gid, origin='batch', now=now, step='batch', event=key)
    parent.rule_version = rule.version
    outcomes = list(rule.outcomes)
    if body.kind == SOURCING and 'rejected' in outcomes and 'no_source' not in outcomes:
        outcomes.append('no_source')  # A specific business decision, not a technical failure.
    parent.detail = dict(size=len(ids), outcomes=outcomes, **rule.snapshot())
    session.add(parent)
    for cid in ids:
        child = existing.get(cid)
        if child is None:
            child = registration(kind=body.kind, window=window, object_type='candidate', object_id=cid,
                                 group=gid, origin='external', now=now, step=rule.steps[0], event=key)
            child.rule_version = rule.version
            if automatic:
                child.detail['businessReceipt'] = True
            session.add(child)
        else:
            # Adopt only untouched registrations. Never turn actual work back into an AI claim.
            if (child.batch_id or child.group_id != gid or child.state != 'pending' or child.created_at > now
                    or child.rule_version != rule.version or child.sequence != 1
                    or child.detail.get('sourceJobs') or child.detail.get('evidence')
                    or child.origin not in ('external', 'entry', 'baseline', 'reconciled')
                    or child.detail.get('steps', list(rule.steps)) != list(rule.steps)
                    or child.detail.get('goal', rule.outcomes[0]) not in rule.outcomes):
                raise DomainError(409, '清单与已有批次、规则或执行冲突，整批未创建')
            child.origin, child.step = 'external', rule.steps[0]
        child.batch_id = parent.id
        child.detail = {**child.detail, **rule.snapshot()}
    session.flush()
    saved = session.scalars(select(Task.object_id).where(Task.batch_id == parent.id)).all()
    if sorted(saved) != sorted(ids):
        raise DomainError(503, '批次清单回读不一致')
    return parent


def summary(session, parent):
    outcome = Task.detail['outcome'].as_string()
    status = visible_state(int(time.time()))
    counts = session.execute(select(status, outcome, func.count()).where(
        Task.batch_id == parent.id).group_by(status, outcome))
    states, outcomes = {}, {}
    for state, result, n in counts:
        states[state] = states.get(state, 0) + n
        if state == 'completed' and result:
            outcomes[result] = outcomes.get(result, 0) + n
    total = parent.detail['size']
    if sum(states.values()) != total:
        raise DomainError(409, '批次明细不完整，请核实')
    finished = states.get('completed', 0) + states.get('failed', 0)
    phase = 'completed' if finished == total else ('pending' if states.get('pending') == total else 'running')
    return dict(taskId=parent.id, kind=parent.kind, groupId=parent.group_id, total=total,
                ruleVersion=parent.rule_version, steps=parent.detail['steps'],
                allowedOutcomes=parent.detail['outcomes'], states=states, outcomes=outcomes,
                finished=finished, remaining=total-finished, progressPercent=finished*100//total, state=phase,
                **{k: parent.detail[k] for k in ('typeName', 'completion') if k in parent.detail})


def finish(session, task, now):
    """Called inside the result transaction. Serialize just the final completeness check."""
    if not task.batch_id:
        return
    task.lease_until = None
    session.flush()
    parent = session.get(Task, task.batch_id, with_for_update=True, populate_existing=True)
    count = session.scalar(select(func.count()).where(Task.batch_id == parent.id,
        Task.state.in_(('completed', 'failed')), Task.closed_at.is_not(None)))
    if count == parent.detail['size']:
        at = max(now, parent.progress_at or parent.created_at)
        advance(parent, at, 'completed', 'batch')
        parent.closed_at = at


def record_decision(session, task, decision, now, deleted=False):
    if deleted:
        task.origin, task.lease_until = 'execution', None
        advance(task, now, 'review', task.step, 'missing_data')
    elif decision in ('approved', 'ready', 'rejected'):
        parent = session.get(Task, task.batch_id)
        task.origin, task.lease_until = 'execution', None
        if decision not in parent.detail['outcomes']:
            advance(task, now, 'review', task.step, 'rule')
            return
        advance(task, now, 'completed', decision)
        task.detail = {**task.detail, 'outcome': decision}
        task.closed_at = now
        finish(session, task, now)


def begin_write(session, claim_key=None):
    # SQLite lacks FOR UPDATE. Acquire its writer lock before reading the claim or its receipt.
    if session.get_bind().dialect.name == 'sqlite' and not session.connection().connection.driver_connection.in_transaction:
        session.execute(text('BEGIN IMMEDIATE'))
    elif claim_key and session.get_bind().dialect.name == 'postgresql':
        # An HTTP retry of this exact claim waits for its ACK even on the last item.
        session.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))'),
                        {'key': 'ledger-claim:' + claim_key})


def reserve(session, parent, principal, now):
    available = select(Task).join(Candidate, Candidate.id == Task.object_id).where(
        Task.batch_id == parent.id, Task.origin == 'external',
        Task.state.in_(('pending', 'retry', 'running')),
        or_(Task.lease_until.is_(None), Task.lease_until <= now),
        Task.object_id.not_in(pending_links(parent.kind)))
    if principal.groups is not None:
        available = available.where(Candidate.group_id.in_(principal.groups))
    task = session.scalar(available.order_by(Task.object_id).limit(1)
                          .with_for_update(of=(Candidate, Task), skip_locked=True))
    if task is None:
        return
    if task.closed_at is not None or parent.closed_at is not None:
        raise DomainError(409, '批次状态与明细不一致，请先核实')
    if task.lease_until or task.state == 'retry':
        task.retries += 1
    task.attempt_id, task.lease_until = str(uuid4()), now + LEASE_SECONDS
    task.detail = {**task.detail, 'holder': holder(principal)}
    advance(task, now, 'running', task.step, force=True)
    if parent.state == 'pending':
        # Competing first claims must not race a terminal update.
        parent = session.get(Task, parent.id, with_for_update=True, populate_existing=True)
        if parent.state == 'pending':
            advance(parent, now, 'running', 'batch')
    return task


def holder(principal):
    return digest('master' if principal.master else principal.token_id)


def verify_holder(task, principal, attempt, now):
    resolving = principal.master and task.state == 'review'
    if task.attempt_id != str(attempt) or (not resolving and task.detail.get('holder') != holder(principal)):
        raise DomainError(409, '该件未由本次领取，请重新查询')
    if task.state != 'review' and (task.lease_until or 0) <= now:
        raise DomainError(409, '本次领取已过期，请重新查询')


def update_lease(task, body, now):
    if body.state in ('review', 'retry'):
        # Review is a durable no-replay fence. Only a verified retry can re-enter the queue.
        task.lease_until = None
    elif body.state == 'running':
        if body.step == task.step:
            raise DomainError(409, '重复进度不能续期')
        task.lease_until = now + LEASE_SECONDS
