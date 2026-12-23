"""Queue missing product attributes without changing the captured SKU version."""
import re
import time
from uuid import uuid4

from sqlalchemy import select

from app import ledger_actions
from app.selection.models import Candidate, CapturedProduct, CollectionWorker, NativeAttributeBackfill
from app.selection.service import DomainError


def with_supplement(session, captured, payload):
    if not isinstance(payload, dict) or isinstance(payload.get('attributes'), list):
        return payload
    supplement = session.get(NativeAttributeBackfill, captured.candidate_id)
    if supplement is None or supplement.state != 'saved':
        return payload
    return {**payload, 'attributes': supplement.attributes}


def _view(candidate_id, product_id, group_id, job):
    result = {'candidateId': candidate_id, 'productId': product_id, 'groupId': group_id}
    if job is None:
        return {**result, 'state': 'missing'}
    return {**result, 'state': job.state, 'taskId': job.task_id, 'errorCode': job.error_code,
            'browserId': job.browser_id, 'requestedBrowserId': job.requested_browser_id, 'updatedAt': job.updated_at}


def list_jobs(service, principal, *, group_id, after, state, limit):
    if group_id:
        service.group(principal, group_id)
    statement = (
        select(Candidate.id, Candidate.product_id, Candidate.group_id, NativeAttributeBackfill)
        .join(CapturedProduct, CapturedProduct.candidate_id == Candidate.id)
        .outerjoin(NativeAttributeBackfill, NativeAttributeBackfill.candidate_id == Candidate.id)
        .where(CapturedProduct.payload['attributes'].as_string().is_(None))
    )
    if principal.groups is not None:
        statement = statement.where(Candidate.group_id.in_(principal.groups))
    if group_id:
        statement = statement.where(Candidate.group_id == group_id)
    if after:
        statement = statement.where(Candidate.id > after)
    if state == 'missing':
        statement = statement.where(NativeAttributeBackfill.candidate_id.is_(None))
    elif state != 'all':
        statement = statement.where(NativeAttributeBackfill.state == state)
    rows = service.session.execute(statement.order_by(Candidate.id).limit(limit + 1)).all()
    visible = rows[:limit]
    return {'items': [_view(*row) for row in visible],
            'nextCursor': visible[-1][0] if len(rows) > limit else None}


def enqueue(service, principal, candidate_ids, *, browser_id, retry):
    session = service.session
    if browser_id and session.get(CollectionWorker, browser_id) is None:
        raise DomainError(404, '指定采集窗口不存在')
    results = {}
    now = int(time.time())
    for candidate_id in sorted(set(candidate_ids)):
        try:
            candidate = service.candidate(principal, candidate_id, lock=True)
        except DomainError as error:
            if error.status != 404:
                raise
            results[candidate_id] = {'candidateId': candidate_id, 'state': 'not_found'}
            continue
        capture = session.get(CapturedProduct, candidate.id)
        if (capture is None or not isinstance(capture.payload, dict)
                or capture.payload.get('productId') != candidate.product_id
                or not re.fullmatch(r'[0-9]{5,30}', candidate.product_id)):
            results[candidate_id] = {'candidateId': candidate_id, 'state': 'no_capture'}
            continue
        if isinstance(capture.payload.get('attributes'), list):
            results[candidate_id] = {'candidateId': candidate_id, 'state': 'already_present'}
            continue
        job = session.get(NativeAttributeBackfill, candidate.id, with_for_update=True)
        if job is None:
            job = NativeAttributeBackfill(candidate_id=candidate.id, task_id=uuid4().hex,
                state='queued', requested_browser_id=browser_id, created_at=now, updated_at=now)
            session.add(job)
            ledger_actions.attributes(session, candidate, job, start=True)
        elif retry and job.state == 'failed':
            job.task_id, job.state, job.requested_browser_id = uuid4().hex, 'queued', browser_id
            job.browser_id, job.claimed_group_id, job.error_code = None, None, None
            job.created_at = job.updated_at = now
            ledger_actions.attributes(session, candidate, job, start=True)
        results[candidate_id] = _view(candidate.id, candidate.product_id, candidate.group_id, job)
    service.commit()
    return {'items': [results[candidate_id] for candidate_id in dict.fromkeys(candidate_ids)]}
