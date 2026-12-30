from dataclasses import replace
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from app.selection.models import CapturedProduct
from app.sourcing.models import SourcingJob
from test_sourcing import candidate, setup_app
from test_sourcing_multi import body, seed_capture


def test_delete_skus_preserves_survivors_and_transfers_only_them(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    token = tmp_path / 'pdc-write.token'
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
        cid, _ = candidate(client, admin, legacy=False)
        seed_capture(client, cid)
        base = f'/api/v1/candidates/{cid}/sourcing'
        saved = client.put(base+'/ai-draft', headers=admin, json=body())
        assert saved.status_code == 200 and saved.json()['ready'] is True
        codes = {item['skuId']:item['merchantCode'] for item in saved.json()['skus']}
        plan = {'captureVersion':'a'*64, 'expectedVersion':0, 'normalPrice':'20.00',
                'discountZhe':'5', 'stages':[{'name':'初期','gift':'5'}]}
        assert client.put(base+'/skus/sku-0/pricing-plan', headers=admin, json=plan).status_code == 200
        req = {'requestId':str(uuid4()), 'captureVersion':'a'*64, 'skuIds':['sku-1','sku-3']}
        result = client.post(base+'/skus/delete', headers=admin, json=req)
        assert result.status_code == 200, result.text
        version = result.json()['captureVersion']
        assert version != 'a'*64 and result.json()['remainingSkuCount'] == 3
        assert client.post(base+'/skus/delete', headers=admin, json=req).json() == result.json()
        assert client.post(base+'/skus/delete', headers=admin, json={**req,'skuIds':['sku-2']}).status_code == 409
        capture = client.get(f'/api/v1/candidates/{cid}/capture', headers=admin).json()
        assert [sku['skuId'] for sku in capture['product']['skus']] == ['sku-0','sku-2','sku-4']
        current = client.get(base+'/ai-draft', headers=admin).json()
        assert current['ready'] is True and current['captureVersion'] == version
        assert {sku['skuId']:sku['merchantCode'] for sku in current['skus']} == {k:codes[k] for k in ('sku-0','sku-2','sku-4')}
        assert client.get(base+'/skus/sku-0/pricing-plan', headers=admin).json()['listingPrice'] == '40.00'
        revised = {**body(), 'captureVersion':version, 'skus':[row for row in body()['skus'] if row['skuId'] not in req['skuIds']]}
        revised['skus'][0]['salePrice'] = '40.00'
        assert client.put(base+'/ai-draft', headers=admin, json=revised).status_code == 200
        transfer = client.post(base+'/transfer', headers=admin, json={})
        assert transfer.status_code == 200, transfer.text
        assert len(received[0]['edit']['specStructure']['skus']) == 3
        assert {row['merchantCode'] for row in received[0]['edit']['specStructure']['skus']} == {codes[k] for k in ('sku-0','sku-2','sku-4')}
        assert client.post(base+'/skus/delete', headers=admin, json={**req,'requestId':str(uuid4()),'captureVersion':version,'skuIds':['sku-0']}).status_code == 409
        with app.state.database.sessions() as session:
            assert session.get(CapturedProduct, cid).original_payload_sha256 == 'a'*64


def test_delete_all_skus_and_active_job_safety(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        cid, _ = candidate(client, admin, legacy=False)
        seed_capture(client, cid)
        base = f'/api/v1/candidates/{cid}/sourcing'
        with app.state.database.sessions.begin() as session:
            job = SourcingJob(id=str(uuid4()), candidate_id=cid, capture_sha256='a'*64,
                operation='search', state='queued', attempts=0, created_at=1, updated_at=1)
            session.add(job)
            job_id = job.id
        req = {'requestId':str(uuid4()), 'captureVersion':'a'*64, 'skuIds':[f'sku-{i}' for i in range(5)]}
        assert client.post(base+'/skus/delete', headers=admin, json=req).status_code == 409
        with app.state.database.sessions.begin() as session:
            session.get(SourcingJob, job_id).state = 'failed'
        assert client.post(base+'/skus/delete', headers=admin, json=req).json()['remainingSkuCount'] == 0
        assert client.get(base+'/product', headers=admin).json()['product']['skus'] == []
        assert client.post(base+'/transfer', headers=admin, json={}).status_code == 409


def test_nineteen_matched_and_three_deleted_transfer_nineteen(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    token = tmp_path/'pdc-write.token'
    token.write_text('synthetic-write-token',encoding='utf-8')
    token.chmod(0o600)
    received = []
    def pdc(request):
        if request.method == 'GET': return httpx.Response(200,json={'items':[]})
        import json
        received.append(json.loads(request.content))
        return httpx.Response(200,json={'productId':'manual:987654321'})
    app.state.product_library_transport = httpx.MockTransport(pdc)
    with TestClient(app) as client:
        app.state.settings = replace(app.state.settings, product_library_write_token_file=token)
        cid, _ = candidate(client, admin, legacy=False)
        seed_capture(client,cid)
        with app.state.database.sessions.begin() as session:
            capture = session.get(CapturedProduct,cid)
            data = dict(capture.payload)
            data['skus'] = [{'skuId':f'sku-{i}', 'stock':999, 'image':None,
                'specs':[{'name':'颜色','value':f'颜色{i}','image':None}]} for i in range(22)]
            capture.payload = data
        base = f'/api/v1/candidates/{cid}/sourcing'
        draft = {'captureVersion':'a'*64, 'offers':[{'platform':'pinduoduo',
            'url':'https://pdd.example.test/one'}], 'skus':[
            {'skuId':f'sku-{i}', 'status':'matched', 'salePrice':'20.00', 'candidates':[
                {'offerUrl':'https://pdd.example.test/one','supplierSkuId':f'supplier-{i}',
                 'supplierSpec':f'规格{i}', 'unitPrice':'10.00', 'selected':True}]}
            if i < 19 else {'skuId':f'sku-{i}', 'status':'not_found', 'reason':'没有货源'} for i in range(22)]}
        saved = client.put(base+'/ai-draft',headers=admin,json=draft)
        assert saved.status_code == 200 and saved.json()['ready'] is False
        request = {'requestId':str(uuid4()), 'captureVersion':'a'*64, 'skuIds':['sku-19','sku-20','sku-21']}
        deleted = client.post(base+'/skus/delete',headers=admin,json=request)
        assert deleted.status_code == 200 and deleted.json()['remainingSkuCount'] == 19
        assert client.get(base+'/ai-draft',headers=admin).json()['ready'] is True
        transferred = client.post(base+'/transfer',headers=admin,json={})
        assert transferred.status_code == 200, transferred.text
        assert len(received[0]['edit']['specStructure']['skus']) == 19
