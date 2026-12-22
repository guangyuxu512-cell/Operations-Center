"""Observe candidate facts across configured groups. Never act on the business queue."""
import asyncio
from collections import defaultdict
import logging
import time
from uuid import uuid4

from sqlalchemy import and_, func, or_, select, text

from app.ledger_rules import SOURCE, SOURCING as KIND, bindings
from app.selection.models import Candidate, CandidateTerminal, CapturedProduct
from app.sourcing.models import SourcingJob
from app.sourcing.progress import AGENT_FRESH_SECONDS, GuestSnapshot, guest_snapshot
from app.task_ledger import Task, advance, current, expire, registration, shadow_write

IDENTITY = (Task.kind == KIND, Task.object_type == 'candidate', Task.source_scope == SOURCE, Task.shop_id == '')
SCOPE = (*IDENTITY, Task.origin != 'external')
INTERVAL = 10
log = logging.getLogger(__name__)


def _new(candidate_id, group, rule, origin, now):
    return registration(kind=KIND, window=rule.window, object_type='candidate', object_id=candidate_id,
                        group=group, origin=origin, step=rule.step, now=now, event=uuid4())


def _adopt(task, gid, rule, now):
    """An open AI round entering automatic tracking keeps its ID and receipts."""
    task.group_id, task.owner_window, task.origin = gid, rule.window, 'reconciled'
    at = max(now, task.progress_at or task.created_at)
    advance(task, at, 'review' if task.state == 'review' else 'pending', rule.step,
            task.reason if task.state == 'review' else None, evidence=task.detail.get('evidence'),
            progress=False, force=True)


def task_for_new_job(session, candidate, now):
    """The candidate lock serializes this with a move or the first reconciliation."""
    rules = bindings(session)
    target = rules.get(candidate.group_id)
    if not target or target.mode not in ('entry', 'continue'):
        return
    task = current(session, KIND, 'candidate', candidate.id)
    if task and task.origin == 'external' and target.mode == 'entry':
        _adopt(task, candidate.group_id, target, now)
    if not task and target.mode == 'entry':
        # The group may just have been enabled. Never count an existing member as a new arrival.
        task = _new(candidate.id, candidate.group_id, target, 'baseline', now)
        session.add(task)
        return task
    if not task or task.state in ('completed', 'failed') or task.origin == 'external':
        return
    if task.group_id not in rules or rules[task.group_id].mode != 'entry':
        return
    if target.mode == 'entry':
        if task.group_id == candidate.group_id and task.left_at is None:
            return task
    elif task.left_at is not None and task.step == target.step:
        return task


def _transition(task, now, rule=None, *, discarded=False, decision=None, changed=True):
    if task.state == 'completed':
        task.closed_at = task.left_at
        return
    if decision in ('approved', 'ready', 'rejected'):
        advance(task, now, 'completed', decision)
    elif discarded or (rule and rule.mode == 'terminal'):
        advance(task, now, 'completed', 'rejected')
    elif decision:
        advance(task, now, 'pending', 'judgment')
    elif rule and rule.mode == 'continue':
        if changed or task.step == 'moved':
            advance(task, now, 'pending', rule.step, progress=False)
    elif rule and rule.mode == 'review':
        advance(task, now, 'review', rule.step, 'manual', progress=False)
    elif task.left_at is not None and changed:
        advance(task, now, 'review', 'moved', task.reason or 'no_decision', progress=False)


def observe(session, candidate, *, previous=None, decision=None, deleted=False):
    if not (session.info.get('sourcing_ledger_groups') or session.info.get('shared_ledger')):
        return
    with shadow_write(session):
        now = int(time.time())
        rules = bindings(session)
        target = None if deleted else rules.get(candidate.group_id)
        enter = target and target.mode == 'entry'
        task = current(session, KIND, 'candidate', candidate.id)
        if task and task.origin == 'external':
            if not enter:
                return
            _adopt(task, candidate.group_id, target, now)
        if task and (task.group_id not in rules or rules[task.group_id].mode != 'entry'):
            return
        if task and (deleted or task.group_id != candidate.group_id or task.left_at is not None):
            task.left_at = task.left_at or now
            if enter:
                # An explicit re-entry supersedes this observation, never its unresolved outcome.
                _transition(task, now)
                task.closed_at = now
                session.flush()
                task = None
            else:
                terminal = session.get(CandidateTerminal, (candidate.platform, candidate.product_id)) if previous else None
                rejected = terminal and terminal.reason in ('discarded', 'no_source', 'rejected')
                _transition(task, now, target, discarded=rejected, decision=decision)
                return task.id
        if not enter:
            return
        if task is None:
            task = _new(candidate.id, candidate.group_id, target, 'entry' if decision is None else 'reconciled', now)
            session.add(task)
        _transition(task, now, target, decision=decision)
        return task.id


def reconcile(session, rules, now, baseline):
    groups = {k: v for k,v in rules.items() if v.mode == 'entry'}
    # A configured terminal group is conclusive even after a recorded price or review step.
    terminal = [gid for gid, rule in rules.items() if rule.mode == 'terminal']
    followup = [gid for gid, rule in rules.items() if rule.mode in ('continue', 'review')]
    member = and_(*IDENTITY, Task.object_id == Candidate.id, Task.closed_at.is_(None))
    term = CandidateTerminal
    # Older decisions must not hide a later move into a configured terminal group.
    rejection = and_(term.platform == Candidate.platform, term.product_id == Candidate.product_id,
                     term.reason.in_(('discarded', 'no_source', 'rejected')),
                     term.created_at >= func.coalesce(Task.left_at, Task.created_at),
                     term.created_at >= func.coalesce(Task.progress_at, Task.created_at))
    query = (select(Task, Candidate.group_id, term.created_at)
        .outerjoin(Candidate, Candidate.id == Task.object_id)
        .outerjoin(term, rejection)
        .where(*SCOPE, Task.group_id.in_(groups), Task.closed_at.is_(None),
               or_(and_(Task.left_at.is_(None), or_(Candidate.id.is_(None), Candidate.group_id != Task.group_id)),
                   and_(Task.left_at.is_not(None), or_(
                       term.created_at.is_not(None),
                       Candidate.group_id.in_(groups),
                       Candidate.group_id.in_(terminal),
                       and_(Task.step == 'moved', Candidate.group_id.in_(followup))))))
        .order_by(Task.id).limit(500).with_for_update(of=Task, skip_locked=True))
    exits = session.execute(query).all()
    for task, gid, at in exits:
        changed = task.left_at is None
        task.left_at = task.left_at or now
        if gid in groups:
            _transition(task, now)
            task.closed_at = now
        elif at is not None:
            _transition(task, at, discarded=True)
        else:
            _transition(task, now, rules.get(gid), changed=changed)
    session.flush()
    missing = session.execute(select(Candidate.id, Candidate.group_id, Task.id).outerjoin(Task, member)
        .where(Candidate.group_id.in_(groups), or_(Task.id.is_(None), Task.origin == 'external'))
        .limit(500).with_for_update(of=Candidate, skip_locked=True)).all()
    for cid, gid, existing in missing:
        task = current(session, KIND, 'candidate', cid) if existing else None
        if task is None:
            session.add(_new(cid, gid, groups[gid], 'baseline' if baseline else 'reconciled', now))
        elif task.origin == 'external':
            _adopt(task, gid, groups[gid], now)
    session.flush()
    return max(len(exits),len(missing))


def _jobs(session, groups, since):
    # Include outstanding work across midnight. Ignore copied terminal imports and older capture versions.
    job = SourcingJob
    active = job.state.in_(('running', 'queued', 'waiting'))
    recent = and_(job.worker_token_id.is_not(None), job.updated_at >= since)
    query = (select(job.candidate_id, job.id, job.offer_id, job.state, job.attempts, job.updated_at,
                    job.error_code, job.lease_until, job.worker_token_id.is_not(None).label('claimed'))
             .join(Task, Task.object_id == job.candidate_id)
             .join(CapturedProduct, CapturedProduct.candidate_id == job.candidate_id)
             .where(*SCOPE, Task.group_id.in_(groups), Task.closed_at.is_(None),
                    or_(Task.left_at.is_(None), Task.step=='price', Task.detail['evidence']['job'].as_string().is_not(None)),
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
    if not groups:
        return
    jobs = _jobs(session, groups, since)
    wanted = visitors.keys() | jobs.keys()
    query = select(Task).where(*SCOPE, Task.group_id.in_(groups), Task.closed_at.is_(None),
                    or_(Task.left_at.is_(None), Task.step=='price', Task.detail['evidence']['job'].as_string().is_not(None)),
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
    with database.sessions.begin() as session:
        if database.backend == 'postgresql':
            session.execute(text("SET LOCAL lock_timeout = '350ms'"))
            session.execute(text("SET LOCAL statement_timeout = '5s'"))
            if not session.scalar(select(text('pg_try_advisory_xact_lock(130038)'))):
                return False
        rules = bindings(session)
        groups = tuple(k for k,r in rules.items() if r.mode == 'entry')
        if reconcile_due:
            count = reconcile(session, rules, now, initial)
            if settings.ledger_daily and settings.reporting_enabled:
                from app.ledger_daily import rollup
                rollup(session, now)
            expire(session, now, require_ack=settings.shared_ledger or settings.ledger_daily)
        sample(session, groups, guest_snapshot(settings.guest_progress_file, now), now, since)
    return not reconcile_due or count < 500


async def run_forever(app):
    from app.marketing.ledger import reconcile as observe_marketing
    cursors = {}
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
        try:
            await asyncio.to_thread(observe_marketing, db, settings, cursors)
        except Exception as exc:
            log.warning('Marketing ledger unavailable (%s)', type(exc).__name__)
        await asyncio.sleep(INTERVAL)
