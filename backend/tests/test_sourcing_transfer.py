from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.selection.models import Candidate, CapturedProduct, NativeAttributeBackfill, NativeCollectionJob
from app.sourcing.models import SourcingJob, SourcingTransfer
from test_sourcing import candidate, setup_app


@pytest.mark.parametrize('matching_leaf', [True, False])
@pytest.mark.parametrize('supplemented', [True, False])
def test_transfer_uses_verified_selection_category_and_capture_attributes(tmp_path, matching_leaf, supplemented):
    import json

    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    token_file = tmp_path / 'pdc-write.token'
    token_file.write_text('synthetic-write-token', encoding='utf-8')
    token_file.chmod(0o600)
    received = []
    def pdc(request):
        if request.url.path == '/api/v1/category-lookup/tree':
            parent = json.loads(request.content)['parentId']
            branches = {'0': [{'id': '10', 'name': '家居', 'isLeaf': False}],
                        '10': [{'id': '11', 'name': '厨具', 'isLeaf': False}],
                        '11': [{'id': '12' if matching_leaf else '13', 'name': '餐具', 'isLeaf': True}]}
            return httpx.Response(200, json={'shopId': 'shop', 'shops': [], 'items': branches[parent]})
        if request.method == 'GET':
            return httpx.Response(200, json={'items': []})
        received.append(json.loads(request.content))
        return httpx.Response(200, json={'productId': 'manual:987654321'})
    app.state.product_library_transport = httpx.MockTransport(pdc)
    with TestClient(app) as client:
        app.state.settings = replace(app.state.settings, product_library_write_token_file=token_file)
        candidate_id, _ = candidate(client, admin)
        collection_id = str(uuid4())
        with app.state.database.sessions.begin() as session:
            row = session.get(Candidate, candidate_id)
            row.selection_context = {'sourceCategory': {'platform': 'douyin', 'productId': '123456789',
                'leafCategoryId': '12', 'path': ['智能家居', '家居', '厨具', '餐具']}}
            session.add(NativeCollectionJob(id=collection_id, candidate_id=candidate_id, task_id=uuid4().hex,
                state='completed', item_status='saved', created_at=1, updated_at=1))
            session.flush()
            attributes = [{'propertyId': '3127', 'name': '材质', 'values': ['塑料', '硅胶']}]
            payload = {'productId': '123456789', 'title': '测试商品',
                    'mainImages': ['https://images.example.test/main.jpg'], 'detailImages': [],
                    'skus': [{'skuId': 'original-1', 'stock': 10, 'specs': [{'name': '颜色', 'value': '白色'}]}]}
            if not supplemented:
                payload['attributes'] = attributes
            session.add(CapturedProduct(candidate_id=candidate_id, submission_id=collection_id,
                payload_sha256='a'*64, captured_at=1, payload=payload))
            session.flush()
            if supplemented:
                session.add(NativeAttributeBackfill(candidate_id=candidate_id, task_id=uuid4().hex,
                    state='saved', attributes=attributes, created_at=1, updated_at=1))
            session.add(SourcingJob(id=str(uuid4()), candidate_id=candidate_id, capture_sha256='a'*64,
                operation='detail', offer_id='123456789', state='success', attempts=1, created_at=1, updated_at=1,
                result={'offerId': '123456789', 'priceSource': 'dropship_selector', 'shippingRegionCode':None, 'skus': [
                    {'skuId': 'supplier-1', 'spec': '白色', 'unitPrice': '8.50', 'stock': 10}]}))
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing'
        draft = {'captureVersion': 'a'*64, 'offerUrl': 'https://detail.1688.com/offer/123456789.html',
                 'skus': [{'skuId': 'original-1', 'status': 'matched', 'supplierSkuId': 'supplier-1',
                           'supplierSpec': '白色', 'unitPrice': '8.50', 'salePrice': '20.00'}]}
        assert client.put(prefix+'/ai-draft', headers=admin, json=draft).status_code == 200
        result = client.post(prefix+'/transfer', headers=admin, json={})
        if matching_leaf:
            assert result.status_code == 200, result.text
            assert received[0]['edit']['category'] == [
                {'id': '10', 'name': '家居'}, {'id': '11', 'name': '厨具'}, {'id': '12', 'name': '餐具'}]
            assert received[0]['edit']['attributes'] == [
                {'id': '3127', 'name': '材质', 'values': [{'name': '塑料'}, {'name': '硅胶'}]}]
        else:
            assert result.status_code == 409 and not received
            with app.state.database.sessions() as session:
                assert session.get(SourcingTransfer, candidate_id) is None
            assert client.put(prefix+'/ai-draft', headers=admin, json=draft).status_code == 200


@pytest.mark.parametrize(('capture_image', 'supplier_image'), [
    (None, 'https://img.alicdn.com/white.jpg'),
    ('https://images.example.test/white.jpg', None),
    (None, None),
])
def test_sku_without_image_can_be_matched_and_transferred(tmp_path, capture_image, supplier_image):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    token_file = tmp_path / 'pdc-write.token'
    token_file.write_text('synthetic-write-token', encoding='utf-8')
    token_file.chmod(0o600)
    received = []

    def pdc(request):
        if request.method == 'GET':
            return httpx.Response(200, json={'items': []})
        import json
        received.append(json.loads(request.content))
        return httpx.Response(200, json={'productId': 'manual:987654321'})

    app.state.product_library_transport = httpx.MockTransport(pdc)
    with TestClient(app) as client:
        app.state.settings = replace(app.state.settings, product_library_write_token_file=token_file)
        candidate_id, _ = candidate(client, admin)
        collection_id = str(uuid4())
        with app.state.database.sessions.begin() as session:
            session.add(NativeCollectionJob(id=collection_id, candidate_id=candidate_id,
                task_id=uuid4().hex, state='completed', item_status='saved', created_at=1, updated_at=1))
            session.flush()
            session.add(CapturedProduct(candidate_id=candidate_id, submission_id=collection_id,
                payload_sha256='a'*64, captured_at=1, payload={'productId':'123456789', 'title':'测试商品',
                    'mainImages':['https://images.example.test/main.jpg'], 'detailImages':[],
                    'skus':[{'skuId':'original-1', 'stock':999, 'image':capture_image,
                             'specs':[{'name':'颜色', 'value':'白色', 'image':None}]}]}))
            session.add(SourcingJob(id=str(uuid4()), candidate_id=candidate_id, capture_sha256='a'*64,
                operation='detail', offer_id='123456789', state='success', attempts=1, created_at=1, updated_at=1,
                result={'offerId':'123456789', 'priceSource':'dropship_selector', 'shippingRegionCode':None, 'skus':[{'skuId':'supplier-1',
                    'spec':'白色', 'unitPrice':'8.50', 'stock':10, 'imageUrl':supplier_image}]}))
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing'
        draft = {'captureVersion':'a'*64, 'offerUrl':'https://detail.1688.com/offer/123456789.html',
                 'skus':[{'skuId':'original-1', 'status':'matched', 'supplierSkuId':'supplier-1',
                          'supplierSpec':'白色', 'unitPrice':'8.50', 'salePrice':'20.00'}]}
        saved = client.put(prefix+'/ai-draft', headers=admin, json=draft)
        assert saved.status_code == 200, saved.text
        assert saved.json()['ready'] is True
        result = client.post(prefix+'/transfer', headers=admin, json={})
        assert result.status_code == 200, result.text
        assert len(received) == 1
        spec = received[0]['edit']['specStructure']
        assert spec['groups'][0]['values'][0]['url'] == (capture_image or '')
        assert spec['skus'][0]['price'] == '20.00'


@pytest.mark.parametrize(('status', 'error'), [
    (422, {'detail': 'synthetic validation error'}),
    (404, {'code': 'PRODUCT_GROUP_NOT_FOUND', 'message': '商品分组不存在'}),
])
def test_priced_capture_moves_once_without_exporting_supplier_data(tmp_path, status, error):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    write_token = tmp_path / 'pdc-write.token'
    write_token.write_text('synthetic-write-token', encoding='utf-8')
    write_token.chmod(0o600)
    requests = []
    rejected = False
    def pdc(request):
        nonlocal rejected
        requests.append(request)
        assert request.headers['authorization'] == 'Bearer synthetic-write-token'
        if request.method == 'GET' and request.url.path == '/api/v1/products':
            return httpx.Response(200, json={'items':[]})
        if request.method == 'POST' and request.url.path == '/api/v1/products':
            import json
            product = json.loads(request.content)
            assert product['sourceProductId'] == '123456789'
            assert 'sourcing' not in product
            assert set(product['transferRef']) == {'candidateId', 'captureVersion', 'draftHash'}
            assert product['edit']['specStructure']['skus'][0]['price'] == '20.00'
            assert product['edit']['specStructure']['skus'][0]['merchantCode'].startswith('SY')
            assert 'detail.1688.com' not in json.dumps(product)
            assert product['edit']['specStructure']['groups'][0]['values'][0]['url'].endswith('white.jpg')
            if not rejected:
                rejected = True
                return httpx.Response(status, json=error)
            return httpx.Response(200, json={'productId':'manual:987654321'})
        return httpx.Response(404)
    app.state.product_library_transport = httpx.MockTransport(pdc)
    with TestClient(app) as client:
        app.state.settings = replace(app.state.settings, product_library_write_token_file=write_token)
        candidate_id, _ = candidate(client, admin)
        collection_id = str(uuid4())
        with app.state.database.sessions.begin() as session:
            session.add(NativeCollectionJob(id=collection_id, candidate_id=candidate_id, task_id=uuid4().hex,
                state='completed', item_status='saved', created_at=1, updated_at=1))
            session.flush()
            session.add(CapturedProduct(candidate_id=candidate_id, submission_id=collection_id,
                payload_sha256='a'*64, captured_at=1, payload={'productId':'123456789','title':'测试商品',
                    'mainImages':['https://images.example.test/main.jpg'],'detailImages':[],
                    'skus':[{'skuId':'original-1','stock':999,'image':'https://images.example.test/white.jpg',
                             'specs':[{'name':'颜色','value':'白色','image':None}]}]}))
            session.add(SourcingJob(id=str(uuid4()), candidate_id=candidate_id, capture_sha256='a'*64,
                operation='detail', offer_id='123456789', state='success', attempts=1, created_at=1, updated_at=1,
                result={'offerId':'123456789','priceSource':'dropship_selector','shippingRegionCode':None,
                        'skus':[{'skuId':'supplier-1','spec':'白色','unitPrice':'8.50','imageUrl':'https://img.alicdn.com/white.jpg'}]}))
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing'
        draft = {'captureVersion':'a'*64,'offerUrl':'https://detail.1688.com/offer/123456789.html',
                 'skus':[{'skuId':'original-1','status':'matched','supplierSkuId':'supplier-1',
                          'supplierSpec':'白色','unitPrice':'8.50','salePrice':'20.00'}]}
        assert client.put(prefix+'/ai-draft', headers=admin, json=draft).json()['ready'] is True
        assert client.post(prefix+'/transfer', headers=admin, json={}).status_code == 409
        # An explicit product validation rejection must leave the draft editable.
        assert client.put(prefix+'/ai-draft', headers=admin, json=draft).status_code == 200
        result = client.post(prefix+'/transfer', headers=admin, json={})
        assert result.status_code == 200 and result.json()['productId'] == 'manual:987654321'
        assert client.post(prefix+'/transfer', headers=admin, json={}).json() == result.json()
        assert len(requests) == 4
        assert client.put(prefix+'/ai-draft', headers=admin, json=draft).status_code == 409
