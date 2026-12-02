import asyncio
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.reporting.group_snapshots import COLLECTION, ORDER, SnapshotUnavailable, sample
from app.reporting.models import GroupSnapshotState, ReportingOutbox
from app.selection.models import Group
from test_sourcing import candidate, setup_app


def test_snapshot_counts_resume_and_reconcile_before_publishing(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    receiver = {'max': None, 'id': None, 'current': None, 'current_id': None, 'parts': [], 'complete': False}
    def response(request):
        assert request.url.params['source'] == 'operations-center'
        assert request.url.params['collection'] == COLLECTION
        if request.url.path.endswith('/watermark'):
            return httpx.Response(200, json={'source':'operations-center','collection':COLLECTION,
                'maxSnapshotSequence':receiver['max'], 'maxSnapshotId':receiver['id'],
                'currentSnapshotSequence':receiver['current'], 'currentSnapshotId':receiver['current_id']})
        return httpx.Response(200, json={'source':'operations-center','collection':COLLECTION,
            'snapshotSequence':receiver['max'],'snapshotId':receiver['id'],
            'partCount':receiver['part_count'],'receivedParts':receiver['parts'],'completed':receiver['complete']})
    async def run(now):
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            return await sample(app.state.database, client, 'https://example.test', 'synthetic', now)
    with TestClient(app) as client:
        _, group = candidate(client, admin, legacy=False)
        with app.state.database.sessions.begin() as session:
            session.add_all([Group(id=str(uuid4()), name=f'测试组{i}', name_key=f'测试组{i}',
                purpose='custom', created_at=1) for i in range(105)])
        assert asyncio.run(run(1000)) is True
        with app.state.database.sessions() as session:
            state = session.get(GroupSnapshotState, COLLECTION)
            rows = session.scalars(select(ReportingOutbox).where(ReportingOutbox.ordering_key == ORDER).order_by(
                ReportingOutbox.state_sequence)).all()
            assert state.sequence == 1 and state.part_count == 3
            groups = [item for row in rows for item in row.payload['detail']['groups']]
            assert len(groups) == 107 and next(x for x in groups if x['id'] == group)['productCount'] == 1
            assert all(len(row.payload['detail']['groups']) <= 50 for row in rows)
            receiver.update(max=1, id=state.snapshot_id, part_count=3,
                parts=[{'partIndex':0,'eventId':rows[0].event_id}])
        # The receiver has one part but its acknowledgement was lost; no new snapshot is made.
        assert asyncio.run(run(1400)) is False
        with app.state.database.sessions.begin() as session:
            rows = session.scalars(select(ReportingOutbox).where(ReportingOutbox.ordering_key == ORDER).order_by(
                ReportingOutbox.state_sequence)).all()
            receiver['parts'] = [{'partIndex':i,'eventId':row.event_id} for i,row in enumerate(rows)]
            for row in rows: row.state = 'sent'
            receiver.update(current=1, current_id=receiver['id'], complete=True)
        assert asyncio.run(run(1400)) is True
        with app.state.database.sessions() as session:
            assert session.get(GroupSnapshotState, COLLECTION).sequence == 2
        receiver['max'], receiver['id'] = 3, str(uuid4())
        with pytest.raises(SnapshotUnavailable, match='snapshot_identity_conflict'):
            asyncio.run(run(1800))


def test_snapshot_refuses_receiver_ahead_of_restored_local_database(tmp_path):
    app, _, _ = setup_app(tmp_path)
    def receiver(_):
        return httpx.Response(200, json={'source':'operations-center','collection':COLLECTION,
            'maxSnapshotSequence':7,'maxSnapshotId':str(uuid4()),
            'currentSnapshotSequence':7,'currentSnapshotId':str(uuid4())})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(receiver)) as client:
            return await sample(app.state.database, client, 'https://example.test', 'synthetic', 1000)
    with TestClient(app):
        with pytest.raises(SnapshotUnavailable, match='snapshot_identity_conflict'):
            asyncio.run(run())
        with app.state.database.sessions() as session:
            assert session.get(GroupSnapshotState, COLLECTION) is None
