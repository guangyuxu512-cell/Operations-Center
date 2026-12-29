from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.selection.models import CapturedProduct, NativeCollectionJob
from app.sourcing.models import SourcingJob
from app.sourcing.sku_codes import assign_new_capture_codes, merchant_code, with_merchant_codes
from test_sourcing import candidate, setup_app


def prepared(client, admin):
    candidate_id, group = candidate(client, admin, legacy=False)
    job_id = str(uuid4())
    with client.app.state.database.sessions.begin() as session:
        session.add(NativeCollectionJob(id=job_id, candidate_id=candidate_id, task_id=uuid4().hex,
            state='completed', item_status='saved', created_at=1, updated_at=1))
        session.flush()
        session.add(CapturedProduct(candidate_id=candidate_id, submission_id=job_id,
            payload_sha256='a'*64, captured_at=1, payload={'productId':'123456789', 'title':'测试商品',
                'mainImages':['https://images.example.test/main.jpg'], 'detailImages':[],
                'skus':[{'skuId':'white', 'stock':999, 'image':None,
                         'specs':[{'name':'颜色','value':'白色','image':None}]}]}))
        session.add(SourcingJob(id=str(uuid4()), candidate_id=candidate_id, capture_sha256='a'*64,
            operation='detail', offer_id='123456789', state='success', attempts=1, created_at=1, updated_at=1,
            result={'offerId':'123456789','priceSource':'dropship_selector', 'shippingRegionCode':None, 'skus':[{
                'skuId':'supplier-white', 'spec':'白色', 'unitPrice':'10.00', 'stock':10}]}))
    base = f'/api/v1/candidates/{candidate_id}/sourcing'
    response = client.put(base+'/ai-draft', headers=admin, json={'captureVersion':'a'*64,
        'offerUrl':'https://detail.1688.com/offer/123456789.html', 'skus':[{
            'skuId':'white', 'status':'matched', 'supplierSkuId':'supplier-white',
            'supplierSpec':'白色', 'unitPrice':'10.00', 'shipping':'0', 'salePrice':'20.00'}]})
    assert response.status_code == 200, response.text
    return candidate_id, group, base, response.json()['skus'][0]['merchantCode']


def test_pricing_lifecycle_and_product_id_lookup(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    token = tmp_path / 'write-token'
    token.write_text('synthetic-token', encoding='utf-8')
    token.chmod(0o600)
    posted = []

    def pdc(request):
        if request.url.path.endswith('/sku-identities'):
            code = posted[0]['edit']['specStructure']['skus'][0]['merchantCode']
            return httpx.Response(200, json={'productId':'manual:987654321','version':'c'*64,
                                            'skus':[{'skuId':'pdc-sku-1','merchantCode':code}]})
        if request.method == 'GET':
            return httpx.Response(200, json={'items': []})
        import json
        posted.append(json.loads(request.content))
        return httpx.Response(200, json={'productId':'manual:987654321'})

    app.state.product_library_transport = httpx.MockTransport(pdc)
    with TestClient(app) as client:
        app.state.settings = replace(app.state.settings, product_library_write_token_file=token)
        candidate_id, _, base, code = prepared(client, admin)
        url = base + '/skus/white/pricing-plan'
        assert client.get(url, headers=admin).json()['status'] == 'not_configured'
        body = {'captureVersion':'a'*64, 'expectedVersion':0, 'normalPrice':'20.00', 'discountZhe':'5',
                'stages':[{'id':'early','name':'前期','gift':'10'}, {'id':'later','name':'后期','gift':'5'}]}
        saved = client.put(url, headers=admin, json=body)
        assert saved.status_code == 200, saved.text
        plan = saved.json()
        assert plan['merchantCode'] == code
        assert (plan['normalPrice'], plan['listingPrice'], plan['supplierCost']) == ('20.00','40.00','10.00')
        assert [(x['buyerPrice'],x['grossProfit'],x['grossMarginPercent']) for x in plan['stages']] == [
            ('10.00','-0.80','-8.00'), ('15.00','3.80','25.33')]
        assert client.put(url, headers=admin, json=body).status_code == 409
        assert client.patch(base+'/skus/white/sale-price', headers=admin,
                            json={'captureVersion':'a'*64, 'salePrice':'30.00'}).status_code == 409
        assert client.get(base+'/ai-draft', headers=admin).json()['skus'][0]['salePrice'] == '40.00'
        transfer = client.post(base+'/transfer', headers=admin, json={})
        assert transfer.status_code == 200, transfer.text
        assert posted[0]['edit']['specStructure']['skus'][0]['price'] == '40.00'
        assert posted[0]['edit']['specStructure']['skus'][0]['merchantCode'] == code
        lookup = f'/api/v1/sourcing/products/manual:987654321/skus/{code}/pricing'
        lookup_result = client.get(lookup, headers=admin).json()
        assert lookup_result['stages'] == plan['stages']
        assert lookup_result['productLibrarySkuId'] == 'pdc-sku-1'
        assert client.get(lookup.replace(code, 'other-code'), headers=admin).status_code == 404
        changed = {**body, 'expectedVersion':1, 'stages':[{'id':'later','name':'后期','gift':'2'}]}
        result = client.put(url, headers=admin, json=changed)
        assert result.status_code == 200, result.text
        assert result.json()['version'] == 2 and result.json()['stages'][0]['buyerPrice'] == '18.00'
        assert client.put(url, headers=admin, json={**changed, 'expectedVersion':2, 'normalPrice':'21'}).status_code == 409
        assert client.post(base+'/transfer', headers=admin, json={}).status_code == 200
        assert len(posted) == 1


def test_price_validation_permissions_and_unknown_shipping(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        _, _, base, _ = prepared(client, admin)
        url = base + '/skus/white/pricing-plan'
        good = {'captureVersion':'a'*64, 'expectedVersion':0, 'normalPrice':'20', 'discountZhe':'5',
                'stages':[{'id':'a','name':'阶段','gift':'20'}, {'id':'b','name':'后期','gift':'5'}]}
        assert client.get(url).status_code == 401
        assert client.put(url, headers=admin, json={**good, 'discountZhe':'0'}).status_code == 422
        assert client.put(url, headers=admin, json={**good, 'stages':[{'name':'阶段','gift':'21'}]}).status_code == 422
        assert client.put(url, headers=admin, json={**good, 'captureVersion':'b'*64}).status_code == 409
        plan = client.put(url, headers=admin, json=good).json()
        assert plan['stages'][0]['buyerPrice'] == '0.00'
        assert plan['stages'][0]['grossProfit'] == '-10.00'
        assert plan['stages'][0]['grossMarginPercent'] is None
        with app.state.database.sessions.begin() as session:
            from app.sourcing.models import SourceMatch
            selected = session.query(SourceMatch).filter_by(selected=True).one()
            selected.quantity = 2
            selected.shipping = Decimal('3.50')
        with_shipping = client.get(url, headers=admin).json()
        assert with_shipping['supplierCost'] == '23.50'
        assert (with_shipping['stages'][1]['buyerPrice'], with_shipping['stages'][1]['grossProfit']) == ('15.00', '-9.70')
        with app.state.database.sessions.begin() as session:
            selected = session.query(SourceMatch).filter_by(selected=True).one()
            selected.shipping = None
        read = client.get(url, headers=admin).json()
        assert read['supplierCost'] is None and read['stages'][0]['grossProfit'] is None


def test_new_codes_are_short_ordered_and_old_codes_are_unchanged(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app):
        first = SimpleNamespace(platform='douyin', product_id='987654321', category_path=['厨房用品'])
        old_payload = {'skus':[{'skuId':'a','specs':[]}, {'skuId':'b','specs':[]}]}
        legacy = with_merchant_codes(first, old_payload)['skus']
        assert len(legacy[0]['merchantCode']) == 34
        with app.state.database.sessions.begin() as session:
            assign_new_capture_codes(session, first, old_payload, 100)
        with app.state.database.sessions.begin() as session:
            current = with_merchant_codes(first, old_payload, session)['skus']
            assert [x['merchantCode'] for x in current] == ['SYCF000001', 'SYCF000002']
            assign_new_capture_codes(session, first, old_payload, 101)
        second = SimpleNamespace(platform='douyin', product_id='987654322', category_path=['家居'])
        with app.state.database.sessions.begin() as session:
            assign_new_capture_codes(session, second, {'skus':[{'skuId':'a','specs':[]}]}, 102)
        with app.state.database.sessions() as session:
            assert with_merchant_codes(second, {'skus':[{'skuId':'a','specs':[]}]}, session)['skus'][0]['merchantCode'] == 'SYJJ000003'
            untouched = SimpleNamespace(platform='douyin', product_id='987654323')
            assert with_merchant_codes(untouched, old_payload, session)['skus'][0]['merchantCode'] == merchant_code(untouched, old_payload['skus'][0])
            assert with_merchant_codes(first, old_payload, session)['skus'][0]['merchantCode'] == 'SYCF000001'


def test_pricing_and_library_lookup_respect_permissions_and_groups(tmp_path):
    from app.sourcing.models import SourcingTransfer
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        candidate_id, group, base, code = prepared(client, admin)
        app.state.product_library_transport = httpx.MockTransport(lambda request: httpx.Response(200,
            json={'productId':'manual:12345678','version':'c'*64,'skus':[{'skuId':'pdc-sku','merchantCode':code}]}))
        with app.state.database.sessions.begin() as session:
            session.add(SourcingTransfer(candidate_id=candidate_id, capture_sha256='a'*64,
                draft_sha256='b'*64, product_id='manual:12345678', updated_at=1))
        lookup = f'/api/v1/sourcing/products/manual:12345678/skus/{code}/pricing'
        assert client.get(lookup, headers=admin).json()['status'] == 'not_configured'
        groups = client.get('/api/v1/groups', headers=admin).json()['groups']
        other = next(row['groupId'] for row in groups if row['purpose'] == 'ready')

        def make_token(permissions, selected_group):
            response = client.post('/api/v1/tokens', headers=admin,
                json={'name':str(uuid4()), 'permissions':permissions, 'groupIds':[selected_group]})
            assert response.status_code == 201
            return {'Authorization':'Bearer '+response.json()['token']}

        read_only = make_token(['candidate.read','collection.read'], group)
        wrong_group = make_token(['candidate.read','collection.read'], other)
        missing_collection = make_token(['candidate.read'], group)
        assert client.get(lookup, headers=read_only).status_code == 200
        assert client.get(lookup, headers=wrong_group).status_code == 404
        assert client.get(lookup, headers=missing_collection).status_code == 403
        body = {'captureVersion':'a'*64, 'expectedVersion':0, 'normalPrice':'20', 'discountZhe':'10', 'stages':[]}
        assert client.put(base+'/skus/white/pricing-plan', headers=read_only, json=body).status_code == 403


def test_library_code_mismatch_and_connection_failure_never_return_a_plan(tmp_path):
    from app.sourcing.models import SourcingTransfer
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        candidate_id, _, _, code = prepared(client, admin)
        with app.state.database.sessions.begin() as session:
            session.add(SourcingTransfer(candidate_id=candidate_id, capture_sha256='a'*64,
                draft_sha256='b'*64, product_id='manual:12345678', updated_at=1))
        lookup = f'/api/v1/sourcing/products/manual:12345678/skus/{code}/pricing'
        app.state.product_library_transport = httpx.MockTransport(lambda request: httpx.Response(200,
            json={'productId':'manual:12345678','version':'c'*64,'skus':[{'skuId':'pdc-sku','merchantCode':'changed'}]}))
        assert client.get(lookup, headers=admin).status_code == 409
        app.state.product_library_transport = httpx.MockTransport(lambda request: httpx.Response(200,
            json={'productId':'manual:12345678','version':'c'*64,'skus':[
                {'skuId':'pdc-one','merchantCode':code}, {'skuId':'pdc-two','merchantCode':code}]}))
        assert client.get(lookup, headers=admin).status_code == 409
        app.state.product_library_transport = httpx.MockTransport(lambda request: httpx.Response(503))
        assert client.get(lookup, headers=admin).status_code == 503


def test_code_allocation_rolls_back_and_keeps_existing_upstream_code(tmp_path):
    app, _, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app):
        candidate = SimpleNamespace(platform='douyin', product_id='987654321', category_path=['厨房'])
        payload = {'skus':[{'skuId':'first','specs':[]}, {'skuId':'existing','merchantCode':'KEEP-01','specs':[]}]}
        with pytest.raises(RuntimeError):
            with app.state.database.sessions.begin() as session:
                assign_new_capture_codes(session, candidate, payload, 1)
                raise RuntimeError('synthetic rollback')
        with app.state.database.sessions.begin() as session:
            assign_new_capture_codes(session, candidate, payload, 2)
        with app.state.database.sessions() as session:
            rows = with_merchant_codes(candidate, payload, session)['skus']
            assert rows[0]['merchantCode'] == 'SYCF000001'
            assert rows[1]['merchantCode'] == 'KEEP-01'
