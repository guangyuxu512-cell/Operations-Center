"""Concurrency and volume checks run only on an explicit isolated PostgreSQL DB."""
import secrets
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, func, insert, select, text
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.main import create_app
from app.selection.models import Candidate, CapturedProduct, Group, NativeCollectionJob
from app.sourcing.models import SkuCodeAssignment, SkuPricingPlan, SourcingDraft, SourcingTransfer
from app.sourcing.sku_codes import assign_new_capture_codes, with_merchant_codes
from test_sourcing_postgres import sourcing_database_url  # noqa: F401
from test_sourcing_pricing import prepared
from test_product_pricing import multiple_skus, plan_body


def test_same_sku_concurrent_allocation_is_idempotent(sourcing_database_url):
    engine = create_engine(sourcing_database_url)
    sessions = sessionmaker(engine)
    barrier = Barrier(4)
    candidate = SimpleNamespace(platform='douyin', product_id='123456789', category_path=['厨房用品'])
    payload = {'skus':[{'skuId':'sku', 'specs':[]}]}

    def allocate(_):
        with sessions.begin() as session:
            barrier.wait()
            assign_new_capture_codes(session, candidate, payload, 1)
        with sessions() as session:
            return with_merchant_codes(candidate, payload, session)['skus'][0]['merchantCode']

    with ThreadPoolExecutor(max_workers=4) as pool:
        codes = list(pool.map(allocate, range(4)))
    assert len(set(codes)) == 1 and codes[0] == 'SYCF000001'
    engine.dispose()


def test_pricing_concurrent_edits_reject_stale_versions(tmp_path, sourcing_database_url):
    app = create_app(Settings(legacy_candidate_pricing=True, database_url=sourcing_database_url, state_dir=tmp_path,
        admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40),
        product_library_origin='https://pdc.example.test'))
    with TestClient(app) as client:
        admin = {'Authorization':'Bearer ' + app.state.settings.admin_token}
        with app.state.database.sessions.begin() as session:
            session.add(Group(id=str(uuid4()), name='找货源', name_key='找货源', purpose='sourcing', created_at=1))
        _, _, base, _ = prepared(client, admin)
        barrier = Barrier(2)
        def edit(price):
            barrier.wait()
            return client.put(base+'/skus/white/pricing-plan', headers=admin,
                json={'captureVersion':'a'*64, 'expectedVersion':0, 'normalPrice':price,
                      'discountZhe':'5', 'stages':[]}).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(edit, ['20','30'])) == [200,409]


def test_shared_promotion_concurrent_writes_are_atomic(tmp_path, sourcing_database_url):
    app = create_app(Settings(legacy_candidate_pricing=True, database_url=sourcing_database_url, state_dir=tmp_path,
        admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40),
        product_library_origin='https://pdc.example.test'))
    with TestClient(app) as client:
        admin = {'Authorization':'Bearer ' + app.state.settings.admin_token}
        with app.state.database.sessions.begin() as session:
            session.add(Group(id=str(uuid4()), name='找货源', name_key='找货源', purpose='sourcing', created_at=1))
        _, base, _ = multiple_skus(client, admin)
        url = base + '/pricing-plan'
        barrier = Barrier(2)

        def edit(discount):
            barrier.wait()
            return client.put(url, headers=admin, json=plan_body(discount=discount))

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(edit, ['5','6']))
        assert sorted(result.status_code for result in results) == [200,409]
        winner = next(result.json() for result in results if result.status_code == 200)
        assert winner['version'] == 1
        assert client.get(url, headers=admin).json() == winner
        assert [sku['listingPrice'] for sku in winner['skus']] == (
            ['40.00','48.00'] if winner['discountZhe'] == '5.00' else ['33.33','40.00'])


def test_100000_codes_concurrent_without_duplicates(sourcing_database_url):
    engine = create_engine(sourcing_database_url, pool_size=8, max_overflow=0)
    sessions = sessionmaker(engine)

    def batch(number):
        candidate = SimpleNamespace(platform='douyin', product_id=str(100000000 + number), category_path=['厨房'])
        payload = {'skus':[{'skuId':f'sku-{item:04d}', 'specs':[]} for item in range(1000)]}
        with sessions.begin() as session:
            assign_new_capture_codes(session, candidate, payload, 1)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(batch, range(100)))
    with sessions() as session:
        count, unique = session.execute(select(func.count(), func.count(func.distinct(SkuCodeAssignment.merchant_code)))).one()
        assert count == unique == 100000
        serial = session.execute(text('SELECT last_value FROM ops_sku_code_sequence WHERE id=1')).scalar_one()
        assert serial == 100000
        assert session.scalar(select(SkuCodeAssignment.merchant_code).where(
            SkuCodeAssignment.product_id == '100000000', SkuCodeAssignment.sku_id == 'sku-0000')).startswith('SYCF')
    engine.dispose()


def test_100000_pricing_records_keep_product_sku_associations(tmp_path, sourcing_database_url):
    """Seed 200 products × 500 SKUs, then verify exact AI reads and deletion."""
    engine = create_engine(sourcing_database_url, pool_size=8, max_overflow=0)
    sessions = sessionmaker(engine)
    group_id = str(uuid4())
    candidates, jobs, captures, drafts, transfers = [], [], [], [], []
    for product_no in range(200):
        candidate_id, job_id = str(uuid4()), str(uuid4())
        original_id, library_id = str(100000000 + product_no), f'manual:{10000000 + product_no}'
        candidates.append({'id':candidate_id, 'platform':'douyin', 'product_id':original_id,
            'category_path':['厨房'], 'group_id':group_id, 'source_status':'pending', 'selected_at':1, 'updated_at':1})
        jobs.append({'id':job_id, 'candidate_id':candidate_id, 'task_id':uuid4().hex,
                     'state':'completed', 'item_status':'saved', 'created_at':1, 'updated_at':1})
        skus = [{'skuId':f'sku-{i:03d}', 'merchantCode':f'SYCF{product_no * 500 + i + 1:06d}',
                 'specs':[{'name':'规格','value':str(i)}]} for i in range(500)]
        captures.append({'candidate_id':candidate_id, 'submission_id':job_id, 'payload_sha256':'a'*64,
                         'captured_at':1, 'payload':{'productId':original_id, 'skus':skus}})
        drafts.append({'candidate_id':candidate_id, 'capture_sha256':'a'*64, 'updated_at':1,
                       'payload':{'schemaVersion':2, 'skus':[{'skuId':sku['skuId'], 'status':'matched',
                                  'salePrice':'40.00', 'reason':''} for sku in skus]}})
        transfers.append({'candidate_id':candidate_id, 'capture_sha256':'a'*64, 'draft_sha256':'b'*64,
                          'product_id':library_id, 'updated_at':1})
    with sessions.begin() as session:
        session.add(Group(id=group_id,name='货源测试',name_key='货源测试',purpose='sourcing',created_at=1))
        session.execute(insert(Candidate), candidates)
        session.execute(insert(NativeCollectionJob), jobs)
        session.execute(insert(CapturedProduct), captures)
        session.execute(insert(SourcingDraft), drafts)
        session.execute(insert(SourcingTransfer), transfers)

    def write_product(product_no):
        candidate_id = candidates[product_no]['id']
        values = [{'candidate_id':candidate_id, 'sku_id':f'sku-{i:03d}', 'capture_sha256':'a'*64,
                   'merchant_code':f'SYCF{product_no * 500 + i + 1:06d}', 'normal_price':'20.00',
                   'discount_zhe':'5.00','listing_price':'40.00','stages':[{'id':'early','name':'前期','gift':'10.00'}],
                   'version':1,'updated_at':1} for i in range(500)]
        with sessions.begin() as session:
            session.execute(insert(SkuPricingPlan), values)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write_product, range(200)))
    with sessions() as session:
        assert session.scalar(select(func.count()).select_from(SkuPricingPlan)) == 100000
        assert session.scalar(select(func.count(func.distinct(SkuPricingPlan.merchant_code)))) == 100000

    read_token = tmp_path / 'library-read.token'
    read_token.write_text('synthetic-token', encoding='utf-8')
    read_token.chmod(0o600)
    app = create_app(Settings(legacy_candidate_pricing=True, database_url=sourcing_database_url, state_dir=tmp_path,
        admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40),
        product_library_origin='https://pdc.example.test', product_library_token_file=read_token))

    def library(request):
        product_id = request.url.path.split('/')[4]
        number = int(product_id.split(':')[1]) - 10000000
        return httpx.Response(200, json={'productId':product_id,'version':'c'*64,'skus':[
            {'skuId':f'library-{i:03d}', 'merchantCode':f'SYCF{number * 500 + i + 1:06d}'} for i in range(500)]})
    app.state.product_library_transport = httpx.MockTransport(library)
    with TestClient(app) as client:
        admin = {'Authorization':'Bearer '+app.state.settings.admin_token}
        for product_no, sku_no in [(0,0), (0,499), (57,143), (199,499)]:
            code = f'SYCF{product_no * 500 + sku_no + 1:06d}'
            url = f'/api/v1/sourcing/products/manual:{10000000 + product_no}/skus/{code}/pricing'
            response = client.get(url, headers=admin)
            assert response.status_code == 200, response.text
            assert response.json()['candidateId'] == candidates[product_no]['id']
            assert response.json()['skuId'] == f'sku-{sku_no:03d}'
            assert response.json()['productLibrarySkuId'] == f'library-{sku_no:03d}'
            assert response.json()['stages'][0]['buyerPrice'] == '10.00'
        assert client.get('/api/v1/sourcing/products/manual:10000000/skus/SYCF100000/pricing', headers=admin).status_code == 404
        with sessions.begin() as session:
            session.execute(delete(SkuPricingPlan).where(SkuPricingPlan.candidate_id == candidates[0]['id'],
                                                         SkuPricingPlan.sku_id == 'sku-000'))
        empty = client.get('/api/v1/sourcing/products/manual:10000000/skus/SYCF000001/pricing', headers=admin)
        assert empty.json()['status'] == 'not_configured'
        assert client.get('/api/v1/sourcing/products/manual:10000000/skus/SYCF000002/pricing', headers=admin).json()['status'] == 'configured'
    engine.dispose()
