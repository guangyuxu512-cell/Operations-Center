import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.reporting.dispatcher import finish, reserve, send
from app.reporting.models import ReportingOutbox
from app.reporting.api import GroupStatus
from app.reporting.events import digest
from test_sourcing import candidate, setup_app


def test_group_status_is_explicit_scoped_ordered_and_idempotent(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        _, group = candidate(client, admin, legacy=False)
        other = client.post('/api/v1/groups', headers=admin, json={'name':'另一个组'}).json()['groupId']
        issued = client.post('/api/v1/tokens', headers=admin, json={'name':'分组AI',
            'permissions':['group.read','ai.group_status.write'], 'groupIds':[group]}).json()['token']
        scoped = {'Authorization':'Bearer '+issued}
        event = {'eventId':str(uuid4()), 'groupId':group, 'actorId':'selection-ai',
                 'actorName':'选品 AI', 'status':'working', 'ttlSeconds':120}
        path = '/api/v1/ai-workflow/group-status'
        assert client.post(path, json=event).status_code == 401
        assert client.post(path, headers=scoped, json={**event,'groupId':other}).status_code == 404
        first = client.post(path, headers=scoped, json=event)
        assert first.status_code == 200 and first.json()['stateSequence'] == 1
        assert client.post(path, headers=scoped, json=event).json() == first.json()
        assert client.post(path, headers=scoped, json={**event,'status':'idle'}).status_code == 409
        assert client.post(path, headers=scoped, json={**event,'eventId':str(uuid4()), 'status':'completed'}).json()['stateSequence'] == 2
        another = client.post(path, headers=scoped, json={**event,'eventId':str(uuid4()),'actorId':'sourcing-ai'})
        assert another.status_code == 200 and another.json()['stateSequence'] == 1
        current = client.get(path, headers=scoped, params={'groupId':group,'actorId':'selection-ai'}).json()
        assert current['status'] == 'completed' and current['leaseState'] == 'active' and current['delivery'] == 'pending'
        assert client.post(path, headers=scoped, json={**event,'eventId':str(uuid4()),'actorId':'Bearer-secret'}).status_code == 422
        with app.state.database.sessions() as session:
            rows = session.scalars(select(ReportingOutbox).where(ReportingOutbox.ordering_key.is_not(None))).all()
            assert len(rows) == 3 and all(issued not in str(row.payload) for row in rows)
            assert all(row.payload['source'] == 'operations-center' for row in rows)


def test_optional_progress_keeps_legacy_retry_and_tracks_only_real_changes(tmp_path, monkeypatch):
    class FrozenClock(datetime):
        clock = datetime(2026, 12, 7, tzinfo=UTC)
        @classmethod
        def now(cls, tz=None):
            return cls.clock
    monkeypatch.setattr('app.reporting.api.datetime', FrozenClock)
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        _, group = candidate(client, admin, legacy=False)
        path = '/api/v1/ai-workflow/group-status'
        old = {'eventId': str(uuid4()), 'groupId': group, 'actorId': 'ai-one', 'status': 'working'}
        first = client.post(path, headers=admin, json=old)
        assert first.status_code == 200
        # This is the exact fingerprint emitted by the pre-upgrade schema.
        legacy_dump = GroupStatus.model_validate(old).model_dump(mode='json', by_alias=True,
            exclude={'work_id', 'activity', 'completed_count', 'total_count', 'reason_code', 'observed_at'})
        with app.state.database.sessions() as session:
            assert session.get(ReportingOutbox, old['eventId']).request_sha256 == digest(legacy_dump)
        assert client.post(path, headers=admin, json=old).json() == first.json()

        progress = {**old, 'eventId': str(uuid4()), 'workId': 'job-1', 'activity': '核对商品',
                    'completedCount': 3, 'totalCount': 10, 'ttlSeconds': 180}
        assert client.post(path, headers=admin, json=progress).status_code == 200
        with app.state.database.sessions() as session:
            original = session.get(ReportingOutbox, progress['eventId']).payload['detail']
        assert original['workId'] == 'job-1' and original['activity'] == '核对商品'
        assert original['completedCount'] == 3 and original['totalCount'] == 10
        assert original['progressAt']

        FrozenClock.clock += timedelta(seconds=60)
        heartbeat = {**old, 'eventId': str(uuid4()), 'workId': 'job-1', 'ttlSeconds': 180}
        assert client.post(path, headers=admin, json=heartbeat).status_code == 200
        with app.state.database.sessions() as session:
            repeated = session.get(ReportingOutbox, heartbeat['eventId']).payload['detail']
        assert repeated['progressAt'] == original['progressAt']
        assert repeated['completedCount'] == 3 and repeated['activity'] == '核对商品'
        assert client.post(path, headers=admin, json=heartbeat).status_code == 200

        FrozenClock.clock += timedelta(seconds=60)
        changed = {**progress, 'eventId': str(uuid4()), 'completedCount': 4}
        assert client.post(path, headers=admin, json=changed).status_code == 200
        with app.state.database.sessions() as session:
            current = session.get(ReportingOutbox, changed['eventId']).payload['detail']
        assert current['completedCount'] == 4 and current['progressAt'] > original['progressAt']
        phase = {**heartbeat, 'eventId': str(uuid4()), 'activity': '转入商品库'}
        assert client.post(path, headers=admin, json=phase).status_code == 200
        with app.state.database.sessions() as session:
            phase_detail = session.get(ReportingOutbox, phase['eventId']).payload['detail']
        assert phase_detail['activity'] == '转入商品库' and 'completedCount' not in phase_detail
        new_job = {**heartbeat, 'eventId': str(uuid4()), 'workId': 'job-2'}
        assert client.post(path, headers=admin, json=new_job).status_code == 200
        with app.state.database.sessions() as session:
            details = session.get(ReportingOutbox, new_job['eventId']).payload['detail']
        assert 'progressAt' not in details and 'completedCount' not in details and 'activity' not in details
        failed = {**old, 'eventId': str(uuid4()), 'actorId': 'ai-two', 'status': 'failed',
                  'reasonCode': 'SOURCE_UNAVAILABLE'}
        assert client.post(path, headers=admin, json=failed).status_code == 200
        with app.state.database.sessions() as session:
            assert session.get(ReportingOutbox, failed['eventId']).payload['detail']['reasonCode'] == 'SOURCE_UNAVAILABLE'
        assert client.post(path, headers=admin, json={**old, 'eventId': str(uuid4()), 'activity': '核对商品'}).status_code == 422
        assert client.post(path, headers=admin, json={**progress, 'eventId': str(uuid4()), 'completedCount': 11}).status_code == 422
        assert client.post(path, headers=admin, json={**progress, 'eventId': str(uuid4()), 'activity': 'password=secret'}).status_code == 422


def test_delayed_status_keeps_original_time_and_does_not_replace_newer_state(tmp_path, monkeypatch):
    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 7, 0, 10, tzinfo=UTC)
    monkeypatch.setattr('app.reporting.api.datetime', FrozenClock)
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        _, group = candidate(client, admin, legacy=False)
        path = '/api/v1/ai-workflow/group-status'
        stale = {'eventId': str(uuid4()), 'groupId': group, 'actorId': 'ai-delayed', 'status': 'working',
                 'ttlSeconds': 180, 'observedAt': '2026-12-07T00:05:00Z'}
        result = client.post(path, headers=admin, json=stale)
        assert result.status_code == 200
        assert result.json()['occurredAt'].startswith('2026-12-07T00:05:00')
        status = client.get(path, headers=admin, params={'groupId': group, 'actorId': 'ai-delayed'}).json()
        assert status['leaseState'] == 'unconfirmed'
        finished = {**stale, 'eventId': str(uuid4()), 'status': 'completed',
                    'observedAt': '2026-12-07T00:09:30Z'}
        assert client.post(path, headers=admin, json=finished).status_code == 200
        delayed = {**stale, 'eventId': str(uuid4()), 'observedAt': '2026-12-07T00:08:00Z'}
        assert client.post(path, headers=admin, json=delayed).status_code == 409
        tied = {**stale, 'eventId': str(uuid4()), 'observedAt': finished['observedAt']}
        assert client.post(path, headers=admin, json=tied).status_code == 409
        assert client.post(path, headers=admin, json=stale).status_code == 200
        status = client.get(path, headers=admin, params={'groupId': group, 'actorId': 'ai-delayed'}).json()
        assert status['status'] == 'completed'
        future = {**stale, 'eventId': str(uuid4()), 'observedAt': '2026-12-07T00:11:00Z'}
        assert client.post(path, headers=admin, json=future).status_code == 422


def test_report_retry_keeps_original_event_and_blocks_only_its_order(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        _, group = candidate(client, admin, legacy=False)
        path = '/api/v1/ai-workflow/group-status'
        base = {'groupId':group, 'actorId':'ai-a', 'status':'working', 'ttlSeconds':120}
        ids = [str(uuid4()) for _ in range(3)]
        for body in ({**base,'eventId':ids[0]}, {**base,'eventId':ids[1],'status':'completed'},
                     {**base,'eventId':ids[2],'actorId':'ai-b'}):
            assert client.post(path, headers=admin, json=body).status_code == 200
        with app.state.database.sessions() as session:
            while True:
                entry = reserve(session)
                assert entry
                assert entry['eventId'] != ids[1]
                if entry['eventId'] == ids[0]:
                    break
                assert finish(session, entry)
            assert finish(session, entry, 'receiver_unavailable', now=100)
            retry = reserve(session, now=102)
            assert retry['eventId'] == ids[0] and retry['payload'] == entry['payload']
            assert finish(session, retry, 'conflict', now=102)
            remaining = reserve(session, now=9999999999)
            assert remaining is None or remaining['eventId'] != ids[1]


def test_https_receipt_checked_and_network_failure_does_not_drop_event(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    token = tmp_path/'summary.token'
    token.write_text('synthetic-summary-token',encoding='utf-8')
    token.chmod(0o600)
    with TestClient(app):
        settings = replace(app.state.settings, reporting_base_url='https://summary.example.test', reporting_token_file=token)
    payload = {'schemaVersion':'1.0','eventId':str(uuid4()),'eventType':'item.result',
               'source':'operations-center','occurredAt':datetime.now(UTC).isoformat(),
               'subject':{'type':'candidate','id':'test'},'status':'completed','detail':{}}
    entry = {'eventId':payload['eventId'], 'payload':payload}
    def receiver(request):
        assert request.headers['authorization'] == 'Bearer synthetic-summary-token'
        return httpx.Response(201, json={'eventId':payload['eventId'], 'duplicate':False,
                                         'acceptedAt':datetime.now(UTC).isoformat()})
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(receiver)) as client:
            assert await send(client, settings, entry) is None
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(201, json={'eventId':'wrong'}))) as client:
            assert await send(client, settings, entry) == 'invalid_receipt'
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: (_ for _ in ()).throw(httpx.ConnectError('offline')))) as client:
            assert await send(client, settings, entry) == 'receiver_unavailable'
    asyncio.run(go())
