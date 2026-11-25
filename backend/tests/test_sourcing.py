import secrets

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.config import Settings
from app.main import create_app
from app.sourcing.models import SourceMatch


def setup_app(tmp_path):
    token_file = tmp_path / 'pdc-read.token'
    token_file.write_text('synthetic-pdc-token', encoding='utf-8')
    token_file.chmod(0o600)
    settings = Settings(database_url=f"sqlite+pysqlite:///{(tmp_path / 'ops.db').as_posix()}",
        state_dir=tmp_path, admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40),
        local_schema=True, product_library_origin='https://pdc.example.test', product_library_token_file=token_file)
    app = create_app(settings)
    calls = []
    def pdc(request):
        calls.append(request)
        assert request.method == 'GET' and request.headers['authorization'] == 'Bearer synthetic-pdc-token'
        if request.url.path == '/api/v1/products':
            return httpx.Response(200, json={'items': [{'product_id': 'manual:11111111',
                'source_platform': 'douyin', 'source_product_id': '123456789'}]})
        if request.url.path == '/api/v1/products/manual:11111111':
            return httpx.Response(200, json={'product': {'product_id': 'manual:11111111',
                'source_platform': 'douyin', 'source_product_id': '123456789', 'title': '收纳盒',
                'main_image_url': 'https://images.example.test/main.jpg'},
                'skus': [{'sku_id': 'sku-white', 'sku_name': '白色两只装', 'current_price': '29.90', 'image_rel_path': 'white.jpg'},
                         {'sku_id': 'sku-black', 'sku_name': '黑色两只装', 'current_price': '30.00', 'image_rel_path': 'black.jpg'}],
                'images': [{'image_type': 'sku', 'rel_path': 'white.jpg', 'source_url': 'https://images.example.test/white.jpg'},
                           {'image_type': 'sku', 'rel_path': 'black.jpg', 'source_url': '', 'sort_order': 7}]})
        if request.url.path == '/api/v1/products/manual:11111111/images/sku/7':
            return httpx.Response(200, content=b'png-preview', headers={'Content-Type':'image/png'})
        return httpx.Response(404)
    app.state.product_library_transport = httpx.MockTransport(pdc)
    return app, {'Authorization': 'Bearer ' + settings.admin_token}, calls


def candidate(client, headers):
    source = next(row['groupId'] for row in client.get('/api/v1/groups', headers=headers).json()['groups'] if row['purpose'] == 'sourcing')
    response = client.post('/api/v1/candidates', headers=headers, json={'productId': '123456789', 'groupId': source})
    assert response.status_code == 201
    return response.json()['candidateId'], source


def test_offers_skus_selection_and_legacy_data_remain_separate(tmp_path):
    app, headers, calls = setup_app(tmp_path)
    with TestClient(app) as client:
        candidate_id, _ = candidate(client, headers)
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing'
        assert client.patch(f'/api/v1/candidates/{candidate_id}/source', headers=headers,
            json={'status':'approved', 'reference':'old-reference'}).status_code == 200
        assert client.post(prefix+'/offers', headers=headers,
            json={'platform':'pinduoduo', 'url':'javascript:alert(1)'}).status_code == 422
        pdd = client.post(prefix+'/offers', headers=headers,
            json={'platform':'pinduoduo', 'url':'https://pdd.example.test/item/1', 'title':'拼多多'}).json()
        ali = client.post(prefix+'/offers', headers=headers,
            json={'platform':'1688', 'url':'https://1688.example.test/item/2', 'title':'1688'}).json()
        assert not calls  # Saving links never contacts a supplier or triggers collection.
        assert client.post(prefix+'/offers', headers=headers,
            json={'platform':'1688', 'url':'https://1688.example.test/item/2'}).status_code == 409
        product = client.get(prefix+'/product', headers=headers).json()['product']
        assert product['productLibraryId'] == 'manual:11111111'
        assert product['skus'][0]['imageUrl'] == 'https://images.example.test/white.jpg'
        assert product['skus'][1]['imageIndex'] == 7
        assert len(product['skuImages']) == 2
        image = client.get(prefix+'/product/images/7', headers=headers)
        assert image.status_code == 200 and image.content == b'png-preview' and image.headers['content-type'] == 'image/png'
        assert client.get(prefix+'/product/images/8', headers=headers).status_code == 404
        body = {'libraryProductId':'manual:11111111', 'skuId':'sku-white', 'sourceSpec':'白色两只装',
                'unitPrice':'12.50', 'quantity':1, 'shipping':None}
        first = client.post(prefix+'/offers/'+pdd['offerId']+'/matches', headers=headers, json=body)
        assert first.status_code == 201 and first.json()['selected'] is False
        second = client.post(prefix+'/offers/'+ali['offerId']+'/matches', headers=headers,
                             json={**body, 'sourceSpec':'白色单只', 'quantity':2, 'unitPrice':'4.00'}).json()
        assert second['goodsCost'] == '8.00' and second['totalCost'] is None
        first_id, second_id = first.json()['matchId'], second['matchId']
        edited = client.put(prefix+'/matches/'+second_id, headers=headers,
            json={'sourceSpec':'白色单只', 'unitPrice':'4.00', 'quantity':2, 'shipping':'3.50'})
        assert edited.status_code == 200 and edited.json()['totalCost'] == '11.50'
        assert client.patch(prefix+'/matches/'+first_id+'/selection', headers=headers, json={'selected':True}).status_code == 200
        assert client.patch(prefix+'/matches/'+second_id+'/selection', headers=headers, json={'selected':True}).status_code == 200
        result = client.get(prefix, headers=headers).json()
        assert len(result['offers']) == 2 and len(result['matches']) == 2
        assert [row['matchId'] for row in result['matches'] if row['selected']] == [second_id]
        assert result['candidate']['sourcing'] == {'offerCount':2, 'selectedCount':1}
        assert result['previousSource']['reference'] == 'old-reference'
        with pytest.raises(IntegrityError):
            with app.state.database.sessions.begin() as session:
                session.get(SourceMatch, first_id).selected = True
        assert client.put(prefix+'/offers/'+ali['offerId'], headers=headers,
            json={'platform':'1688','url':'https://1688.example.test/different'}).status_code == 409
        assert client.delete(prefix+'/offers/'+ali['offerId'], headers=headers).status_code == 204
        assert len(client.get(prefix, headers=headers).json()['matches']) == 1
        assert client.delete(f'/api/v1/candidates/{candidate_id}', headers=headers).status_code == 204


def test_sku_must_belong_to_candidate_and_permissions_remain_scoped(tmp_path):
    app, headers, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        candidate_id, group_id = candidate(client, headers)
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing'
        offer_id = client.post(prefix+'/offers', headers=headers,
            json={'platform':'pinduoduo','url':'https://pdd.example.test/item'}).json()['offerId']
        body = {'libraryProductId':'manual:11111111','skuId':'not-the-product-sku','sourceSpec':'规格'}
        assert client.post(prefix+'/offers/'+offer_id+'/matches', headers=headers, json=body).status_code == 409
        token = client.post('/api/v1/tokens', headers=headers, json={'name':'受限',
            'permissions':['candidate.read','candidate.source'], 'groupIds':[group_id]}).json()['token']
        scoped = {'Authorization':'Bearer '+token}
        assert client.get(prefix, headers=scoped).status_code == 200
        assert client.get(prefix+'/product', headers=scoped).status_code == 403
        assert client.get(prefix+'/product/images/7', headers=scoped).status_code == 403
        assert client.post(prefix+'/offers/'+offer_id+'/matches', headers=scoped,
                           json={**body,'skuId':'sku-white'}).status_code == 403
        write_only_token = client.post('/api/v1/tokens', headers=headers, json={'name':'无候选读取',
            'permissions':['candidate.source','collection.read'], 'groupIds':[group_id]}).json()['token']
        assert client.post(prefix+'/offers/'+offer_id+'/matches', headers={'Authorization':'Bearer '+write_only_token},
                           json={**body,'skuId':'sku-white'}).status_code == 403
        other = next(row['groupId'] for row in client.get('/api/v1/groups', headers=headers).json()['groups'] if row['purpose'] == 'ready')
        other_token = client.post('/api/v1/tokens', headers=headers, json={'name':'另组',
            'permissions':['candidate.read','candidate.source','collection.read'], 'groupIds':[other]}).json()['token']
        assert client.get(prefix, headers={'Authorization':'Bearer '+other_token}).status_code == 404


def test_link_only_works_when_product_library_is_unavailable(tmp_path):
    app, headers, _ = setup_app(tmp_path)
    app.state.product_library_transport = httpx.MockTransport(lambda _request: httpx.Response(503))
    with TestClient(app) as client:
        candidate_id, _ = candidate(client, headers)
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing'
        assert client.post(prefix+'/offers', headers=headers,
            json={'platform':'pinduoduo','url':'https://pdd.example.test/item'}).status_code == 201
        assert client.get(prefix+'/product', headers=headers).status_code == 503
        assert len(client.get(prefix, headers=headers).json()['offers']) == 1
