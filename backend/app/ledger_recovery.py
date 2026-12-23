"""Retry failed projections only. The normal reporting sender only leases 'pending' rows."""
from sqlalchemy import select

from app.ledger_rules import SOURCING
from app.reporting.events import event_id
from app.reporting.models import ReportingOutbox
from app.selection.collection_ledger import automatic_collection, project
from app.selection.models import Candidate, NativeCollectionJob
from app.sourcing.ledger import IDENTITY, apply_result, task_for_new_job
from app.sourcing.ledger_logs import bind_job
from app.sourcing.models import SourcingJob
from app.task_ledger import Task, current, shadow_write

RETRY = 'ledger_retry'


def pending_links(kind):
    payload = ReportingOutbox.payload
    return select(payload['candidate'].as_string()).where(
        ReportingOutbox.state == RETRY, payload['kind'].as_string() == kind,
        payload['start'].as_boolean().is_(True), payload['candidate'].as_string().is_not(None))


def registration_pending(session, kind, candidate_id):
    """Do not let a second reporter close a round while its automatic link awaits repair."""
    return session.scalar(pending_links(kind).where(
        ReportingOutbox.payload['candidate'].as_string() == candidate_id).limit(1))


def defer(session, reference):
    if 'actions' in reference:
        # One ordered stream per candidate and kind. Never let a later success
        # overtake a failed start, including multiple writes in the same second.
        key = action_key(reference['kind'], reference['candidate'])
        row = session.get(ReportingOutbox, key, with_for_update=True)
        if row:
            row.payload = {**row.payload, 'actions': row.payload['actions'] + reference['actions']}
        else:
            session.add(ReportingOutbox(event_id=key, state=RETRY, payload=reference,
                        created_at=reference['at'], available_at=reference['at'], attempts=0))
        return
    key = event_id('ledger-retry:' + reference['kind'] + ':' + reference['execution'])
    if not session.get(ReportingOutbox, key):
        session.add(ReportingOutbox(event_id=key, state=RETRY, payload=reference,
                    created_at=reference['at'], available_at=reference['at'], attempts=0))


def action_key(kind, candidate_id):
    return event_id(f'ledger-actions:{kind}:{candidate_id}')


def _restore(session, ref):
    if 'actions' in ref:
        from app.ledger_actions import project as project_action
        for action in ref['actions']:
            project_action(session, ref['kind'], ref['candidate'], action)
        return
    candidate = session.get(Candidate, ref['candidate'], with_for_update=True)
    if ref.get('decision'):
        from app.ledger_batches import record_decision
        task = session.get(Task, ref['ledger'], with_for_update=True)
        if task and task.batch_id and task.object_id == ref['candidate'] and task.closed_at is None:
            record_decision(session, task, ref['decision'], max(ref['at'], task.progress_at or task.created_at))
        return
    if candidate is None:
        return
    if ref['kind'] == 'collection':
        job = session.get(NativeCollectionJob, ref['job'], with_for_update=True)
        if not job or job.candidate_id != candidate.id or job.task_id != ref['execution']:
            return  # A later native retry owns a different execution.
        linked = automatic_collection(session, candidate.id)
        if not linked or linked.closed_at is None:
            project(session, candidate, job, ref)
        return
    job = session.get(SourcingJob, ref['job'])
    if not job or job.candidate_id != candidate.id or job.created_at != ref['at']:
        return
    if not ref['start']:
        task = current(session, SOURCING, 'candidate', candidate.id)
        if not task or task.detail.get('sourceJobs', {}).get(job.id) != job.operation:
            return
    elif ref.get('ledger'):
        task = session.get(Task, ref['ledger'], with_for_update=True)
    else:
        # Recover the original scope even after a move. Never guess across a closed round.
        if session.scalar(select(Task.id).where(*IDENTITY, Task.object_id == candidate.id,
                                                Task.closed_at >= job.created_at).limit(1)):
            raise ValueError('Ambiguous sourcing round')
        task = task_for_new_job(session, candidate, job.created_at, original_group=ref['group'])
    if not task or task.object_id != candidate.id or task.created_at > job.created_at:
        raise ValueError('Original sourcing round unavailable')
    if task.origin == 'external' and task.closed_at is None:
        task.origin = 'execution'
        task.lease_until = None
    if job.id not in task.detail.get('sourceJobs', {}):
        bind_job(session, task, job)
    if task.state != 'completed' and job.state in ('success','failed','waiting'):
        session.flush()
        apply_result(session, task, job)


def retry_deferred(session, now):
    # ix_ops_reporting_pending covers the retry queue. No polling of capture history.
    rows = session.scalars(select(ReportingOutbox).where(ReportingOutbox.state == RETRY,
        ReportingOutbox.available_at <= now).order_by(ReportingOutbox.available_at, ReportingOutbox.created_at)
        .limit(20).with_for_update(skip_locked=True)).all()
    for row in rows:
        row.attempts += 1
        row.available_at = now + min(row.attempts * 10, 300)
        with shadow_write(session):
            _restore(session, row.payload)
            session.delete(row)
