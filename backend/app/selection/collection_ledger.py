"""Project committed native collection work, including repairs, onto one candidate task."""
from sqlalchemy import select

from app.ledger_rules import SOURCE
from app.selection.capture_completeness import missing_fields, summary_columns
from app.selection.models import CaptureCorrection, CapturedProduct, NativeCollectionJob, NativeCollectionReceipt
from app.sourcing.ledger_logs import link_execution
from app.task_ledger import Task, advance, current, registration, shadow_write

KIND = 'collection'


def automatic_collection(session, candidate_id):
    """A late registration for the same native job gets its original, possibly closed, task."""
    job = session.scalar(select(NativeCollectionJob).where(NativeCollectionJob.candidate_id == candidate_id))
    if not job:
        return
    return session.scalar(select(Task).where(Task.kind == KIND, Task.source_scope == SOURCE,
        Task.object_type == 'candidate', Task.object_id == candidate_id, Task.shop_id == '',
        Task.detail['nativeJob'].as_string() == job.id,
        Task.detail['sourceJobs'][job.task_id].as_string() == KIND))


def _outcome(session, candidate, job):
    if job.state == 'queued':
        return 'pending', 'capture', None
    if job.state == 'running':
        return 'running', 'capture', None
    if job.state == 'processing_images':
        return 'running', 'validate', None
    if job.item_status == 'failed':
        return 'retry', 'capture', 'missing_data' if job.error_code == 'CAPTURE_INCOMPLETE' else 'collection_failed'
    if job.item_status == 'saved':
        receipt = session.get(NativeCollectionReceipt, job.task_id)
        capture = session.execute(select(CapturedProduct.payload_sha256, *summary_columns()).where(
            CapturedProduct.candidate_id == candidate.id, CapturedProduct.submission_id == job.id,
            CapturedProduct.payload['productId'].as_string() == candidate.product_id)).one_or_none()
        if (receipt and receipt.candidate_id == candidate.id and receipt.job_id == job.id
                and receipt.browser_id == job.browser_id and capture):
            if missing_fields(*capture[1:]):
                return 'review', 'validate', 'missing_data'
            if (receipt.item_status == 'saved' and receipt.payload_sha256) or session.scalar(
                    select(CaptureCorrection.request_sha256).where(CaptureCorrection.candidate_id == candidate.id,
                    CaptureCorrection.product_id == candidate.product_id,
                    CaptureCorrection.after_sha256 == capture.payload_sha256).limit(1)):
                return 'completed', 'save', None
    return 'review', 'capture', 'unconfirmed'


def track(session, candidate, job, *, start=False):
    if not session.info.get('shared_ledger'):
        return
    reference = dict(kind=KIND, candidate=candidate.id, group=candidate.group_id, job=job.id,
                     execution=job.task_id, start=start, at=job.updated_at)
    with shadow_write(session, retry=reference):
        project(session, candidate, job, reference)


def project(session, candidate, job, reference):
    task = current(session, KIND, 'candidate', candidate.id)
    if not reference['start'] and (not task or task.detail.get('nativeJob') != job.id
                                  or job.task_id not in task.detail.get('sourceJobs', {})):
        return  # Never reconstruct history from a pre-activation job or an old receipt.
    if not task:
        task = registration(kind=KIND, window=None, object_type='candidate', object_id=candidate.id,
                            group=reference['group'], origin='execution', step='capture',
                            now=reference['at'], event=job.id)
        session.add(task)
    if task.origin == 'external':
        task.origin = 'execution'
        task.lease_until = None
    jobs = task.detail.get('sourceJobs', {})
    if job.task_id not in jobs:
        jobs = {**jobs, job.task_id: KIND}
        task.detail = {**task.detail, 'nativeJob':job.id, 'sourceJobs':jobs}
    state, step, reason = _outcome(session, candidate, job)
    sequence = task.sequence
    advance(task, max(job.updated_at, task.progress_at or task.created_at), state, step, reason,
            evidence={'job':job.task_id}, retries=len(jobs)-1)
    if state == 'completed':
        task.closed_at, task.result_type = task.finished_at, 'executed'
        task.detail = {**task.detail, 'outcome':'saved'}
        if task.batch_id:
            from app.ledger_batches import finish
            finish(session, task, task.finished_at)
    if task.sequence != sequence:
        link_execution(session, task, job.task_id, 'collection')
