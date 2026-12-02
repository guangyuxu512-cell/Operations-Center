import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.reporting.dispatcher import finish, reserve, send
from app.reporting.models import ReportingOutbox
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
