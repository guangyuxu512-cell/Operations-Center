from dataclasses import replace
from uuid import uuid4
from types import SimpleNamespace
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text

from app.selection.models import CapturedProduct, NativeCollectionJob
from app.sourcing.models import SourcingJob
from app.sourcing.sku_codes import with_merchant_codes
from app.sourcing.supplier_images import supplier_sku_images
from app.selection.service import DomainError
from test_sourcing import candidate, setup_app


def seed_capture(client, candidate_id):
    collection_id = str(uuid4())
    with client.app.state.database.sessions.begin() as session:
        session.add(NativeCollectionJob(id=collection_id, candidate_id=candidate_id, task_id=uuid4().hex,
            state='completed', item_status='saved', created_at=1, updated_at=1))
        session.flush()
        session.add(CapturedProduct(candidate_id=candidate_id, submission_id=collection_id, captured_at=1,
            payload_sha256='a'*64, payload={'productId':'123456789', 'title':'测试商品',
                'mainImages':['https://images.example.test/main.jpg'], 'detailImages':[],
                'skus':[{'skuId':f'sku-{i}', 'stock':999, 'image':f'https://images.example.test/{i}.jpg',
                         'specs':[{'name':'颜色', 'value':f'颜色{i}', 'image':None}]} for i in range(5)]}))
        for offer in ('123450001', '123450002', '123450003'):
            session.add(SourcingJob(id=str(uuid4()), candidate_id=candidate_id, capture_sha256='a'*64,
                operation='detail', offer_id=offer, state='success', attempts=1, created_at=1, updated_at=1,
                result={'offerId':offer, 'priceSource':'dropship_selector', 'shippingRegionCode':None,
                    'skus':[{'skuId':f'{offer}-{i}', 'spec':f'货源颜色{i}', 'unitPrice':'8.50',
                             'imageUrl':f'https://img.alicdn.com/{offer}-{i}.jpg'} for i in range(5)]}))


def body():
    urls = [f'https://detail.1688.com/offer/{offer}.html' for offer in ('123450001','123450002','123450003')]
    return {'captureVersion':'a'*64,
        'offers':[{'platform':'1688', 'url':url, 'title':f'供应商{i}', 'aiScore':95-i,
                   'imageUrl':f'https://img.alicdn.com/offer{i}.jpg'} for i,url in enumerate(urls)],
        'skus':[{'skuId':f'sku-{i}', 'status':'matched', 'salePrice':'20.00',
                 'candidates':[{'offerUrl':urls[i % 3], 'supplierSkuId':f'{("123450001","123450002","123450003")[i % 3]}-{i}',
                     'supplierSpec':f'货源颜色{i}', 'unitPrice':'8.50', 'aiScore':95-i, 'selected':True},
                    {'offerUrl':urls[(i+1) % 3], 'supplierSkuId':f'{("123450001","123450002","123450003")[(i+1) % 3]}-{i}',
                     'supplierSpec':f'货源颜色{i}', 'unitPrice':'8.50', 'aiScore':80-i, 'selected':False}]}
                for i in range(5)]}


def test_missing_source_sku_ids_use_unique_specifications_without_changing_receipt():
    item = SimpleNamespace(platform='douyin', product_id='123456789')
    payload = {'skus':[{'skuId':'','specs':[{'name':'颜色','value':'红色'}]},
                       {'skuId':'','specs':[{'name':'颜色','value':'蓝色'}]}]}
    result = with_merchant_codes(item, payload)
    assert all(row['skuId'].startswith('local-') and row['merchantCode'].startswith('SY') for row in result['skus'])
    assert result['skus'][0]['skuId'] != result['skus'][1]['skuId']
    assert payload['skus'][0]['skuId'] == '' and 'merchantCode' not in payload['skus'][0]
    reverse = with_merchant_codes(item, {'skus':list(reversed(payload['skus']))})
    assert reverse['skus'][0]['merchantCode'] == result['skus'][1]['merchantCode']
    with pytest.raises(DomainError):
        with_merchant_codes(item, {'skus':[payload['skus'][0], payload['skus'][0]]})


def test_manual_price_change_does_not_claim_to_be_platform_verified(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        candidate_id, _ = candidate(client, admin, legacy=False)
        seed_capture(client, candidate_id)
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing'
        assert client.put(prefix+'/ai-draft', headers=admin, json=body()).status_code == 200
        match = next(item for item in client.get(prefix, headers=admin).json()['matches']
                     if item['skuId'] == 'sku-0' and item['selected'])
        assert match['priceSource'] == 'dropship_selector'
        unchanged = {'sourceSpec':match['sourceSpec'], 'unitPrice':match['unitPrice'],
                     'quantity':match['quantity'], 'shipping':match['shipping'], 'aiScore':90}
        response = client.put(prefix+'/matches/'+match['matchId'], headers=admin, json=unchanged)
        assert response.status_code == 200 and response.json()['priceSource'] == 'dropship_selector'
        response = client.put(prefix+'/matches/'+match['matchId'], headers=admin,
                              json={**unchanged, 'unitPrice':'9.99'})
        assert response.status_code == 200 and response.json()['priceSource'] == 'manual'
        code = response.json()['merchantCode']
        assert client.get('/api/v1/sourcing/sku/'+code, headers=admin).json()['selected']['priceSource'] == 'manual'


def test_one_piece_freight_flows_into_matching_without_guessing_other_quantities(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        candidate_id, _ = candidate(client, admin, legacy=False)
        seed_capture(client, candidate_id)
        with app.state.database.sessions.begin() as session:
            job = session.scalar(select(SourcingJob).where(SourcingJob.candidate_id == candidate_id,
                SourcingJob.offer_id == '123450001'))
            rows = [dict(row, shipping='2.80') if row['skuId'] == '123450001-0' else row for row in job.result['skus']]
            job.result = {**job.result, 'shippingRegionCode':'445200', 'skus':rows}
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing'
        payload = body()
        assert client.put(prefix+'/ai-draft', headers=admin, json=payload).status_code == 200
        match = next(item for item in client.get(prefix, headers=admin).json()['matches']
                     if item['skuId'] == 'sku-0' and item['selected'])
        assert match['shipping'] == '2.80' and match['totalCost'] == '11.30'
        payload['skus'][0]['candidates'][0]['shipping'] = '0'
        assert client.put(prefix+'/ai-draft', headers=admin, json=payload).status_code == 409
        payload['skus'][0]['candidates'][0].update({'shipping':None, 'quantity':2})
        assert client.put(prefix+'/ai-draft', headers=admin, json=payload).status_code == 200
        match = next(item for item in client.get(prefix, headers=admin).json()['matches']
                     if item['skuId'] == 'sku-0' and item['selected'])
        assert match['shipping'] is None and match['totalCost'] is None


def test_legacy_detail_price_requires_a_fresh_one_piece_read(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        candidate_id, _ = candidate(client, admin, legacy=False)
        seed_capture(client, candidate_id)
        with app.state.database.sessions.begin() as session:
            job = session.scalar(select(SourcingJob).where(SourcingJob.candidate_id == candidate_id,
                SourcingJob.offer_id == '123450001'))
            job.result = {key:value for key,value in job.result.items() if key != 'shippingRegionCode'}
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing'
        response = client.put(prefix+'/ai-draft', headers=admin, json=body())
        assert response.status_code == 409 and '多件价' in response.text
        with app.state.database.session() as session:
            job = session.scalar(select(SourcingJob).where(SourcingJob.candidate_id == candidate_id,
                SourcingJob.offer_id == '123450001'))
            assert 'shippingRegionCode' not in job.result and job.result['skus'][0]['unitPrice'] == '8.50'


def test_supplier_images_require_the_same_offer_version_sku_spec_and_permission(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        candidate_id, group = candidate(client, admin, legacy=False)
        seed_capture(client, candidate_id)
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing'
        assert client.put(prefix+'/ai-draft', headers=admin, json=body()).status_code == 200
        # A newer detail from another capture must not replace the matched image.
        # A newer receipt with a mismatched spec or an unsafe image must not
        # fall back to an older image and appear to be the current SKU.
        with app.state.database.sessions.begin() as session:
            for offer, version, sku_id, spec, image in [
                ('123450001', 'a'*64, '123450001-0', '其他规格', 'https://img.alicdn.com/wrong.jpg'),
                ('123450002', 'a'*64, '123450002-0', '货源颜色0', 'https://example.test/not-1688.jpg'),
                ('123450003', 'b'*64, '123450003-2', '货源颜色2', 'https://img.alicdn.com/other-version.jpg'),
            ]:
                session.add(SourcingJob(id=str(uuid4()), candidate_id=candidate_id, capture_sha256=version,
                    operation='detail', offer_id=offer, state='success', attempts=1, created_at=10, updated_at=10,
                    result={'skus':[{'skuId':sku_id, 'spec':spec, 'imageUrl':image}]}))
        matches = client.get(prefix, headers=admin).json()['matches']
        selected = next(x for x in matches if x['skuId']=='sku-0' and x['selected'])
        alternative = next(x for x in matches if x['skuId']=='sku-0' and not x['selected'])
        third_offer = next(x for x in matches if x['skuId']=='sku-2' and x['selected'])
        assert selected['supplierSkuImageUrl'] is None
        assert alternative['supplierSkuImageUrl'] is None
        assert third_offer['supplierSkuImageUrl'] == 'https://img.alicdn.com/123450003-2.jpg'
        limited = client.post('/api/v1/tokens', headers=admin, json={'name':'仅候选读取',
            'permissions':['candidate.read'], 'groupIds':[group]}).json()['token']
        limited_view = client.get(prefix, headers={'Authorization':'Bearer '+limited})
        assert limited_view.status_code == 200
        assert all(x['supplierSkuImageUrl'] is None for x in limited_view.json()['matches'])


def test_supplier_images_batch_many_offers_with_identical_sku_ids(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        candidate_id, _ = candidate(client, admin, legacy=False)
        with app.state.database.sessions.begin() as session:
            offers, matches = [], []
            for index in range(205):
                offer_id = str(100000000 + index)
                offers.append(SimpleNamespace(id=offer_id, platform='1688',
                    url=f'https://detail.1688.com/offer/{offer_id}.html'))
                matches.append(SimpleNamespace(id=f'match-{index}', offer_id=offer_id, source_spec='白色',
                    ai_info={'captureVersion':'a'*64, 'supplierSkuId':'shared-sku'}))
                session.add(SourcingJob(id=str(uuid4()), candidate_id=candidate_id, capture_sha256='a'*64,
                    operation='detail', offer_id=offer_id, state='success', attempts=1, created_at=1, updated_at=1,
                    result={'skus':[{'skuId':'shared-sku', 'spec':'白色',
                                     'imageUrl':f'https://img.alicdn.com/{offer_id}.jpg'}]}))
        queries = []
        def count_jobs(_conn, _cursor, statement, _parameters, _context, _many):
            if 'ops_sourcing_jobs' in statement.lower(): queries.append(statement)
        event.listen(app.state.database.engine, 'before_cursor_execute', count_jobs)
        try:
            with app.state.database.session() as session:
                images = supplier_sku_images(session, candidate_id, matches, offers)
        finally:
            event.remove(app.state.database.engine, 'before_cursor_execute', count_jobs)
        assert len(queries) == 2 and len(images) == 205
        assert all(images[f'match-{index}'] == f'https://img.alicdn.com/{100000000 + index}.jpg'
                   for index in range(205))


def test_migration_preserves_existing_links_and_refuses_to_drop_ai_metadata(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path/'migration.db').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root/'alembic.ini'))
    config.set_main_option('script_location', str(root/'migrations'))
    command.upgrade(config, '0013_sourcing_presence')
    engine = create_engine(url)
    with engine.begin() as conn:
        group = conn.scalar(text("SELECT id FROM ops_groups WHERE purpose='sourcing'"))
        conn.execute(text("INSERT INTO ops_candidates(id,platform,product_id,category_path,group_id,source_status,selected_at,updated_at) "
                          "VALUES('candidate','douyin','123456789','[]',:group_id,'pending',1,1)"), {'group_id':group})
        conn.execute(text("INSERT INTO ops_source_offers(id,candidate_id,platform,url,url_hash,title,created_at,updated_at) "
                          "VALUES('offer','candidate','pinduoduo','https://pdd.example.test/item',:hash,'原链接',1,1)"),
                     {'hash':'a'*64})
        conn.execute(text("INSERT INTO ops_source_matches(id,offer_id,candidate_id,library_product_id,sku_id,sku_name,"
                          "source_spec,unit_price,quantity,selected,created_at,updated_at) "
                          "VALUES('match','offer','candidate','operations:candidate','sku-1','白色','白色',8.5,1,1,1,1)"))
    command.upgrade(config, 'head')
    with engine.begin() as conn:
        row = conn.execute(text("SELECT title,ai_info FROM ops_source_offers WHERE id='offer'")).one()
        assert row == ('原链接', None)
        match = conn.execute(text("SELECT sku_id,selected,merchant_code,ai_info FROM ops_source_matches WHERE id='match'")).one()
        assert match == ('sku-1', 1, None, None)
        conn.execute(text("UPDATE ops_source_matches SET merchant_code='SY123' WHERE id='match'"))
    with pytest.raises(RuntimeError, match='SKU 编码记录不为空'):
        command.downgrade(config, '0013_sourcing_presence')
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT merchant_code FROM ops_source_matches WHERE id='match'")) == 'SY123'
    engine.dispose()


def test_multiple_suppliers_and_sku_codes_share_workspace_and_transfer(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    token = tmp_path/'write.token'
    token.write_text('synthetic-write-token', encoding='utf-8')
    token.chmod(0o600)
    received = []
    def pdc(request):
        if request.method == 'GET':
            return httpx.Response(200, json={'items':[]})
        import json
        received.append(json.loads(request.content))
        return httpx.Response(200, json={'productId':'manual:987654321'})
    app.state.product_library_transport = httpx.MockTransport(pdc)
    with TestClient(app) as client:
        app.state.settings = replace(app.state.settings, product_library_write_token_file=token)
        candidate_id, group_id = candidate(client, admin, legacy=False)
        seed_capture(client, candidate_id)
        capture_url = f'/api/v1/candidates/{candidate_id}/capture'
        capture = client.get(capture_url, headers=admin).json()
        codes = [sku['merchantCode'] for sku in capture['product']['skus']]
        assert len(set(codes)) == 5 and all(code.startswith('SY') for code in codes)
        assert [sku['merchantCode'] for sku in client.get(capture_url, headers=admin).json()['product']['skus']] == codes
        with app.state.database.sessions() as session:
            assert 'merchantCode' not in session.get(CapturedProduct, candidate_id).payload['skus'][0]
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing'
        saved = client.put(prefix+'/ai-draft', headers=admin, json=body())
        assert saved.status_code == 200, saved.text
        draft = saved.json()
        assert draft['ready'] and len(draft['offers']) == 3 and draft['offerUrl'] is None
        assert [sku['merchantCode'] for sku in draft['skus']] == codes
        workspace = client.get(prefix, headers=admin).json()
        assert len(workspace['offers']) == 3 and len(workspace['matches']) == 10
        assert sum(match['selected'] for match in workspace['matches']) == 5
        assert {offer['aiScore'] for offer in workspace['offers']} == {95,94,93}
        assert all(match['supplierSkuImageUrl'] == f"https://img.alicdn.com/{match['supplierSkuId']}.jpg"
                   for match in workspace['matches'])
        assert draft['skus'][0]['supplierSkuImageUrl'] == 'https://img.alicdn.com/123450001-0.jpg'
        assert {item['supplierSkuImageUrl'] for item in draft['skus'][0]['candidates']} == {
            'https://img.alicdn.com/123450001-0.jpg', 'https://img.alicdn.com/123450002-0.jpg'}
        alt = next(match for match in workspace['matches'] if match['skuId'] == 'sku-0' and not match['selected'])
        lookup = client.get('/api/v1/sourcing/sku/'+codes[0], headers=admin)
        assert lookup.status_code == 200 and len(lookup.json()['candidates']) == 2
        assert lookup.json()['selected']['supplierSkuId'].startswith('123450001')
        assert lookup.json()['selected']['supplierSkuImageUrl'] == 'https://img.alicdn.com/123450001-0.jpg'
        limited = client.post('/api/v1/tokens', headers=admin, json={'name':'SKU 查看',
            'permissions':['candidate.read','collection.read'], 'groupIds':[group_id]}).json()['token']
        assert client.get('/api/v1/sourcing/sku/'+codes[0], headers={'Authorization':'Bearer '+limited}).status_code == 200
        other = next(row['groupId'] for row in client.get('/api/v1/groups', headers=admin).json()['groups']
                     if row['purpose'] == 'ready')
        restricted = client.post('/api/v1/tokens', headers=admin, json={'name':'其他组',
            'permissions':['candidate.read','collection.read'], 'groupIds':[other]}).json()['token']
        assert client.get('/api/v1/sourcing/sku/'+codes[0], headers={'Authorization':'Bearer '+restricted}).status_code == 404
        assert client.patch(prefix+'/matches/'+alt['matchId']+'/selection', headers=admin, json={'selected':True}).status_code == 200
        updated = client.get(prefix+'/ai-draft', headers=admin).json()
        assert updated['skus'][0]['supplierSkuId'] == alt['supplierSkuId']
        assert updated['skus'][0]['supplierSkuImageUrl'] == 'https://img.alicdn.com/123450002-0.jpg'
        assert updated['skus'][0]['offerUrl'].endswith('/123450002.html') and updated['ready']
        assert client.get('/api/v1/sourcing/sku/'+codes[0], headers=admin).json()['selected']['supplierSkuId'] == alt['supplierSkuId']
        price = client.patch(prefix+'/skus/sku-0/sale-price', headers=admin,
                             json={'captureVersion':'a'*64, 'salePrice':'21.50'})
        assert price.status_code == 200 and price.json()['skus'][0]['salePrice'] == '21.50'
        assert client.patch(prefix+'/skus/sku-0/sale-price', headers=admin,
                            json={'captureVersion':'b'*64, 'salePrice':'22.00'}).status_code == 409
        result = client.post(prefix+'/transfer', headers=admin, json={})
        assert result.status_code == 200, result.text
        product = received[0]
        assert 'sourcing' not in product and '1688.com' not in str(product)
        assert [row['merchantCode'] for row in product['edit']['specStructure']['skus']] == codes
        assert [row['price'] for row in product['edit']['specStructure']['skus']] == ['21.50'] + ['20.00'] * 4
        assert client.post(prefix+'/transfer', headers=admin, json={}).json() == result.json()
        assert len(received) == 1


def test_multi_supplier_validation_does_not_overwrite_existing_matches(tmp_path):
    app, headers, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        candidate_id, _ = candidate(client, headers, legacy=False)
        seed_capture(client, candidate_id)
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing'
        initial = body()
        assert client.put(prefix+'/ai-draft', headers=headers, json=initial).status_code == 200
        invalid = body()
        invalid['skus'][0]['candidates'][0]['unitPrice'] = '8.51'
        assert client.put(prefix+'/ai-draft', headers=headers, json=invalid).status_code == 409
        invalid = body()
        invalid['skus'][0]['candidates'][1]['selected'] = True
        assert client.put(prefix+'/ai-draft', headers=headers, json=invalid).status_code == 422
        workspace = client.get(prefix, headers=headers).json()
        assert len(workspace['offers']) == 3 and sum(match['selected'] for match in workspace['matches']) == 5


def test_default_sourcing_group_and_more_than_three_offers(tmp_path):
    app, headers, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        created = client.post('/api/v1/candidates', headers=headers, json={'productId':'123456789'})
        assert created.status_code == 201
        candidate_id = created.json()['candidateId']
        sourcing = next(group for group in client.get('/api/v1/groups', headers=headers).json()['groups']
                        if group['purpose'] == 'sourcing')
        assert created.json()['groupId'] == sourcing['groupId']
        seed_capture(client, candidate_id)
        draft = body()
        for i in range(9):
            draft['offers'].append({'platform':'pinduoduo', 'url':f'https://pdd.example.test/item/{i}',
                                    'title':f'额外货源{i}', 'aiScore':80-i})
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing'
        response = client.put(prefix+'/ai-draft', headers=headers, json=draft)
        assert response.status_code == 200 and len(response.json()['offers']) == 12
        assert len(client.get(prefix, headers=headers).json()['offers']) == 12


def test_interrupted_transfer_recovers_without_creating_a_duplicate(tmp_path):
    app, headers, _ = setup_app(tmp_path, legacy_pricing=True)
    token = tmp_path/'write.token'
    token.write_text('synthetic-write-token', encoding='utf-8')
    token.chmod(0o600)
    saved = {}
    calls = []
    def pdc(request):
        import json
        calls.append(request.method + ' ' + request.url.path)
        if request.method == 'POST':
            saved.update(json.loads(request.content))
            raise httpx.ReadTimeout('synthetic connection loss after commit', request=request)
        if request.url.path == '/api/v1/products':
            items = ([{'product_id':'manual:987654321', 'source_platform':'douyin',
                       'source_product_id':'123456789'}] if saved else [])
            return httpx.Response(200, json={'items':items})
        if request.url.path == '/api/v1/products/manual:987654321':
            return httpx.Response(200, json={'transferRef':saved['transferRef']})
        return httpx.Response(404)
    app.state.product_library_transport = httpx.MockTransport(pdc)
    with TestClient(app) as client:
        app.state.settings = replace(app.state.settings, product_library_write_token_file=token)
        candidate_id, _ = candidate(client, headers, legacy=False)
        seed_capture(client, candidate_id)
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing'
        assert client.put(prefix+'/ai-draft', headers=headers, json=body()).status_code == 200
        assert client.post(prefix+'/transfer', headers=headers, json={}).status_code == 503
        second = client.post(prefix+'/transfer', headers=headers, json={})
        assert second.status_code == 200 and second.json()['productId'] == 'manual:987654321'
        assert sum(call == 'POST /api/v1/products' for call in calls) == 1
