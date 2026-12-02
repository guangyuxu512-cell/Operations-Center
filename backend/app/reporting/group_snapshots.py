"""Periodically report a consistent candidate-group catalogue and counts."""
from datetime import UTC, datetime
import json
import time
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.reporting.events import SOURCE, enqueue
from app.reporting.models import GroupSnapshotState, ReportingOutbox
from app.selection.models import Candidate, Group

COLLECTION = 'candidate-groups'
ORDER = 'group-snapshot:' + COLLECTION


class SnapshotUnavailable(Exception):
    pass


async def _lookup(client, base, token, path, params):
    async with client.stream('GET', base + path, params=params,
                             headers={'Authorization': 'Bearer ' + token}) as response:
        if response.status_code != 200:
            raise SnapshotUnavailable('receiver_unavailable')
        result = bytearray()
        async for chunk in response.aiter_bytes():
            result.extend(chunk)
            if len(result) > 1024 * 1024:
                raise SnapshotUnavailable('invalid_receipt')
        try:
            value = json.loads(result)
        except (ValueError, UnicodeError):
            raise SnapshotUnavailable('invalid_receipt') from None
        if not isinstance(value, dict):
            raise SnapshotUnavailable('invalid_receipt')
        return value


def _chunks(groups):
    chunks, current = [], []
    for group in groups:
        tentative = current + [group]
        # Leave room for snapshot metadata and JSON serialization differences.
        size = len(json.dumps(tentative, ensure_ascii=False).encode('utf-8'))
        if current and (len(tentative) > 50 or size > 14000):
            chunks.append(current)
            current = [group]
        else:
            current = tentative
    chunks.append(current)
    if len(chunks) > 10000:
        raise SnapshotUnavailable('snapshot_too_large')
    return chunks


async def sample(database, client, base, token, now=None):
    """Reconcile last snapshot before creating a new one; never hold locks over HTTP."""
    now = int(time.time()) if now is None else now
    with database.sessions() as session:
        state = session.get(GroupSnapshotState, COLLECTION)
        local = ((state.sequence, state.snapshot_id, state.part_count, state.created_at)
                 if state else (0, '', 0, 0))
        parts = session.scalars(select(ReportingOutbox).where(ReportingOutbox.ordering_key == ORDER,
            ReportingOutbox.state_sequence >= local[0] * 10001,
            ReportingOutbox.state_sequence < (local[0] + 1) * 10001).order_by(
                ReportingOutbox.state_sequence)).all() if local[0] else []
        local_parts = [(p.payload['detail']['partIndex'], p.event_id, p.state) for p in parts]
    params = {'source': SOURCE, 'collection': COLLECTION}
    watermark = await _lookup(client, base, token, '/api/v1/reporting/group-collections/watermark', params)
    if watermark.get('source') != SOURCE or watermark.get('collection') != COLLECTION:
        raise SnapshotUnavailable('invalid_receipt')
    maximum = watermark.get('maxSnapshotSequence') or 0
    current = watermark.get('currentSnapshotSequence') or 0
    if type(maximum) is not int or type(current) is not int or maximum < 0 or current < 0 or current > maximum:
        raise SnapshotUnavailable('invalid_receipt')
    if maximum > local[0] or (maximum == local[0] and maximum and watermark.get('maxSnapshotId') != local[1]):
        raise SnapshotUnavailable('snapshot_identity_conflict')
    if local[0]:
        if len(local_parts) != local[2] or [p[0] for p in local_parts] != list(range(local[2])):
            raise SnapshotUnavailable('local_snapshot_incomplete')
        if any(p[2] == 'conflict' for p in local_parts):
            raise SnapshotUnavailable('snapshot_identity_conflict')
        if maximum < local[0] and any(p[2] == 'sent' for p in local_parts):
            raise SnapshotUnavailable('receiver_behind')
        if maximum == local[0]:
            remote = await _lookup(client, base, token,
                f'/api/v1/reporting/group-collections/snapshots/{local[0]}', params)
            if (remote.get('source') != SOURCE or remote.get('collection') != COLLECTION
                    or remote.get('snapshotId') != local[1] or remote.get('snapshotSequence') != local[0]
                    or remote.get('partCount') != local[2] or not isinstance(remote.get('receivedParts'), list)):
                raise SnapshotUnavailable('snapshot_identity_conflict')
            received = {p.get('partIndex'): p.get('eventId') for p in remote['receivedParts'] if isinstance(p, dict)}
            if len(received) != len(remote['receivedParts']) or any(
                    (i in received and received[i] != event_id) or (status == 'sent' and i not in received)
                    for i, event_id, status in local_parts):
                raise SnapshotUnavailable('snapshot_part_conflict')
        if any(p[2] != 'sent' for p in local_parts):
            return False
        if (maximum != local[0] or current != local[0] or watermark.get('currentSnapshotId') != local[1]
                or not remote.get('completed')):
            raise SnapshotUnavailable('receiver_behind')
        if now - local[3] < 300:
            return False
    with database.sessions.begin() as session:
        insert = pg_insert if session.get_bind().dialect.name == 'postgresql' else sqlite_insert
        session.execute(insert(GroupSnapshotState).values(collection=COLLECTION, sequence=0,
            snapshot_id='', part_count=0, created_at=0).on_conflict_do_nothing(index_elements=['collection']))
        state = session.scalar(select(GroupSnapshotState).where(
            GroupSnapshotState.collection == COLLECTION).with_for_update())
        if (state.sequence, state.snapshot_id, state.part_count, state.created_at) != local:
            return False
        groups = [{'id': group_id, 'name': name, 'productCount': count} for group_id, name, count in
            session.execute(select(Group.id, Group.name, func.count(Candidate.id)).outerjoin(
                Candidate, Candidate.group_id == Group.id).group_by(Group.id, Group.name).order_by(Group.id))]
        chunks = _chunks(groups)
        sequence, snapshot_id = state.sequence + 1, str(uuid4())
        observed = datetime.fromtimestamp(now, UTC).isoformat()
        for index, group_chunk in enumerate(chunks):
            payload = {'schemaVersion': '1.0', 'eventId': str(uuid4()), 'eventType': 'group.snapshot',
                'source': SOURCE, 'occurredAt': observed, 'subject': {'type': 'group_collection', 'id': COLLECTION},
                'status': 'observed', 'detail': {'snapshotId': snapshot_id, 'snapshotSequence': sequence,
                    'partIndex': index, 'partCount': len(chunks), 'groups': group_chunk}}
            enqueue(session, payload, ordering_key=ORDER, state_sequence=sequence * 10001 + index)
        state.sequence, state.snapshot_id, state.part_count, state.created_at = sequence, snapshot_id, len(chunks), now
    return True
