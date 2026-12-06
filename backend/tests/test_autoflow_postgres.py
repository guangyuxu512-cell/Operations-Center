"""Concurrent workflow tests; fixture creates a disposable PostgreSQL schema only."""
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import Settings
from app.database import Database
from app.main import create_app
from app.reporting.models import ReportingOutbox
from app.selection.models import Candidate, CandidateTerminal, Group, SelectionItem, SelectionRun, SelectionWriteback
from app.selection.writeback import process_writeback
from test_selection_writeback import _rank_rows
from test_sourcing_multi import body, seed_capture
from test_sourcing_postgres import sourcing_database_url


def test_concurrent_runs_write_each_product_once_and_respect_tombstones(tmp_path, sourcing_database_url):
    settings = Settings(database_url=sourcing_database_url, state_dir=tmp_path, admin_token=None, recovery_key=None)
    database = Database(settings)
    now, run_ids = int(time.time()), [str(uuid4()) for _ in range(4)]
    ids = [str(1000000000+i) for i in range(100)]
    with database.sessions.begin() as session:
        group_id = session.scalar(select(Group.id))
        for product_id in ids[:10]:
            session.add(CandidateTerminal(platform='douyin',product_id=product_id,reason='rejected',created_at=now))
        for run_id in run_ids:
            session.add(SelectionRun(id=run_id,submission_key=str(uuid4()),state='partial',
                conditions={'platformShopId':'123','industryId':'7','categoryIds':['101'],'period':'7d'},
                target_group_id=group_id,writeback_state='pending',created_at=now,updated_at=now))
        session.flush()
        for run_id in run_ids:
            _rank_rows(session,run_id,ids)
    gate = Barrier(8)
    def run(run_id):
        gate.wait(timeout=30)
        with database.sessions() as session:
            return process_writeback(session,run_id)
    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(run, run_ids * 2))
    assert outcomes.count(True) == 4 and outcomes.count(False) == 4
    with database.sessions() as session:
        assert session.scalar(select(func.count()).select_from(Candidate)) == 90
        assert session.scalar(select(func.count()).select_from(SelectionItem)) == 400
        assert dict(session.execute(select(SelectionWriteback.outcome,func.count()).group_by(
            SelectionWriteback.outcome)).all()) == {'written':90,'dup':270,'skipped_terminal':40}
        assert session.scalar(select(func.count()).select_from(ReportingOutbox)) == 90
        for run in session.scalars(select(SelectionRun)).all():
            assert run.writeback_state == 'completed'
            assert run.writeback_written+run.writeback_dup+run.writeback_skipped_terminal+run.writeback_failed == 100
        assert all(row.selection_context['actualDateRange']['endDate'] == '2026-12-02'
                   for row in session.scalars(select(Candidate)).all())
    database.engine.dispose()


def test_concurrent_deletion_same_request_is_idempotent_and_other_version_conflicts(tmp_path, sourcing_database_url):
    token = secrets.token_urlsafe(40)
    app = create_app(Settings(database_url=sourcing_database_url,state_dir=tmp_path,
                              admin_token=token,recovery_key=secrets.token_urlsafe(40)))
    headers = {'Authorization':'Bearer '+token}
    with TestClient(app) as client:
        group = client.get('/api/v1/groups',headers=headers).json()['groups'][0]['groupId']
        response = client.post('/api/v1/candidates',headers=headers,json={'productId':'123456789','groupId':group})
        assert response.status_code == 201
        cid = response.json()['candidateId']
        seed_capture(client,cid)
        prefix = f'/api/v1/candidates/{cid}/sourcing'
        assert client.put(prefix+'/ai-draft',headers=headers,json=body()).status_code == 200
        same = {'requestId':str(uuid4()),'captureVersion':'a'*64,'skuIds':['sku-1']}
        other = {'requestId':str(uuid4()),'captureVersion':'a'*64,'skuIds':['sku-2']}
        gate = Barrier(3)
        def delete(payload):
            gate.wait(timeout=30)
            response = client.post(prefix+'/skus/delete',headers=headers,json=payload)
            return response.status_code, response.json()
        with ThreadPoolExecutor(max_workers=3) as pool:
            first, repeat, concurrent = list(pool.map(delete,[same,same,other]))
        # Either request can win. Identical retries agree; a different request
        # against the now-obsolete capture is rejected without partial deletion.
        assert first == repeat
        assert sorted((first[0],concurrent[0])) == [200,409]
        current = client.get(prefix+'/ai-draft',headers=headers).json()
        assert len(current['skus']) == 4
        deleted = 'sku-1' if first[0] == 200 else 'sku-2'
        assert deleted not in {x['skuId'] for x in current['skus']}


def test_concurrent_group_status_sequence_and_event_identity(tmp_path, sourcing_database_url):
    token = secrets.token_urlsafe(40)
    app = create_app(Settings(database_url=sourcing_database_url, state_dir=tmp_path,
                              admin_token=token, recovery_key=secrets.token_urlsafe(40)))
    headers = {'Authorization':'Bearer '+token}
    with TestClient(app) as client:
        group = client.get('/api/v1/groups',headers=headers).json()['groups'][0]['groupId']
        path = '/api/v1/ai-workflow/group-status'
        def submit(index):
            return client.post(path,headers=headers,json={'eventId':str(uuid4()),'groupId':group,
                'actorId':'ai-one','status':'working','ttlSeconds':120})
        with ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(submit,range(64)))
        assert all(x.status_code == 200 for x in responses)
        assert sorted(x.json()['stateSequence'] for x in responses) == list(range(1,65))
        event = str(uuid4())
        gate = Barrier(2)
        def conflicting(actor):
            gate.wait(timeout=30)
            return client.post(path,headers=headers,json={'eventId':event,'groupId':group,
                'actorId':actor,'status':'working','ttlSeconds':120})
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(conflicting,['ai-a','ai-b']))
        assert sorted(x.status_code for x in responses) == [200,409]


def test_concurrent_observed_status_never_replaces_newer_completion(tmp_path, sourcing_database_url):
    token = secrets.token_urlsafe(40)
    app = create_app(Settings(database_url=sourcing_database_url, state_dir=tmp_path,
                              admin_token=token, recovery_key=secrets.token_urlsafe(40)))
    headers = {'Authorization':'Bearer '+token}
    with TestClient(app) as client:
        group = client.get('/api/v1/groups', headers=headers).json()['groups'][0]['groupId']
        now = datetime.now(UTC)
        path = '/api/v1/ai-workflow/group-status'
        common = {'groupId': group, 'actorId': 'synthetic-ai', 'ttlSeconds': 180, 'workId': 'job-a'}
        events = [
            {**common, 'eventId': str(uuid4()), 'status': 'working',
             'observedAt': (now - timedelta(seconds=10)).isoformat(), 'activity': '核对商品'},
            {**common, 'eventId': str(uuid4()), 'status': 'completed',
             'observedAt': (now - timedelta(seconds=5)).isoformat()},
        ]
        gate = Barrier(2)
        def submit(payload):
            gate.wait(timeout=30)
            return client.post(path, headers=headers, json=payload).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, events))
        assert results[1] == 200 and results[0] in (200, 409)
        current = client.get(path, headers=headers, params={'groupId': group, 'actorId': 'synthetic-ai'}).json()
        assert current['status'] == 'completed' and current['eventId'] == events[1]['eventId']
