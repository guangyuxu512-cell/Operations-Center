"""Only existing facts. Never dispatch a job, refresh a session or repair a ledger row."""
from collections import Counter
from datetime import date, datetime, time
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import func, literal_column, select, true, tuple_
from sqlalchemy.orm import aliased

from app.ledger_recovery import RETRY
from app.reporting.models import ReportingOutbox
from app.rpa_queue.models import JiancentPoolSnapshot, RpaTask
from app.security.access import require_permission
from app.security.scoped_tokens import Principal
from app.selection.api import Service
from app.selection.execution import shop_changes
from app.selection.models import NativeCollectionJob, SelectionRun, SelectionSchedule, SelectionScheduleRun, Strategy
from app.selection.schedules import SHANGHAI
from app.selection.service import DomainError
from app.sourcing import jiancent_pool
from app.task_ledger import Task, visible_state

router = APIRouter(prefix='/api/v1/reporting', tags=['inspection'])


def _ledger(session, now, batches):
    # A completed item may still be in its group. closed_at alone is not its business state.
    state = visible_state(now, batches)
    dims = (Task.kind, state, Task.step, Task.reason)
    progress = func.coalesce(Task.progress_at, Task.created_at)
    live = select(Task.kind, state.label('state'), Task.step, Task.reason, Task.id, progress.label('last'),
        func.count().over(partition_by=dims).label('n'),
        func.row_number().over(partition_by=dims, order_by=(progress, Task.id)).label('rank')).where(
            Task.object_type != literal_column("'batch'"), Task.closed_at.is_(None),
            Task.state.in_(('pending', 'running', 'review', 'retry'))).subquery()
    rows = session.execute(select(live).where(live.c.rank == 1).order_by(live.c.last, live.c.id))
    groups = [dict(kind=r.kind, state=r.state, step=r.step, reason=r.reason, count=r.n,
                   oldestTaskId=r.id, oldestProgressAt=r.last) for r in rows]
    return dict(openCount=sum(g['count'] for g in groups), groups=groups)


def _selection(session, settings, start, end, now):
    s, o, r = SelectionSchedule, SelectionScheduleRun, SelectionRun
    enabled = session.execute(select(s.id, s.strategy_id, s.next_run_at, Strategy.enabled)
        .join(Strategy, Strategy.id == s.strategy_id)
        .where(s.enabled.is_(True), Strategy.deleted_at.is_(None)).order_by(s.next_run_at, s.id)).all()
    plans = [dict(scheduleId=p.id, strategyId=p.strategy_id, strategyEnabled=p.enabled, nextRunAt=p.next_run_at)
             for p in enabled]
    # Count occurrences, not shop dispatches. A successful send does not establish a successful run.
    # The existing unique index starts with schedule_id. Range-seek each schedule
    # (including disabled schedules with earlier runs) instead of scanning every previous day.
    if session.get_bind().dialect.name == 'postgresql':
        per_schedule = select(o).where(o.schedule_id == s.id, o.scheduled_for >= start,
            o.scheduled_for < end).order_by(o.scheduled_for).correlate(s).lateral()
        o = aliased(SelectionScheduleRun, per_schedule)
        join_on = true()
    else:
        join_on = (o.schedule_id == s.id) & (o.scheduled_for >= start) & (o.scheduled_for < end)
    rows = session.execute(select(o.schedule_id, o.scheduled_for, o.state.label('dispatch'), o.operations_run_id,
        o.error_code.label('dispatch_error'), r.state, r.error_code, r.updated_at, r.writeback_state,
        r.writeback_written, r.writeback_dup, r.writeback_failed, r.writeback_error)
        .select_from(s).join(o, join_on).outerjoin(r, r.id == o.operations_run_id)
        .order_by(o.scheduled_for, o.id)).all()
    changes = shop_changes(session, [row.operations_run_id for row in rows if row.operations_run_id])
    runs = []
    for row in rows:
        state = row.state or ('failed' if row.dispatch == 'failed' else 'unknown')
        runs.append(dict(scheduleId=row.schedule_id, scheduledFor=row.scheduled_for, runId=row.operations_run_id,
            state=state, updatedAt=row.updated_at, errorCode=row.error_code or row.dispatch_error,
            writebackState=row.writeback_state, written=row.writeback_written, duplicates=row.writeback_dup,
            writebackFailed=row.writeback_failed, writebackError=row.writeback_error,
            shopChanges=changes.get(row.operations_run_id, [])))
    return dict(schedulerEnabled=settings.local_schedule_enabled and settings.selection_enabled,
                enabledCount=len(plans), dueCount=sum(p.next_run_at is not None and p.next_run_at <= now for p in enabled),
                plans=plans, counts=dict(Counter(v['state'] for v in runs)), runs=runs)


def _queues(session):
    c, r, out = NativeCollectionJob, RpaTask, ReportingOutbox
    # Keep predicates compatible with the same partial indexes as the native polling loops.
    result = []
    for model, kind, where in (
        (c, None, c.state.in_([literal_column("'queued'"), literal_column("'running'"),
                               literal_column("'processing_images'")])),
        (r, r.kind, r.state.in_(('pending', 'pending_v2', 'pending_v3', 'pending_wh', 'pending_jc', 'running'))),
        (out, None, out.state.in_(('pending', 'conflict', RETRY))),
    ):
        dims = (model.state, kind) if kind is not None else (model.state,)
        query = select(*dims, func.count().label('n'), func.min(model.created_at).label('oldest'))
        for row in session.execute(query.where(where).group_by(*dims).order_by(*dims)):
            source = row.kind if kind is not None else ('collection' if model is c else 'reporting')
            result.append(dict(kind=source, state=row.state, count=row.n, oldestAt=row.oldest))
    return result


def _pool(session, settings, now):
    try:
        scope = jiancent_pool.pilot(settings)
    except DomainError:
        return dict(status='invalid_config', observedAt=None, slots=None)
    if not scope:
        return dict(status='not_configured', observedAt=None, slots=None)
    observed = None
    if scope.items is None:
        snapshot = session.get(JiancentPoolSnapshot, scope.device)
        if snapshot is None or snapshot.batch_id != scope.batch:
            return dict(status='unknown', observedAt=None, slots=None)
        observed = snapshot.updated_at
        if not 0 <= now - observed < jiancent_pool.FRESH:
            return dict(status='stale', observedAt=observed, slots=None)
        scope = jiancent_pool.live(session, scope, now)
        if scope.snapshot is None:
            return dict(status='unknown', observedAt=observed, slots=None)
    slots = jiancent_pool.availability(session, scope, now, direct=True)
    return dict(status='live' if observed is not None else 'configured', observedAt=observed,
                slots=[dict(slot, shopId=shop) for slot, (_, shop) in zip(slots, scope.shops, strict=True)])


def _read(response: Response, svc: Service,
          principal: Annotated[Principal, Depends(require_permission('inspection.read'))]):
    if principal.groups is not None:
        raise HTTPException(403, '分组授权不能读取全局巡检')
    session = svc.session
    if session.get_bind().dialect.name == 'postgresql':
        session.connection(execution_options={'isolation_level': 'REPEATABLE READ', 'postgresql_readonly': True})
    response.headers['Cache-Control'] = 'no-store'
    return session


@router.get('/inspection', summary='全局巡检事实，只读')
def inspect_operations(request: Request, day: date, session=Depends(_read)):
    settings = request.app.state.settings
    now = int(datetime.now(SHANGHAI).timestamp())
    start = int(datetime.combine(day, time.min, tzinfo=SHANGHAI).timestamp())
    return dict(schemaVersion='1.0', asOf=now, day=day,
                ledger=_ledger(session, now, settings.ledger_batches),
                selection=_selection(session, settings, start, start + 86400, now),
                queues=_queues(session), imageSearch=_pool(session, settings, now))


@router.get('/inspection/ledger', summary='逐笔巡检所有保留的账本记录，含父子任务')
def inspect_ledger(request: Request, session=Depends(_read), ledgerTaskId: UUID | None = None,
                   kind: str | None = Query(None, min_length=1, max_length=40),
                   shopId: str | None = Query(None, min_length=1, max_length=40),
                   objectId: str | None = Query(None, min_length=1, max_length=160),
                   start: int | None = Query(None, ge=0, le=2147483647),
                   end: int | None = Query(None, ge=0, le=2147483647),
                   cursor: str | None = Query(None, max_length=50), limit: int = Query(50, ge=1, le=100)):
    now = int(datetime.now(SHANGHAI).timestamp())
    # A list page must not load every task's raw evidence and event trail.
    history = Task.detail['trail'] if ledgerTaskId else literal_column('NULL')
    query = select(Task.id, Task.batch_id, Task.kind, Task.origin, Task.source_scope, Task.group_id,
        Task.shop_id, Task.object_type, Task.object_id, Task.step, Task.reason, Task.result_type, Task.sequence,
        Task.retries, Task.owner_window, Task.created_at, Task.progress_at, Task.finished_at, Task.closed_at,
        Task.lease_until, Task.detail['outcome'].as_string().label('outcome'), history.label('history'),
        visible_state(now, request.app.state.settings.ledger_batches).label('state'))
    for col, value in ((Task.id, ledgerTaskId), (Task.kind, kind), (Task.object_id, objectId), (Task.shop_id, shopId)):
        if value is not None:
            query = query.where(col == str(value))
    if shopId is not None:
        # Keep the partial shop/time index usable even for generic prepared plans.
        query = query.where(Task.shop_id != literal_column("''"))
    if start is not None and end is not None and start >= end:
        raise HTTPException(422, '起始时间应早于结束时间')
    if start is not None:
        query = query.where(Task.created_at >= start)
    if end is not None:
        query = query.where(Task.created_at < end)
    if cursor is not None:
        try:
            stamp, key = cursor.split('.', 1)
            if not 0 <= int(stamp) <= 2147483647:
                raise ValueError
            query = query.where(tuple_(Task.created_at, Task.id) < (int(stamp), str(UUID(key))))
        except ValueError:
            raise HTTPException(422, '无效账本游标') from None
    rows = session.execute(query.order_by(Task.created_at.desc(), Task.id.desc()).limit(limit + 1)).all()
    items = [dict(ledgerTaskId=t.id, batchId=t.batch_id, kind=t.kind, origin=t.origin, source=t.source_scope,
                  groupId=t.group_id or None, shopId=t.shop_id or None, objectType=t.object_type, objectId=t.object_id,
                  state=t.state, step=t.step, reason=t.reason, resultType=t.result_type, outcome=t.outcome,
                  sequence=t.sequence, retries=t.retries, window=t.owner_window, createdAt=t.created_at,
                  lastProgressAt=t.progress_at, finishedAt=t.finished_at, closedAt=t.closed_at, leaseUntil=t.lease_until,
                  history=[{k: h.get(k) for k in ('at', 'seq', 'state', 'step', 'reason')}
                           for h in t.history or []] if ledgerTaskId else None)
             for t in rows[:limit]]
    last = rows[limit - 1] if len(rows) > limit else None
    return dict(schemaVersion='1.0', asOf=now, items=items,
                nextCursor=f'{last.created_at}.{last.id}' if last else None)
