"""Create uniform, non-sensitive events in the caller's business transaction."""
from datetime import UTC, datetime
import hashlib
import json
import time
from uuid import NAMESPACE_URL, uuid5

from app.reporting.models import ReportingOutbox

SOURCE = 'operations-center'


def event_id(key):
    return str(uuid5(NAMESPACE_URL, 'siyuai:operations-report:' + key))


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':')).encode('utf-8')).hexdigest()


def enqueue(session, payload, *, request_sha256=None, ordering_key=None, state_sequence=None):
    with session.no_autoflush:
        existing = session.get(ReportingOutbox, payload['eventId'])
    if (any(isinstance(row, ReportingOutbox) and row.event_id == payload['eventId'] for row in session.new)
            or existing is not None):
        return False
    now = int(time.time())
    session.add(ReportingOutbox(event_id=payload['eventId'], payload=payload,
        request_sha256=request_sha256, ordering_key=ordering_key, state_sequence=state_sequence,
        state='pending', attempts=0, available_at=now, created_at=now))
    return True


def item_result(session, candidate, action, key, *, status='completed', detail=None):
    payload = {'schemaVersion':'1.0', 'eventId':event_id(key), 'eventType':'item.result',
        'source':SOURCE, 'occurredAt':datetime.now(UTC).isoformat(),
        'subject':{'type':'candidate', 'id':candidate.id, 'externalId':candidate.product_id},
        'group':{'id':candidate.group_id}, 'action':action, 'status':status, 'detail':detail or {}}
    enqueue(session, payload)


def selection_status(session, run):
    mapping = {'queued':('waiting',1), 'running':('working',2), 'succeeded':('completed',3),
               'partial':('completed',3), 'failed':('failed',3)}
    if run.state not in mapping:
        return
    status, sequence = mapping[run.state]
    payload = {'schemaVersion':'1.0', 'eventId':event_id(f'selection:{run.id}:{sequence}'),
        'eventType':'work.status', 'source':SOURCE, 'occurredAt':datetime.now(UTC).isoformat(),
        'subject':{'type':'selection-run','id':run.id},
        'group':{'id':run.target_group_id} if run.target_group_id else None,
        'action':'selection.run', 'taskId':run.id, 'status':status,
        'detail':{'stateSequence':sequence, 'resultState':run.state, 'reasonCode':run.error_code}}
    enqueue(session, payload, ordering_key='selection:'+run.id, state_sequence=sequence)
