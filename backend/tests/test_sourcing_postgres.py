"""Run only against a deliberately created, migrated local test database."""
import os
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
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


def test_concurrent_transfers_write_one_product(tmp_path, sourcing_database_url):
    database_url = sourcing_database_url
    token_file = tmp_path / 'product-write.token'
    token_file.write_text('synthetic-test-token', encoding='utf-8')
    token_file.chmod(0o600)
    settings = Settings(database_url=database_url, state_dir=tmp_path, admin_token=secrets.token_urlsafe(40),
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
