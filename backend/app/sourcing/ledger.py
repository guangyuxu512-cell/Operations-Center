"""Observe candidates and their actual executions. Never act on the business queue."""
import asyncio
from collections import defaultdict
import logging
import time
from uuid import uuid4

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.orm import aliased

from app.ledger_rules import SOURCE, SOURCING as KIND, bindings
from app.selection.models import Candidate, CandidateTerminal, CapturedProduct
from app.sourcing.models import SourcingJob
from app.sourcing.progress import AGENT_FRESH_SECONDS, GuestSnapshot, guest_snapshot
from app.task_ledger import Task, advance, current, expire, registration, shadow_write

IDENTITY = (Task.kind == KIND, Task.object_type == 'candidate', Task.source_scope == SOURCE, Task.shop_id == '')
SCOPE = (*IDENTITY, Task.origin != 'external')
INTERVAL = 10
log = logging.getLogger(__name__)

# Only an authenticated result for a detail read can close the price step.
# An unusable account, inconsistent page or challenge is not a negative sourcing decision.
DETAIL_FAILURES = {
    'DETAIL_PLATFORM_REJECTED': ('failed', 'platform_rejected'),
    'DETAIL_OFFER_UNAVAILABLE': ('failed', 'offer_unavailable'),
    'PLATFORM_REQUEST_TIMEOUT': ('failed', 'network'),
    'DETAIL_RETRY_UNAVAILABLE': ('review', 'account'),
    'DETAIL_RATE_LIMITED': ('review', 'rate_limited'),
    'DETAIL_ACCESS_DENIED': ('review', 'access_denied'),
    'VERIFICATION_REQUIRED': ('review', 'verify'),
    'SESSION_EXPIRED': ('review', 'expired'),
    'BROWSER_UNAVAILABLE': ('review', 'unconfirmed'),
    'ACCOUNT_IDENTITY_MISMATCH': ('review', 'conflict'),
    'DETAIL_RESPONSE_INVALID': ('review', 'conflict'),
}


def _batched(candidate_id):
    prior = aliased(Task)
    return select(prior.id).where(prior.kind == KIND, prior.source_scope == SOURCE,
        prior.object_type == 'candidate', prior.shop_id == '', prior.object_id == candidate_id,
        prior.batch_id.is_not(None)).exists()


def _new(candidate_id, group, rule, origin, now):
    if rule and rule.mode in ('external', 'off'):
        rule = None  # A collection/attributes template does not own a sourcing execution.
    return registration(kind=KIND, window=rule.window if rule else None, object_type='candidate',
                        object_id=candidate_id, group=group, origin=origin,
                        step=rule.step if rule and rule.step else 'intake', now=now, event=uuid4())


def _adopt(task, gid, rule, now):
    """An open AI round entering automatic tracking keeps its ID and receipts."""
    task.group_id, task.owner_window, task.origin = gid, rule.window, 'reconciled'
    at = max(now, task.progress_at or task.created_at)
    advance(task, at, 'review' if task.state == 'review' else 'pending', rule.step,
            task.reason if task.state == 'review' else None, evidence=task.detail.get('evidence'),
            progress=False, force=True)


def task_for_new_job(session, candidate, now, *, original_group=None):
    """The candidate lock serializes this with a move or the first reconciliation."""
    group = original_group or candidate.group_id
    target = bindings(session).get(group)
    shared = session.info.get('shared_ledger')
    entry = target and target.mode == 'entry'
    if not shared and not entry:
        return
    task = current(session, KIND, 'candidate', candidate.id)
    if task:
        if task.state in ('completed', 'failed'):
            return
        if task.origin == 'external':
            if entry and not task.batch_id:
                _adopt(task, group, target, now)
            else:
                task.origin = 'execution'
                task.lease_until = None
        return task
    if target and target.mode == 'terminal':
        return
    task = _new(candidate.id, group, target, 'baseline' if entry else 'execution', now)
    session.add(task)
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
    elif (task.detail.get('sourceJobs') or task.origin == 'execution') and (
            not rule or rule.mode in ('external', 'off')):
        # An unrelated move cannot undo an observed execution or its reason for waiting.
        return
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
    retry = {}
    with shadow_write(session, retry=retry):
        now = int(time.time())
        rules = bindings(session)
        target = None if deleted else rules.get(candidate.group_id)
        enter = target and target.mode == 'entry'
        task = current(session, KIND, 'candidate', candidate.id)
        if task and task.batch_id:
            # Preserve original membership and authority on a move, including re-entry.
            from app.ledger_batches import record_decision
            if decision in ('approved', 'ready', 'rejected'):
                retry.update(kind=KIND, candidate=candidate.id, ledger=task.id, at=now, start=True,
                             execution='decision:' + str(uuid4()), decision=decision)
            record_decision(session, task, decision, now, deleted)
            return task.id
        if not task and enter and (previous or decision) and session.scalar(select(_batched(candidate.id))):
            return
        if task and task.origin in ('external', 'execution') and enter:
            _adopt(task, candidate.group_id, target, now)
            task.left_at = None
        if task and task.origin == 'external':
            if decision not in ('ready','approved','rejected'):
                return
            task.origin = 'execution'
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
        if not enter and not task:
            # A real decision may be the first observable action. Re-saving a
            # decision, or moving an unrelated item, never starts a second round.
            if (not session.info.get('shared_ledger') or decision not in ('ready','approved','rejected')
                    or session.scalar(select(Task.id).where(*IDENTITY, Task.object_id == candidate.id).limit(1))):
                return
            task = _new(candidate.id, candidate.group_id, target, 'execution', now)
            session.add(task)
        if task is None:
            task = _new(candidate.id, candidate.group_id, target, 'entry' if decision is None else 'reconciled', now)
            session.add(task)
        _transition(task, now, target, decision=decision)
        if not enter and task.state == 'completed':
            task.closed_at = task.finished_at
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
        .where(*SCOPE, Task.closed_at.is_(None), Task.batch_id.is_(None),
               or_(and_(Task.left_at.is_(None), or_(Candidate.id.is_(None), Candidate.group_id != Task.group_id)),
                   and_(Task.left_at.is_not(None), or_(
                       term.created_at.is_not(None),
                       Candidate.group_id.in_(groups),
                       Candidate.group_id.in_(terminal),
                       and_(Task.step == 'moved', Candidate.group_id.in_(followup))))))
        .order_by(Task.id).limit(500).with_for_update(of=Task, skip_locked=True))
    if not session.info.get('shared_ledger'):
        query = query.where(Task.group_id.in_(groups))
    exits = session.execute(query).all()
    for task, gid, at in exits:
        changed = task.left_at is None
        task.left_at = task.left_at or now
        if gid in groups and task.origin == 'execution':
            _adopt(task, gid, rules[gid], now)
            task.left_at = None
        elif gid in groups:
            _transition(task, now)
            task.closed_at = now
        elif at is not None:
            _transition(task, at, discarded=True)
        else:
            _transition(task, now, rules.get(gid), changed=changed)
    session.flush()
    # A closed price attempt does not become a new intake on every tick.
    prior = aliased(Task)
    failed_here = select(prior.id).where(prior.kind == KIND, prior.source_scope == SOURCE,
        prior.object_type == 'candidate', prior.object_id == Candidate.id, prior.shop_id == '',
        prior.group_id == Candidate.group_id, prior.state == 'failed', prior.step == 'price').exists()
    missing = session.execute(select(Candidate.id, Candidate.group_id, Task.id).outerjoin(Task, member)
        .where(Candidate.group_id.in_(groups), or_(and_(Task.id.is_(None), ~_batched(Candidate.id), ~failed_here),
            and_(Task.origin == 'external', Task.batch_id.is_(None))))
        .limit(500).with_for_update(of=Candidate, skip_locked=True)).all()
    for cid, gid, existing in missing:
        task = current(session, KIND, 'candidate', cid) if existing else None
        if task is None:
            session.add(_new(cid, gid, groups[gid], 'baseline' if baseline else 'reconciled', now))
        elif task.origin == 'external' and not task.batch_id:
            _adopt(task, gid, groups[gid], now)
    session.flush()
    return max(len(exits),len(missing))


def _jobs(session, groups, since, *, result=None):
    # Include outstanding work across midnight. Ignore copied terminal imports and older capture versions.
    job = SourcingJob
    # Keep predicates identical to the two partial indexes even for prepared plans.
    active = text("ops_sourcing_jobs.state IN ('queued','waiting','running')")
    recent = and_(job.worker_token_id.is_not(None), job.updated_at >= since)
    query = (select(Task.id.label('ledger_id'), Task.detail['sourceJobs'].label('links'),
                    job.id, job.operation, job.offer_id, job.state, job.attempts, job.updated_at,
                    job.error_code, job.lease_until, job.worker_token_id.is_not(None).label('claimed'),
                    job.result_sha256.is_not(None).label('receipt'))
             .join(Task, Task.object_id == job.candidate_id)
             .join(CapturedProduct, CapturedProduct.candidate_id == job.candidate_id)
             .where(*SCOPE, Task.closed_at.is_(None), Task.state != 'completed',
                    job.capture_sha256 == CapturedProduct.payload_sha256, job.created_at >= Task.created_at))
    if result is None:
        query = query.where(or_(active, and_(text("ops_sourcing_jobs.operation = 'detail'"), recent)))
    else:
        query = query.where(job.candidate_id == result.candidate_id, or_(active, job.id == result.id))
    shared = session.info.get('shared_ledger')
    if not shared:
        query = query.where(Task.group_id.in_(groups), job.operation == 'detail',
                            or_(Task.left_at.is_(None), Task.step=='price',
                                Task.detail['evidence']['job'].as_string().is_not(None)))
    by_task = defaultdict(list)
    for row in session.execute(query):
        if not shared or (row.links or {}).get(row.id) == row.operation:
            by_task[row.ledger_id].append(row)
    return by_task


def _execution(session, task, jobs, now):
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
        state, reason = 'retry', {'SESSION_EXPIRED': 'expired', 'VERIFICATION_REQUIRED': 'verify',
                                  'DETAIL_RATE_LIMITED': 'rate_limited'}.get(
            job.error_code, 'account')
    elif job.state == 'failed':
        state, reason = 'review', 'changed' if job.error_code == 'CAPTURE_CHANGED' else 'collection_failed'
        if (job.operation == 'detail' and job.claimed and job.receipt and job.error_code in DETAIL_FAILURES
                and task.detail.get('sourceJobs', {}).get(job.id) == 'detail'):
            state, reason = DETAIL_FAILURES[job.error_code]
            evidence['errorCode'] = job.error_code
            # A different offer can already have a useful result outside the sampling window.
            siblings = [key for key, op in task.detail['sourceJobs'].items() if op == 'detail' and key != job.id]
            if state == 'failed' and siblings and session.scalar(select(SourcingJob.id).where(
                    SourcingJob.candidate_id == task.object_id, SourcingJob.id.in_(siblings),
                    SourcingJob.state == 'success', SourcingJob.worker_token_id.is_not(None),
                    SourcingJob.result_sha256.is_not(None)).limit(1)):
                state, reason = 'review', 'partial'
    else:
        state = 'retry' if job.state == 'queued' and job.attempts else 'pending'
    step = 'judgment' if job.state == 'success' else ('search' if job.operation == 'search' else 'price')
    advance(task, max(j.updated_at for j in jobs), state, step, reason,
            evidence=evidence, retries=max(0, job.attempts - 1))
    if task.state == 'failed' and task.finished_at is not None:
        from app.ledger_batches import finish
        task.closed_at = task.finished_at
        task.result_type = 'executed'
        finish(session, task, task.finished_at)


def apply_result(session, task, job):
    # A completed search cannot hide another offer still running or waiting on this task.
    rows = _jobs(session, (), 0, result=job).get(task.id, ())
    if any(row.id == job.id for row in rows):
        _execution(session, task, rows, int(time.time()))


def result_task(session, job, *, bind=True):
    """Repair only a uniquely attributable, previously unlinked baseline rejection."""
    task = (current(session, KIND, 'candidate', job.candidate_id) if bind else session.scalar(
        select(Task).where(*IDENTITY, Task.object_id == job.candidate_id, Task.closed_at.is_(None))))
    if not task or task.state in ('completed', 'failed'):
        return
    links = task.detail.get('sourceJobs', {})
    if links.get(job.id) == job.operation:
        return task
    if (links or task.origin != 'baseline' or task.batch_id or task.left_at is None
            or (task.state, task.step, task.reason) != ('review', 'moved', 'no_decision')
            or task.detail.get('evidence', {}).get('job') not in (None, job.id)
            or job.operation != 'detail' or job.state != 'failed' or job.error_code != 'DETAIL_PLATFORM_REJECTED'
            or not job.result_sha256 or not job.worker_token_id or not job.lease_id or not job.offer_id
            or not (task.created_at <= task.left_at <= job.created_at <= job.updated_at)
            or (task.progress_at or 0) > job.created_at):
        return
    capture = session.get(CapturedProduct, job.candidate_id)
    if not capture or capture.payload_sha256 != job.capture_sha256:
        return
    if session.scalar(select(Task.id).where(*IDENTITY, Task.object_id == job.candidate_id,
            Task.id != task.id, or_(Task.closed_at >= job.created_at,
                Task.detail['sourceJobs'][job.id].as_string().is_not(None))).limit(1)):
        return
    if session.scalar(select(SourcingJob.id).where(SourcingJob.candidate_id == job.candidate_id,
            SourcingJob.created_at >= task.created_at, SourcingJob.id != job.id).limit(1)):
        return
    if bind:
        from app.sourcing.ledger_logs import bind_job
        bind_job(session, task, job)
        session.flush()
    return task


def observe_result(session, job):
    """A search can finish entirely between samples. Only its creation round can advance."""
    if not session.info.get('shared_ledger'):
        return
    reference = dict(kind=KIND, candidate=job.candidate_id, job=job.id, execution=job.id,
                     start=False, at=job.created_at)
    with shadow_write(session, retry=reference):
        task = result_task(session, job)
        if task:
            apply_result(session, task, job)


def _visitor(task, rows, observed):
    # A heartbeat does not advance progress. The timestamp of the last changed counts is retained.
    if task.step == 'price' or task.detail.get('sourceJobs') or task.detail.get('evidence', {}).get('job'):
        return
    step = 'guest_detail' if 'detail' in rows else 'search'
    counts = {k: [v.done, v.total, v.failed] for k, v in rows.items()}
    if any(r.done < r.total for r in rows.values()):
        advance(task, observed, 'running', step, evidence={'counts': counts})
    elif any(r.failed for r in rows.values()):
        advance(task, observed, 'review', step, 'collection_failed', evidence={'counts': counts})
    else:
        advance(task, observed, 'pending', 'judgment', evidence={'counts': counts})


def _guest_entries(session, visitors, observed):
    # The guest snapshot names candidates but has no round ID. It may start a
    # first round or follow an open one, never reopen a closed one.
    rules = bindings(session)
    terminal = [gid for gid, rule in rules.items() if rule.mode == 'terminal']
    query = (select(Candidate.id, Candidate.group_id, Task.id).outerjoin(
                 Task, and_(*IDENTITY, Task.object_id == Candidate.id))
             .where(Candidate.id.in_(visitors), Candidate.selected_at <= observed,
                    Candidate.group_id.not_in(terminal),
                    or_(Task.id.is_(None), and_(Task.origin == 'external', Task.closed_at.is_(None),
                                               Task.created_at <= observed)))
             .order_by(Candidate.id).limit(500).with_for_update(of=Candidate, skip_locked=True))
    rows = session.execute(query).all()
    manual = []
    for cid, group_id, task_id in rows:
        target = rules.get(group_id)
        if task_id:
            manual.append(task_id)
        else:
            origin = 'baseline' if target and target.mode == 'entry' else 'execution'
            session.add(_new(cid, group_id, target, origin, observed))
    if manual:
        for task in session.scalars(select(Task).where(Task.id.in_(manual), Task.origin == 'external',
                Task.closed_at.is_(None)).with_for_update(skip_locked=True)):
            task.origin = 'execution'
            task.lease_until = None
    session.flush()
    return len(rows) == 500


def sample(session, groups, snapshot, now, since):
    visitors = defaultdict(dict)
    if isinstance(snapshot, GuestSnapshot):
        for row in snapshot.rows:
            visitors[str(row.candidateId)][row.kind] = row
    if not groups and not session.info.get('shared_ledger'):
        return
    more = False
    if visitors and session.info.get('shared_ledger'):
        more = _guest_entries(session, visitors, snapshot.observedAt)
    jobs = _jobs(session, groups, since or max(0, now - AGENT_FRESH_SECONDS))
    query = select(Task).where(*SCOPE, Task.closed_at.is_(None), Task.state != 'completed',
        or_(Task.state == 'running', Task.id.in_(jobs), Task.object_id.in_(visitors)))
    if not session.info.get('shared_ledger'):
        query = query.where(Task.group_id.in_(groups))
    for task in session.scalars(query.order_by(Task.id).with_for_update(skip_locked=True)):
        cid = task.object_id
        if task.id in jobs:
            _execution(session, task, jobs[task.id], now)
        elif cid in visitors:
            _visitor(task, visitors[cid], snapshot.observedAt)
        elif task.state == 'running':
            # Losing a live signal says nothing about the outcome or new business progress.
            advance(task, now, 'review', task.step, 'unconfirmed', evidence=task.detail.get('evidence'), progress=False)
    return more


def tick(database, settings, now, since, reconcile_due, initial=False):
    with database.sessions.begin() as session:
        if database.backend == 'postgresql':
            session.execute(text("SET LOCAL lock_timeout = '350ms'"))
            session.execute(text("SET LOCAL statement_timeout = '5s'"))
            if not session.scalar(select(text('pg_try_advisory_xact_lock(130038)'))):
                return False
        if session.info.get('shared_ledger'):
            from app.ledger_recovery import retry_deferred
            retry_deferred(session, now)
        rules = bindings(session)
        groups = tuple(k for k,r in rules.items() if r.mode == 'entry')
        if reconcile_due:
            count = reconcile(session, rules, now, initial)
            if settings.ledger_daily and settings.reporting_enabled:
                from app.ledger_daily import rollup
                rollup(session, now)
            expire(session, now, require_ack=settings.shared_ledger or settings.ledger_daily)
        more = sample(session, groups, guest_snapshot(settings.guest_progress_file, now), now, since)
    return not more and (not reconcile_due or count < 500)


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
            else:
                await asyncio.sleep(1)
                continue
        except Exception as exc:
            log.warning('Ledger reconciliation deferred (%s)', type(exc).__name__)
        try:
            await asyncio.to_thread(observe_marketing, db, settings, cursors)
        except Exception as exc:
            log.warning('Marketing ledger unavailable (%s)', type(exc).__name__)
        await asyncio.sleep(INTERVAL)
