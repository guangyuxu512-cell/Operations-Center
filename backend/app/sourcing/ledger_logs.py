"""Carry exact sourcing identifiers to the existing log agent after commit."""
from sqlalchemy import event, inspect, select

from app.ledger_rules import SOURCE, SOURCING, bindings
from app.sourcing.ledger import SCOPE
from app.task_ledger import Task, current, shadow_write


def _stage(session, ledger_id, candidate_id, group_id, action, task_id=None, area='sourcing', **extra):
    transaction = session.get_nested_transaction() or session.get_transaction()
    logs = session.info.setdefault('ledger_logs', {}).setdefault(transaction, {})
    logs[ledger_id, action, task_id if action == 'ledger.observe' else None] = dict(
        area=area, ledger_task_id=ledger_id, task_id=task_id,
        object_type='candidate', object_id=candidate_id, group_id=group_id, **extra)


def link_selection(session, candidate, ledger_id, run_id):
    if ledger_id and session.info.get('log_ledger'):
        _stage(session, ledger_id, candidate.id, candidate.group_id, 'ledger.register', run_id, 'selection')


def link_job(session, candidate, job):
    """The caller holds the candidate lock. Never infer a round from a late receipt."""
    if not (session.info.get('shared_ledger') or session.info.get('sourcing_ledger_groups')):
        return
    with shadow_write(session):
        rules = bindings(session)
        target = rules.get(candidate.group_id)
        if not target or target.mode not in ('entry', 'continue'):
            return
        task = current(session, SOURCING, 'candidate', candidate.id)
        if not task or task.state in ('completed', 'failed') or task.origin == 'external':
            return
        if task.group_id not in rules or rules[task.group_id].mode != 'entry':
            return
        if target.mode == 'entry':
            if task.group_id != candidate.group_id or task.left_at is not None:
                return
        elif task.left_at is None or task.step != target.step:
            return
        # Write the original job reference while this round is locked. No status,
        # progress clock or attempt counter advances merely because a job exists.
        task.detail = {**task.detail, 'sourceJobs': {**task.detail.get('sourceJobs', {}), job.id: job.operation}}
        if session.info.get('log_ledger'):
            _stage(session, task.id, task.object_id, task.group_id, 'ledger.observe', job.id)


def result_context(session, job):
    """Only called after worker, lease and candidate access checks."""
    context = dict(task_id=job.id, object_type='candidate', object_id=job.candidate_id)
    if session.info.get('log_ledger') and (session.info.get('shared_ledger') or session.info.get('sourcing_ledger_groups')):
        with shadow_write(session):
            match = session.execute(select(Task.id, Task.group_id).where(
                *SCOPE, Task.object_id == job.candidate_id,
                Task.detail['sourceJobs'][job.id].as_string() == job.operation)).one_or_none()
            if match:
                context.update(ledger_task_id=match.id, group_id=match.group_id)
    return context


def log_result(session, context, job):
    if 'ledger_task_id' in context:
        reason = {'SESSION_EXPIRED':'expired', 'VERIFICATION_REQUIRED':'verify'}.get(job.error_code)
        _stage(session, context['ledger_task_id'], job.candidate_id, context['group_id'], 'ledger.observe',
               job.id, level='info' if job.state=='success' else 'warning', reason=reason)


def install(sessions, agent):
    """Savepoints may succeed before the business transaction commits or rolls back."""
    sessions.configure(info={**sessions.kw.get('info', {}), 'log_ledger': True})

    @event.listens_for(sessions, 'after_flush')
    def collect(session, _):
        for task in session.new.union(session.dirty):
            if (not isinstance(task, Task) or task.kind != SOURCING or task.source_scope != SOURCE
                    or task.origin == 'external'):
                continue
            if task in session.new:
                if task.origin != 'baseline':
                    _stage(session, task.id, task.object_id, task.group_id, 'ledger.register')
                continue
            attrs = inspect(task).attrs
            # Renewing a lease, pruning history or acknowledging a daily report is not progress.
            if any(attrs[key].history.has_changes() for key in ('state', 'step', 'reason', 'retries', 'closed_at')):
                _stage(session, task.id, task.object_id, task.group_id, 'ledger.observe')

    @event.listens_for(sessions, 'after_commit')
    def publish(session):
        transaction = session.get_nested_transaction() or session.get_transaction()
        pending = session.info.get('ledger_logs', {})
        entries = pending.pop(transaction, {})
        if not entries:
            return
        if transaction.nested:
            pending.setdefault(transaction.parent, {}).update(entries)
            return
        for (_, action, _), context in entries.items():
            try:
                if agent.record('operation', action, **context) is False:
                    break
            except Exception:
                # The transaction has committed. A log outage must not cause business replay.
                break

    @event.listens_for(sessions, 'after_transaction_end')
    def discard(session, transaction):
        session.info.get('ledger_logs', {}).pop(transaction, None)
