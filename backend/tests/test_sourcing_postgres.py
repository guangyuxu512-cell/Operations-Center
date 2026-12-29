"""Run only against a deliberately created, migrated local test database."""
import os
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.config import Settings
from app.main import create_app
from app.selection.models import Base, CapturedProduct, Group, NativeCollectionJob
from app.sourcing.models import SourcingDraft


@pytest.fixture
def sourcing_database_url():
    database_url = os.environ.get('OPS_SOURCING_TEST_URL') or os.environ.get('OPS_TEST_POSTGRES_URL')
    if not database_url:
        pytest.skip('需要显式的隔离 PostgreSQL 测试库')
    parsed = make_url(database_url)
    assert parsed.get_backend_name() == 'postgresql' and parsed.host in {'127.0.0.1', 'localhost'}
    assert parsed.database in {'operations_sourcing_test', 'ops_ci_selection'}
    schema = 'sourcing_test_' + uuid4().hex
    assert re.fullmatch(r'sourcing_test_[0-9a-f]{32}', schema)
    admin_engine = create_engine(database_url)
    with admin_engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    scoped = parsed.update_query_dict({'options':'-csearch_path=' + schema})
    engine = create_engine(scoped)
    try:
        Base.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(Group.__table__.insert().values(id=str(uuid4()), name='测试组',
                name_key='测试组', purpose='custom', created_at=1))
        yield scoped.render_as_string(hide_password=False)
    finally:
        engine.dispose()
        with admin_engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin_engine.dispose()


def test_concurrent_account_slots_do_not_claim_the_same_job(tmp_path, sourcing_database_url):
    database_url = sourcing_database_url
    settings = Settings(database_url=database_url, state_dir=tmp_path, admin_token=secrets.token_urlsafe(40),
                        recovery_key=secrets.token_urlsafe(40))
    app = create_app(settings)
    admin = {'Authorization':'Bearer ' + settings.admin_token}
    with TestClient(app) as client:
        group = client.get('/api/v1/groups', headers=admin).json()['groups'][0]['groupId']
        token = client.post('/api/v1/tokens', headers=admin, json={'name':'test-worker',
            'permissions':['sourcing.worker'],'groupIds':[group]}).json()['token']
        worker = {'Authorization':'Bearer ' + token}
        for number in (1, 2, 3, 4):
            product_id = '5' + str(uuid4().int)[:18]
            candidate = client.post('/api/v1/candidates', headers=admin,
                json={'productId':product_id,'groupId':group}).json()['candidateId']
            job_id = str(uuid4())
            with app.state.database.sessions.begin() as session:
                session.add(NativeCollectionJob(id=job_id, candidate_id=candidate, task_id=uuid4().hex,
                    state='completed', item_status='saved', created_at=1, updated_at=1))
                session.flush()
                session.add(CapturedProduct(candidate_id=candidate, submission_id=job_id,
                    payload_sha256='a'*64,captured_at=1,payload={'productId':product_id,
                        'mainImages':['https://images.example.test/test.jpg'],
                        'skus':[{'skuId':'sku','specs':[{'name':'颜色','value':'白色'}]}]}))
            assert client.post(f'/api/v1/candidates/{candidate}/sourcing/jobs', headers=admin,
                               json={'operation':'search'}).status_code == 202
        gate = Barrier(2)
        def claim(slot):
            gate.wait()
            return client.post('/api/v1/sourcing/worker/claim', headers=worker, json={'slotId':slot})
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, [str(uuid4()), str(uuid4())]))
        assert all(response.status_code == 200 for response in results)
        jobs = [response.json()['job'] for response in results]
        assert all(jobs) and jobs[0]['jobId'] != jobs[1]['jobId']
        slot = str(uuid4())
        gate = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            same_slot = list(pool.map(claim, [slot, slot]))
        assert all(response.status_code in (200, 409) for response in same_slot)
        claimed = [response.json()['job']['jobId'] for response in same_slot if response.status_code == 200]
        assert claimed and len(set(claimed)) == 1
        # A concurrent search is not a logged-in price read.
        overview = '/api/v1/sourcing/worker/overview'
        assert client.get(overview, headers=admin).json()['progress']['groups'] == {}
        response = client.post(f'/api/v1/candidates/{candidate}/sourcing/jobs', headers=admin,
                               json={'operation': 'detail', 'offerId': '123456789'})
        assert response.status_code == 202
        detail = client.get(overview, headers=admin).json()['progress']['groups'][group]['loginDetail']
        assert (detail['total'], detail['done'], detail['running']) == (1, 0, 0)


def test_recovered_job_is_claimed_once_across_concurrent_slots(tmp_path, sourcing_database_url, monkeypatch):
    from app.sourcing import jobs, presence
    now = [2_000_000_000]
    clock = SimpleNamespace(time=lambda: now[0])
    monkeypatch.setattr(jobs, 'time', clock)
    monkeypatch.setattr(presence, 'time', clock)
    settings = Settings(database_url=sourcing_database_url, state_dir=tmp_path, admin_token=secrets.token_urlsafe(40),
                        recovery_key=secrets.token_urlsafe(40))
    app = create_app(settings)
    admin = {'Authorization':'Bearer ' + settings.admin_token}
    with TestClient(app) as client:
        group = client.get('/api/v1/groups', headers=admin).json()['groups'][0]['groupId']
        token = client.post('/api/v1/tokens', headers=admin, json={'name':'worker',
            'permissions':['sourcing.worker'], 'groupIds':[group]}).json()['token']
        worker = {'Authorization':'Bearer ' + token}
        candidate_id = client.post('/api/v1/candidates', headers=admin,
            json={'productId':'123456789','groupId':group}).json()['candidateId']
        submission = str(uuid4())
        with app.state.database.sessions.begin() as session:
            session.add(NativeCollectionJob(id=submission, candidate_id=candidate_id, task_id=uuid4().hex,
                state='completed', item_status='saved', created_at=1, updated_at=1))
            session.flush()
            session.add(CapturedProduct(candidate_id=candidate_id, submission_id=submission,
                payload_sha256='a'*64, captured_at=1, payload={'productId':'123456789',
                    'mainImages':['https://images.example.test/main.jpg'], 'skus':[]}))
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing/jobs'
        job = client.post(prefix, headers=admin, json={'operation':'search'}).json()
        first_slot = str(uuid4())
        first = client.post('/api/v1/sourcing/worker/claim', headers=worker, json={'slotId':first_slot}).json()['job']
        assert client.post('/api/v1/sourcing/worker/jobs/'+job['jobId']+'/result', headers=worker,
            json={'slotId':first_slot, 'leaseId':first['leaseId'], 'status':'failed',
                  'errorCode':'VERIFICATION_REQUIRED'}).status_code == 200
        now[0] += 61
        installation = str(uuid4())
        assert client.put('/api/v1/sourcing/worker/presence', headers=worker, json={
            'installationId':installation, 'deviceName':'test', 'appVersion':'0.1.15',
            'accounts':[{'accountId':str(uuid4()), 'name':'test', 'sessionStatus':'valid',
                'sessionCheckedAt':now[0], 'workStatus':'idle'}]}).status_code == 204
        gate = Barrier(2)
        def claim(slot):
            gate.wait()
            return client.post('/api/v1/sourcing/worker/claim', headers=worker,
                               json={'slotId':slot, 'installationId':installation})
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(claim, [str(uuid4()), str(uuid4())]))
        assert all(response.status_code == 200 for response in responses)
        claimed = [response.json()['job'] for response in responses if response.json()['job'] is not None]
        assert len(claimed) == 1 and claimed[0]['jobId'] == job['jobId'] and claimed[0]['attempts'] == 2


def test_concurrent_sku_searches_keep_sources_separate_and_deduplicate(tmp_path, sourcing_database_url):
    settings = Settings(database_url=sourcing_database_url, state_dir=tmp_path, admin_token=secrets.token_urlsafe(40),
                        recovery_key=secrets.token_urlsafe(40))
    app = create_app(settings)
    admin = {'Authorization':'Bearer ' + settings.admin_token}
    with TestClient(app) as client:
        group = client.get('/api/v1/groups', headers=admin).json()['groups'][0]['groupId']
        worker_token = client.post('/api/v1/tokens', headers=admin, json={'name':'test-worker',
            'permissions':['sourcing.worker'], 'groupIds':[group]}).json()['token']
        worker = {'Authorization':'Bearer ' + worker_token}
        product_id = '5' + str(uuid4().int)[:18]
        candidate = client.post('/api/v1/candidates', headers=admin,
            json={'productId':product_id,'groupId':group}).json()['candidateId']
        submission_id = str(uuid4())
        with app.state.database.sessions.begin() as session:
            session.add(NativeCollectionJob(id=submission_id, candidate_id=candidate, task_id=uuid4().hex,
                state='completed', item_status='saved', created_at=1, updated_at=1))
            session.flush()
            session.add(CapturedProduct(candidate_id=candidate, submission_id=submission_id,
                payload_sha256='a'*64, captured_at=1, payload={'productId':product_id,
                    'mainImages':['https://images.example.test/main.jpg','https://images.example.test/main-2.jpg'], 'skus':[
                        {'skuId':'red','image':'https://images.example.test/red.jpg','specs':[{'value':'红'}]},
                        {'skuId':'blue','image':'https://images.example.test/blue.jpg','specs':[{'value':'蓝'}]},
                    ]}))
        endpoint = f'/api/v1/candidates/{candidate}/sourcing/jobs'
        inputs = [{'skuId':'red'}]*3 + [{'skuId':'blue'}]*3 + [{},
            {'imageUrl':'https://images.example.test/main-2.jpg'}, {'imageUrl':'https://images.example.test/main-2.jpg'}]
        gate = Barrier(len(inputs))
        def submit(choice):
            gate.wait()
            return client.post(endpoint, headers=admin, json={'operation':'search', **choice})
        with ThreadPoolExecutor(max_workers=len(inputs)) as pool:
            created = list(pool.map(submit, inputs))
        assert all(response.status_code == 202 for response in created)
        job_ids = [response.json()['jobId'] for response in created]
        assert len(set(job_ids[:3])) == 1 and len(set(job_ids[3:6])) == 1
        assert job_ids[7] == job_ids[8]
        assert len({job_ids[0],job_ids[3],job_ids[6],job_ids[7]}) == 4

        gate = Barrier(4)
        def claim(_):
            gate.wait()
            return client.post('/api/v1/sourcing/worker/claim', headers=worker, json={'slotId':str(uuid4())})
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(claim, range(4)))
        assert all(response.status_code == 200 for response in results)
        claims = [response.json()['job'] for response in results]
        assert {row['jobId'] for row in claims} == {job_ids[0],job_ids[3],job_ids[6],job_ids[7]}
        paths = {job_ids[0]:'red.jpg', job_ids[3]:'blue.jpg', job_ids[6]:'main.jpg', job_ids[7]:'main-2.jpg'}
        assert all(row['imageUrl'].endswith('/'+paths[row['jobId']]) for row in claims)


def test_concurrent_transfers_write_one_product(tmp_path, sourcing_database_url):
    database_url = sourcing_database_url
    token_file = tmp_path / 'product-write.token'
    token_file.write_text('synthetic-test-token', encoding='utf-8')
    token_file.chmod(0o600)
    settings = Settings(legacy_candidate_pricing=True, database_url=database_url, state_dir=tmp_path, admin_token=secrets.token_urlsafe(40),
        recovery_key=secrets.token_urlsafe(40), product_library_origin='https://pdc.example.test',
        product_library_write_token_file=token_file)
    app = create_app(settings)
    calls = []
    def pdc(request):
        calls.append(request.method)
        if request.method == 'GET':
            return httpx.Response(200, json={'items': []})
        time.sleep(0.3)
        return httpx.Response(200, json={'productId':'manual:123456789'})
    app.state.product_library_transport = httpx.MockTransport(pdc)
    admin = {'Authorization':'Bearer ' + settings.admin_token}
    with TestClient(app) as client:
        group = client.get('/api/v1/groups', headers=admin).json()['groups'][0]['groupId']
        product_id = '5' + str(uuid4().int)[:18]
        candidate_id = client.post('/api/v1/candidates', headers=admin,
            json={'productId':product_id, 'groupId':group}).json()['candidateId']
        job_id = str(uuid4())
        with app.state.database.sessions.begin() as session:
            session.add(NativeCollectionJob(id=job_id, candidate_id=candidate_id, task_id=uuid4().hex,
                state='completed', item_status='saved', created_at=1, updated_at=1))
            session.flush()
            session.add(CapturedProduct(candidate_id=candidate_id, submission_id=job_id,
                payload_sha256='a'*64, captured_at=1, payload={'productId':product_id, 'title':'测试商品',
                    'mainImages':['https://images.example.test/test.jpg'], 'detailImages':[],
                    'skus':[{'skuId':'original-1', 'stock':999, 'image':'https://images.example.test/white.jpg',
                             'specs':[{'name':'颜色', 'value':'白色'}]}]}))
            session.add(SourcingDraft(candidate_id=candidate_id, capture_sha256='a'*64, updated_at=1,
                payload={'ready':True, 'offerUrl':'https://detail.1688.com/offer/123456789.html',
                    'skus':[{'skuId':'original-1', 'status':'matched', 'supplierSkuId':'supplier-1',
                             'supplierSpec':'白色', 'unitPrice':'8.50', 'salePrice':'20.00'}]}))
        gate = Barrier(2)
        def transfer(_):
            gate.wait()
            return client.post(f'/api/v1/candidates/{candidate_id}/sourcing/transfer', headers=admin, json={})
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(transfer, (1, 2)))
        assert all(response.status_code == 200 for response in results)
        assert all(response.json()['productId'] == 'manual:123456789' for response in results)
        assert calls == ['GET', 'POST']


def test_transfer_in_progress_blocks_deleting_selected_supplier(tmp_path, sourcing_database_url):
    import asyncio
    from test_sourcing_multi import body, seed_capture
    token_file = tmp_path / 'product-write.token'
    token_file.write_text('synthetic-test-token', encoding='utf-8')
    token_file.chmod(0o600)
    settings = Settings(legacy_candidate_pricing=True, database_url=sourcing_database_url, state_dir=tmp_path, admin_token=secrets.token_urlsafe(40),
        recovery_key=secrets.token_urlsafe(40), product_library_origin='https://pdc.example.test',
        product_library_write_token_file=token_file)
    app = create_app(settings)
    submitted, finish = Event(), Event()
    async def pdc(request):
        if request.method == 'GET':
            return httpx.Response(200, json={'items':[]})
        submitted.set()
        for _ in range(1500):
            if finish.is_set():
                break
            await asyncio.sleep(0.01)
        assert finish.is_set()
        return httpx.Response(200, json={'productId':'manual:123456789'})
    app.state.product_library_transport = httpx.MockTransport(pdc)
    admin = {'Authorization':'Bearer '+settings.admin_token}
    with TestClient(app) as client:
        group = client.get('/api/v1/groups', headers=admin).json()['groups'][0]['groupId']
        candidate_id = client.post('/api/v1/candidates', headers=admin,
            json={'productId':'123456789','groupId':group}).json()['candidateId']
        seed_capture(client, candidate_id)
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing'
        assert client.put(prefix+'/ai-draft', headers=admin, json=body()).status_code == 200
        offer = client.get(prefix, headers=admin).json()['offers'][0]['offerId']
        with ThreadPoolExecutor(max_workers=2) as pool:
            future = pool.submit(client.post, prefix+'/transfer', headers=admin, json={})
            assert submitted.wait(timeout=15)
            try:
                assert client.delete(prefix+'/offers/'+offer, headers=admin).status_code == 409
            finally:
                finish.set()
            assert future.result(timeout=15).status_code == 200
        assert any(item['offerId'] == offer for item in client.get(prefix, headers=admin).json()['offers'])


def test_concurrent_sourcing_reads_writes_and_selection_complete(tmp_path, sourcing_database_url):
    from test_sourcing_multi import body, seed_capture
    url = make_url(sourcing_database_url)
    url = url.update_query_dict({'options':url.query['options'] + ' -clock_timeout=5000'})
    settings = Settings(database_url=url.render_as_string(hide_password=False), state_dir=tmp_path,
        admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40))
    app = create_app(settings)
    admin = {'Authorization':'Bearer '+settings.admin_token}
    with TestClient(app) as client:
        group = client.get('/api/v1/groups', headers=admin).json()['groups'][0]['groupId']
        candidate_id = client.post('/api/v1/candidates', headers=admin,
            json={'productId':'123456789','groupId':group}).json()['candidateId']
        seed_capture(client, candidate_id)
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing'
        initial = client.put(prefix+'/ai-draft', headers=admin, json=body())
        assert initial.status_code == 200
        code = initial.json()['skus'][0]['merchantCode']
        workspace = client.get(prefix, headers=admin).json()
        match_id = next(item['matchId'] for item in workspace['matches']
                        if item['skuId'] == 'sku-0' and not item['selected'])
        gate = Barrier(8)
        def operation(index):
            gate.wait(timeout=10)
            if index % 4 == 0:
                return client.put(prefix+'/ai-draft', headers=admin, json=body())
            if index % 4 == 1:
                return client.patch(prefix+'/matches/'+match_id+'/selection', headers=admin, json={'selected':True})
            if index % 4 == 2:
                return client.get(prefix, headers=admin)
            return client.get('/api/v1/sourcing/sku/'+code, headers=admin)
        with ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(operation, range(8)))
        assert all(response.status_code == 200 for response in responses), [
            (response.status_code, response.text[:200]) for response in responses if response.status_code != 200]
        final = client.get('/api/v1/sourcing/sku/'+code, headers=admin).json()
        assert final['selected'] is not None and sum(item['selected'] for item in final['candidates']) == 1


def test_postgres_migration_preserves_old_supplier_rows(tmp_path, monkeypatch):
    from pathlib import Path
    from alembic import command
    from alembic.config import Config
    database_url = os.environ.get('OPS_TEST_POSTGRES_URL')
    if not database_url:
        pytest.skip('需要显式的隔离 PostgreSQL 测试库')
    parsed = make_url(database_url)
    assert parsed.get_backend_name() == 'postgresql' and parsed.host in {'127.0.0.1', 'localhost'}
    assert parsed.database in {'operations_sourcing_test', 'ops_ci_selection'}
    schema = 'migration_test_' + uuid4().hex
    assert re.fullmatch(r'migration_test_[0-9a-f]{32}', schema)
    admin_engine = create_engine(database_url)
    with admin_engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    scoped = parsed.update_query_dict({'options':'-csearch_path=' + schema})
    engine = create_engine(scoped)
    monkeypatch.setenv('OPS_DATABASE_URL', scoped.render_as_string(hide_password=False))
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root/'alembic.ini'))
    config.set_main_option('script_location', str(root/'migrations'))
    try:
        command.upgrade(config, '0013_sourcing_presence')
        with engine.begin() as conn:
            group = conn.scalar(text("SELECT id FROM ops_groups WHERE purpose='sourcing'"))
            conn.execute(text("INSERT INTO ops_candidates(id,platform,product_id,category_path,group_id,source_status,selected_at,updated_at) "
                              "VALUES('candidate','douyin','123456789','[]',:group_id,'pending',1,1)"), {'group_id':group})
            conn.execute(text("INSERT INTO ops_source_offers(id,candidate_id,platform,url,url_hash,title,created_at,updated_at) "
                              "VALUES('offer','candidate','pinduoduo','https://pdd.example.test/item',:hash,'原链接',1,1)"), {'hash':'a'*64})
            conn.execute(text("INSERT INTO ops_source_matches(id,offer_id,candidate_id,library_product_id,sku_id,sku_name,"
                              "source_spec,unit_price,quantity,selected,created_at,updated_at) "
                              "VALUES('match','offer','candidate','operations:candidate','sku-1','白色','白色',8.5,1,true,1,1)"))
        command.upgrade(config, 'head')
        with engine.begin() as conn:
            assert conn.execute(text("SELECT title,ai_info FROM ops_source_offers WHERE id='offer'")).one() == ('原链接', None)
            assert conn.execute(text("SELECT sku_id,selected,merchant_code,ai_info FROM ops_source_matches WHERE id='match'")).one() == ('sku-1', True, None, None)
            conn.execute(text("UPDATE ops_source_matches SET merchant_code='SY123' WHERE id='match'"))
        with pytest.raises(RuntimeError, match='SKU 编码记录不为空'):
            command.downgrade(config, '0013_sourcing_presence')
    finally:
        engine.dispose()
        with admin_engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin_engine.dispose()
