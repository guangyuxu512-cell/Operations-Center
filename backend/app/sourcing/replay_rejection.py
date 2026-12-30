"""Check one exact stored receipt against one ledger row. No worker or platform call."""
import argparse
from uuid import UUID

from app.config import settings_from_environment
from app.database import Database
from app.reporting.events import digest
from app.selection.models import Candidate, CapturedProduct
from app.sourcing.ledger import apply_result, result_task
from app.sourcing.models import SourcingJob
from app.task_ledger import Task


def replay(session, job_id, ledger_id, *, apply=False):
    job = session.get(SourcingJob, job_id, with_for_update=apply)
    if (not session.info.get('shared_ledger') or not job or job.operation != 'detail'
            or job.state != 'failed' or job.error_code != 'DETAIL_PLATFORM_REJECTED'
            or job.result is not None or not job.worker_token_id or not job.lease_id
            or job.result_sha256 != digest(dict(status='failed', result=None, errorCode=job.error_code))):
        return 'unverified_receipt'
    if apply:
        session.get(Candidate, job.candidate_id, with_for_update=True)
    target = session.get(Task, ledger_id, with_for_update=apply)
    if not target or target.object_id != job.candidate_id:
        return 'different_task'
    if (target.state == 'failed' and target.reason == 'platform_rejected'
            and target.detail.get('evidence', {}).get('job') == job.id):
        return 'already_recorded'
    capture = session.get(CapturedProduct, job.candidate_id)
    if (not capture or capture.payload_sha256 != job.capture_sha256 or target.batch_id
            or target.state != 'review' or (target.progress_at or target.created_at) > job.updated_at
            or target.created_at > job.created_at or target.closed_at is not None
            or target.detail.get('sourceJobs', {}) not in ({}, {job.id:'detail'})
            or (target.step, target.reason) not in (('moved','no_decision'), ('price','collection_failed'))
            or result_task(session, job, bind=False) is not target):
        return 'ambiguous'
    if not apply:
        return 'eligible'
    apply_result(session, result_task(session, job), job)
    session.flush()
    session.refresh(target)
    if (target.state != 'failed' or target.reason != 'platform_rejected' or not target.closed_at
            or target.detail['evidence'].get('job') != job.id):
        raise ValueError('replay verification failed')
    return 'recorded'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--job', required=True, type=UUID)
    parser.add_argument('--ledger', required=True, type=UUID)
    parser.add_argument('--apply', action='store_true', help='update only this verified ledger row')
    args = parser.parse_args()
    db = Database(settings_from_environment())
    with db.sessions.begin() as session:
        status = replay(session, str(args.job), str(args.ledger), apply=args.apply)
    print(status)
    return 0 if status in ('eligible', 'already_recorded', 'recorded') else 1


if __name__ == '__main__':
    raise SystemExit(main())
