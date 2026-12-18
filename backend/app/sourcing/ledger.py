"""Window 13 pilot. Observe candidate facts only, never act on the business queue."""
import asyncio
from collections import defaultdict
import logging
import time
from uuid import uuid4

from sqlalchemy import and_, or_, select, text

from app.selection.models import Candidate, CapturedProduct, Group
from app.sourcing.models import SourcingJob
from app.sourcing.progress import AGENT_FRESH_SECONDS, GuestSnapshot, guest_snapshot
from app.task_ledger import Task, advance, current, expire, registration, shadow_write

KIND = 'sourcing'
WINDOW = 13
SCOPE = (Task.kind == KIND, Task.object_type == 'candidate', Task.owner_window == WINDOW)
INTERVAL = 10
log = logging.getLogger(__name__)


def _new(candidate_id, group, origin, now):
    return registration(kind=KIND, window=WINDOW, object_type='candidate', object_id=candidate_id,
                        group=group, origin=origin, step='intake', now=now, event=uuid4())


def _leave(task, now, discarded=False):
    if task.state != 'completed':
        if discarded:
            advance(task, now, 'completed', 'rejected')
        else:
            advance(task, now, 'review', 'moved', task.reason or 'no_decision', progress=False)
    task.left_at = now


def observe(session, candidate, *, previous=None, decision=None, deleted=False, discarded=False):
    """Called under the existing candidate lock. An exit ends one cycle, even within one second."""
    groups = session.info.get('sourcing_ledger_groups', ())
    if candidate.group_id not in groups and previous not in groups:
        return
    with shadow_write(session):
        now = int(time.time())
        task = current(session, KIND, 'candidate', candidate.id)
        if task and (deleted or task.group_id != candidate.group_id):
            _leave(task, now, discarded)
            task = None
        if deleted or candidate.group_id not in groups:
            return
        if task is None:
            origin = 'entry' if decision is None else 'reconciled'
            task = _new(candidate.id, candidate.group_id, origin, now)
            session.add(task)
        if decision in ('ready', 'approved', 'rejected'):
            advance(task, now, 'completed', decision)
        elif decision:
            advance(task, now, 'pending', 'judgment')


def reconcile(session, groups, now, baseline):
    """A bounded anti-join recovers missed entries, never dates old inventory as work."""
    member = and_(Task.kind == KIND, Task.object_type == 'candidate',
                  Task.object_id == Candidate.id, Task.left_at.is_(None))
    departed = session.scalars(select(Task).outerjoin(Candidate, Candidate.id == Task.object_id)
        .where(*SCOPE, Task.group_id.in_(groups), Task.left_at.is_(None),
               or_(Candidate.id.is_(None), Candidate.group_id != Task.group_id))
        .limit(500).with_for_update(of=Task, skip_locked=True)).all()
    for task in departed:
        _leave(task, now)
    missing = session.execute(select(Candidate.id, Candidate.group_id)
        .join(Group, Group.id == Candidate.group_id).outerjoin(Task, member)
        .where(Candidate.group_id.in_(groups), Group.purpose == 'sourcing', Task.id.is_(None))
        .limit(500).with_for_update(of=Candidate, skip_locked=True)).all()
    for cid, gid in missing:
        session.add(_new(cid, gid, 'baseline' if baseline else 'reconciled', now))
    session.flush()
    return len(missing)


def _jobs(session, groups, since):
    # Include outstanding work across midnight. Ignore copied terminal imports and older capture versions.
    job = SourcingJob
    active = job.state.in_(('running', 'queued', 'waiting'))
    recent = and_(job.worker_token_id.is_not(None), job.updated_at >= since)
    query = (select(job.candidate_id, job.id, job.offer_id, job.state, job.attempts, job.updated_at,
                    job.error_code, job.lease_until, job.worker_token_id.is_not(None).label('claimed'))
             .join(Task, Task.object_id == job.candidate_id)
             .join(CapturedProduct, CapturedProduct.candidate_id == job.candidate_id)
             .where(*SCOPE, Task.group_id.in_(groups), Task.left_at.is_(None),
                    Task.state != 'completed', job.operation == 'detail',
                    job.capture_sha256 == CapturedProduct.payload_sha256, job.created_at >= Task.created_at,
                    or_(active, recent)))
    by_candidate = defaultdict(list)
    for row in session.execute(query):
        by_candidate[row.candidate_id].append(row)
    return by_candidate


def _price(task, jobs, now):
    running = [j for j in jobs if j.state == 'running']
    live = [j for j in running if j.claimed and (j.lease_until or 0) > now
            and now - AGENT_FRESH_SECONDS < j.updated_at <= now]
    pending = [j for j in jobs if j.state in ('waiting', 'queued')]
    job = max(live or running or pending or jobs, key=lambda j: (j.updated_at, j.id))
    evidence = {'job': job.id, 'attempt': job.attempts}
    reason = None
    offers = [j.offer_id for j in running + pending if j.offer_id]
    if len(offers) != len(set(offers)):
        state, reason = 'review', 'duplicate'
    elif live:
        state = 'running'
        evidence['until'] = min(job.lease_until, job.updated_at + AGENT_FRESH_SECONDS)
    elif running:
        state, reason = 'review', 'unconfirmed'
    elif job.state == 'waiting':
        state, reason = 'retry', {'SESSION_EXPIRED': 'expired', 'VERIFICATION_REQUIRED': 'verify'}.get(
            job.error_code, 'account')
    elif job.state == 'failed':
        state, reason = 'review', 'changed' if job.error_code == 'CAPTURE_CHANGED' else 'collection_failed'
    else:
        state = 'retry' if job.state == 'queued' and job.attempts else 'pending'
    step = 'judgment' if job.state == 'success' else 'price'
    advance(task, job.updated_at, state, step, reason, evidence=evidence, retries=max(0, job.attempts - 1))


def _visitor(task, rows, observed):
    # A heartbeat does not advance progress. The timestamp of the last changed counts is retained.
    if task.step == 'price' or task.detail.get('evidence', {}).get('job'):
        return
    step = 'guest_detail' if 'detail' in rows else 'search'
    counts = {k: [v.done, v.total, v.failed] for k, v in rows.items()}
    if any(r.done < r.total for r in rows.values()):
        advance(task, observed, 'running', step, evidence={'counts': counts})
    elif any(r.failed for r in rows.values()):
        advance(task, observed, 'review', step, 'collection_failed', evidence={'counts': counts})
    else:
        advance(task, observed, 'pending', 'judgment', evidence={'counts': counts})


def sample(session, groups, snapshot, now, since):
    visitors = defaultdict(dict)
    if isinstance(snapshot, GuestSnapshot):
        for row in snapshot.rows:
            visitors[str(row.candidateId)][row.kind] = row
    jobs = _jobs(session, groups, since)
    wanted = visitors.keys() | jobs.keys()
    query = select(Task).where(*SCOPE, Task.group_id.in_(groups), Task.left_at.is_(None),
        Task.state != 'completed', or_(Task.state == 'running', Task.object_id.in_(wanted)))
    for task in session.scalars(query.order_by(Task.id).with_for_update(skip_locked=True)):
        cid = task.object_id
        if cid in jobs:
            _price(task, jobs[cid], now)
        elif cid in visitors:
            _visitor(task, visitors[cid], snapshot.observedAt)
        elif task.state == 'running':
            # Losing a live signal says nothing about the outcome or new business progress.
            advance(task, now, 'review', task.step, 'unconfirmed', evidence=task.detail.get('evidence'), progress=False)


def tick(database, settings, now, since, reconcile_due, initial=False):
    groups = settings.sourcing_ledger_groups
    with database.sessions.begin() as session:
        if database.backend == 'postgresql':
            session.execute(text("SET LOCAL lock_timeout = '350ms'"))
            session.execute(text("SET LOCAL statement_timeout = '5s'"))
            if not session.scalar(select(text('pg_try_advisory_xact_lock(130038)'))):
                return False
        if reconcile_due:
            count = reconcile(session, groups, now, initial)
            expire(session, now)
        sample(session, groups, guest_snapshot(settings.guest_progress_file, now), now, since)
    return not reconcile_due or count < 500


async def run_forever(app):
    db, settings = app.state.database, app.state.settings
    last_check = 0
    while True:
        try:
            now = int(time.time())
            last = app.state.ledger_checked_at
            due = now - last_check >= 300
            if await asyncio.to_thread(tick, db, settings, now, last or 0, due, not last):
                app.state.ledger_checked_at = now
                if due:
                    last_check = now
            elif due:
                await asyncio.sleep(1)
                continue
        except Exception as exc:
            log.warning('Ledger reconciliation deferred (%s)', type(exc).__name__)
        await asyncio.sleep(INTERVAL)
