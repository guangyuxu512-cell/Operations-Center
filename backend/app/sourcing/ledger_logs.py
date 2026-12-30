"""Carry exact sourcing identifiers to the existing log agent after commit."""
from sqlalchemy import event, inspect, select

from app.ledger_rules import SOURCE, SOURCING
from app.sourcing.ledger import SCOPE, task_for_new_job
from app.task_ledger import Task, shadow_write


def _stage(session, ledger_id, candidate_id, group_id, action, task_id=None, area='sourcing', object_type='candidate', **extra):
    transaction = session.get_nested_transaction() or session.get_transaction()
    logs = session.info.setdefault('ledger_logs', {}).setdefault(transaction, {})
    logs[ledger_id, action, task_id if action == 'ledger.observe' else None] = dict(
        area=area, ledger_task_id=ledger_id, task_id=task_id,
        object_type=object_type, object_id=candidate_id, group_id=group_id, **extra)


def link_product(session, task, execution_id):
    if session.info.get('log_ledger') and execution_id:
        # The shared log contract accepts product IDs from eight digits. Keep short IDs on the ledger.
        product = None if task.kind == 'promotion' and len(task.object_id) < 8 else task.object_id
        _stage(session, task.id, product, task.group_id or None, 'ledger.observe', execution_id,
               'products', 'product' if product else None, shop_id=task.shop_id or None, attempt_id=task.attempt_id,
               level='warning' if task.state in ('failed', 'review') else 'info')


def link_execution(session, task, execution_id, area, *, shop_id=None):
    if session.info.get('log_ledger'):
        _stage(session, task.id, task.object_id, task.group_id, 'ledger.observe', execution_id, area,
               level='warning' if task.state in ('retry', 'review') else 'info',
               **({'shop_id': shop_id} if shop_id else {}))


def selection_executions(session, run_id, items):
    from app.selection.models import SelectionDispatch
    from app.rpa_queue.models import RpaTask
    pages = {i.rank_dispatch_id for i in items if i.rank_dispatch_id}
    links = {}
    if pages and session.info.get('log_ledger'):
        with shadow_write(session):
            # One page may contribute several products. Never use the latest dispatch of a run.
            rows = session.execute(select(SelectionDispatch.id, RpaTask.id, RpaTask.platform_shop_id)
                .join(RpaTask, RpaTask.id == SelectionDispatch.center_task_id).where(
                    SelectionDispatch.run_id == run_id, SelectionDispatch.id.in_(pages),
                    SelectionDispatch.execution_owner == 'direct', SelectionDispatch.operation == 'rank',
                    RpaTask.kind == 'selection', RpaTask.dispatch_id == SelectionDispatch.id,
                    RpaTask.platform_shop_id == SelectionDispatch.platform_shop_id,
                    RpaTask.device_id == SelectionDispatch.device_id))
            links = {page:(job, shop) for page,job,shop in rows}
    return links


def link_selection(session, candidate, ledger_id, run_id, execution=None):
    if ledger_id and session.info.get('log_ledger'):
        _stage(session, ledger_id, candidate.id, candidate.group_id, 'ledger.register', run_id, 'selection')
        if execution:
            job, shop = execution
            _stage(session, ledger_id, candidate.id, candidate.group_id, 'ledger.observe', job, 'selection', shop_id=shop)


def link_job(session, candidate, job):
    """The caller holds the candidate lock. Never infer a round from a late receipt."""
    if not (session.info.get('shared_ledger') or session.info.get('sourcing_ledger_groups')):
        return
    reference = dict(kind=SOURCING, candidate=candidate.id, group=candidate.group_id,
                     job=job.id, execution=job.id, start=True, at=job.created_at)
    with shadow_write(session, retry=reference):
        task = task_for_new_job(session, candidate, job.created_at)
        if task is None:
            return
        if task not in session.new:
            reference['ledger'] = task.id
        bind_job(session, task, job)


def bind_job(session, task, job):
    # A link by itself is not a worker heartbeat.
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
        reason = {'SESSION_EXPIRED':'expired', 'VERIFICATION_REQUIRED':'verify',
                  'DETAIL_PLATFORM_REJECTED':'rejected', 'PLATFORM_REQUEST_TIMEOUT':'network',
                  'DETAIL_OFFER_UNAVAILABLE':'missing_data', 'DETAIL_RETRY_UNAVAILABLE':'unconfirmed'}.get(job.error_code)
        _stage(session, context['ledger_task_id'], job.candidate_id, context['group_id'], 'ledger.observe',
               job.id, level='info' if job.state=='success' else 'warning', reason=reason)


def install(sessions, agent):
    """Savepoints may succeed before the business transaction commits or rolls back."""
    sessions.configure(info={**sessions.kw.get('info', {}), 'log_ledger': True})

    @event.listens_for(sessions, 'after_flush')
    def collect(session, _):
        for task in session.new.union(session.dirty):
            if not isinstance(task, Task) or task.source_scope != SOURCE or task.object_type != 'candidate':
                continue
            # Custom work uses the same committed-task log path. Never send user-defined text.
            if task.origin == 'external':
                if not task.batch_id and 'completion' not in task.detail:
                    continue
            elif task.kind != SOURCING:
                continue
            area = 'sourcing' if task.kind == SOURCING else 'products'
            if task in session.new:
                if task.origin != 'baseline':
                    _stage(session, task.id, task.object_id, task.group_id, 'ledger.register', area=area)
                continue
            attrs = inspect(task).attrs
            # Renewing a lease, pruning history or acknowledging a daily report is not progress.
            if any(attrs[key].history.has_changes() for key in ('state', 'step', 'reason', 'retries', 'closed_at')):
                _stage(session, task.id, task.object_id, task.group_id, 'ledger.observe', area=area)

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
