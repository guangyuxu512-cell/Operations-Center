from dataclasses import replace
from decimal import Decimal
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.selection.models import CapturedProduct, NativeCollectionJob
from app.sourcing.models import ProductPricingPlan, SkuPricingPlan, SourceMatch, SourcingDraft, SourcingJob, SourcingTransfer
from test_sourcing import candidate, setup_app
from test_sourcing_pricing import prepared


def matched_draft():
    return {'captureVersion':'a' * 64, 'offerUrl':'https://detail.1688.com/offer/123456789.html', 'skus':[
        {'skuId':'white', 'status':'matched', 'supplierSkuId':'supplier-white', 'supplierSpec':'白色',
         'unitPrice':'10', 'shipping':'0'},
        {'skuId':'black', 'status':'matched', 'supplierSkuId':'supplier-black', 'supplierSpec':'黑色',
         'unitPrice':'12', 'shipping':'3'},
    ]}


def multiple_skus(client, admin):
    candidate_id, _, base, _ = prepared(client, admin)
    with client.app.state.database.sessions.begin() as session:
        capture = session.get(CapturedProduct, candidate_id)
        capture.payload = {**capture.payload, 'skus':[*capture.payload['skus'], {
            'skuId':'black', 'stock':999, 'image':None, 'specs':[{'name':'颜色','value':'黑色','image':None}]}]}
        detail = session.scalar(select(SourcingJob).where(SourcingJob.candidate_id == candidate_id))
        detail.result = {**detail.result, 'skus':[*detail.result['skus'],
            {'skuId':'supplier-black', 'spec':'黑色', 'unitPrice':'12.00', 'stock':10}]}
    response = client.put(base + '/ai-draft', headers=admin, json=matched_draft())
    assert response.status_code == 200, response.text
    return candidate_id, base, response.json()['skus']


def plan_body(version=0, discount='5', gifts=(10, 5, 3, 2, 0), *, with_prices=True):
    return {'captureVersion':'a' * 64, 'expectedVersion':version, 'discountZhe':discount,
            'stages':[{'id':f'phase-{index}', 'name':f'第 {index + 1} 阶段', 'gift':str(gift)}
                      for index, gift in enumerate(gifts)],
            'skuPrices':[{'skuId':'white', 'normalPrice':'20'}, {'skuId':'black', 'normalPrice':'24'}] if with_prices else []}


def candidate_phase(client, admin, candidate_id):
    page = client.get('/api/v1/candidates', headers=admin)
    assert page.status_code == 200, page.text
    return next(item for item in page.json()['items'] if item['candidateId'] == candidate_id)


def test_shared_stages_atomic_prices_and_transfer(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    token = tmp_path / 'write-token'
    token.write_text('synthetic-token', encoding='utf-8')
    token.chmod(0o600)
    submitted = []

    def library(request):
        if request.url.path.endswith('/sku-identities'):
            rows = submitted[0]['edit']['specStructure']['skus']
            return httpx.Response(200, json={'productId':'manual:987654321', 'version':'b' * 64,
                'skus':[{'skuId':str(i), 'merchantCode':row['merchantCode']} for i, row in enumerate(rows)]})
        if request.method == 'GET':
            return httpx.Response(200, json={'items':[]})
        import json
        submitted.append(json.loads(request.content))
        return httpx.Response(200, json={'productId':'manual:987654321'})

    app.state.product_library_transport = httpx.MockTransport(library)
    with TestClient(app) as client:
        app.state.settings = replace(app.state.settings, product_library_write_token_file=token)
        candidate_id, base, _ = multiple_skus(client, admin)
        pricing = base + '/pricing-plan'
        assert candidate_phase(client, admin, candidate_id)['processingStatus'] == 'waiting_sourcing'
        assert client.get(pricing, headers=admin).json()['discountZhe'] is None
        response = client.put(pricing, headers=admin, json=plan_body())
        assert response.status_code == 200, response.text
        plan = response.json()
        assert plan['version'] == 1
        assert len(plan['stages']) == 5
        assert [(row['normalPrice'], row['listingPrice']) for row in plan['skus']] == [('20.00','40.00'), ('24.00','48.00')]
        white = client.get(base+'/skus/white/pricing-plan', headers=admin).json()
        black = client.get(base+'/skus/black/pricing-plan', headers=admin).json()
        assert white['discountZhe'] == black['discountZhe'] == '5.00'
        assert [item['id'] for item in white['stages']] == [item['id'] for item in black['stages']]
        assert white['stages'][0]['grossProfit'] == '-0.80'
        assert black['stages'][0]['grossProfit'] == '-2.12'
        assert candidate_phase(client, admin, candidate_id)['processingStatus'] == 'ready_to_transfer'

        rejected = client.put(pricing, headers=admin, json=plan_body(1, '6', (21,)))
        assert rejected.status_code == 422
        assert client.get(pricing, headers=admin).json() == plan
        assert client.put(pricing, headers=admin, json=plan_body()).status_code == 409
        legacy = {'captureVersion':'a' * 64, 'expectedVersion':1, 'normalPrice':'24', 'discountZhe':'6', 'stages':[]}
        assert client.put(base+'/skus/black/pricing-plan', headers=admin, json=legacy).status_code == 409

        rematch = client.put(base + '/ai-draft', headers=admin, json=matched_draft())
        assert rematch.status_code == 200, rematch.text
        assert [row['salePrice'] for row in rematch.json()['skus']] == ['40.00','48.00']
        assert client.post(base+'/transfer', headers=admin, json={}).status_code == 200
        assert candidate_phase(client, admin, candidate_id)['processingStatus'] == 'transferred'
        assert sorted(row['price'] for row in submitted[0]['edit']['specStructure']['skus']) == ['40.00','48.00']

        assert client.put(pricing, headers=admin, json=plan_body(1, '6')).status_code == 409
        response = client.put(pricing, headers=admin, json=plan_body(1, '6', (5, 0), with_prices=False))
        assert response.status_code == 200, response.text
        adjusted = response.json()
        assert [(row['normalPrice'], row['listingPrice']) for row in adjusted['skus']] == [('24.00','40.00'), ('28.80','48.00')]
        code = adjusted['skus'][0]['merchantCode']
        url = f'/api/v1/sourcing/products/manual:987654321/skus/{code}/pricing'
        lookup = client.get(url, headers=admin).json()
        assert lookup['discountZhe'] == '6.00' and lookup['stages'][0]['buyerPrice'] == '19.00'
        assert lookup['listingPrice'] == '40.00' and len(submitted) == 1


def test_gifts_are_whole_yuan_on_both_write_paths(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        _, _, base, _ = prepared(client, admin)
        product, sku = base + '/pricing-plan', base + '/skus/white/pricing-plan'
        body = plan_body(gifts=(0,), with_prices=False)
        del body['skuPrices']
        for invalid in ('4.19', 5.75, '0.001', -1, True):
            body['stages'][0]['gift'] = invalid
            assert client.put(product, headers=admin, json=body).status_code == 422
            assert client.put(sku, headers=admin, json={**body, 'normalPrice':'15.06'}).status_code == 422
        assert client.get(product, headers=admin).json()['version'] == 0
        body['stages'][0]['gift'] = 6
        body['discountZhe'] = '5.25'
        saved = client.put(sku, headers=admin, json={**body, 'normalPrice':'15.06'})
        assert saved.status_code == 200
        assert saved.json()['stages'][0]['buyerPrice'] == '9.06'
        assert saved.json()['discountZhe'] == '5.25'


def test_fix_legacy_gifts_after_transfer_with_unchanged_sku_prices(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        candidate_id, base, _ = multiple_skus(client, admin)
        url = base + '/pricing-plan'
        body = plan_body(gifts=(6, 4, 2))
        body['skuPrices'][0]['normalPrice'] = '15.06'
        assert client.put(url, headers=admin, json=body).status_code == 200
        with app.state.database.sessions.begin() as session:
            session.get(ProductPricingPlan, candidate_id).stages = plan_body(gifts=('5.75', '4.19', '2.00'))['stages']
            session.add(SourcingTransfer(candidate_id=candidate_id, capture_sha256='a'*64,
                draft_sha256='b'*64, updated_at=1))
            draft = session.get(SourcingDraft, candidate_id).payload
        body['expectedVersion'] = 1
        assert client.put(url, headers=admin, json=body).status_code == 409
        with app.state.database.sessions.begin() as session:
            session.get(SourcingTransfer, candidate_id).product_id = 'manual:12345678'

        old = client.get(url, headers=admin).json()
        assert [s['gift'] for s in old['stages']] == ['5.75', '4.19', '2.00']
        assert client.put(url, headers=admin, json={**body, 'stages':old['stages']}).status_code == 422
        for change in ({'skuPrices':[{'skuId':'black', 'normalPrice':'24.01'}]},
                       {'discountZhe':'6'}, {'captureVersion':'c'*64}, {'expectedVersion':0}):
            assert client.put(url, headers=admin, json={**body, **change}).status_code == 409
        assert client.put(url, headers=admin, json={**body, 'stages':[{'name':'阶段', 'gift':16}]}).status_code == 422
        assert client.get(url, headers=admin).json() == old

        saved = client.put(url, headers=admin, json=body)
        assert saved.status_code == 200, saved.text
        result = client.get(url, headers=admin).json()
        assert result == saved.json() and result['version'] == 2
        assert result['skus'] == old['skus']
        assert [s['gift'] for s in result['stages']] == ['6.00', '4.00', '2.00']
        assert client.put(url, headers=admin, json=body).status_code == 409
        for sku, price in [('white', '9.06'), ('black', '18.00')]:
            row = client.get(base + f'/skus/{sku}/pricing-plan', headers=admin).json()
            assert row['stages'][0]['buyerPrice'] == price
        with app.state.database.sessions() as session:
            assert session.get(SourcingDraft, candidate_id).payload == draft
            transfer = session.get(SourcingTransfer, candidate_id)
            assert (transfer.product_id, transfer.draft_sha256, transfer.updated_at) == ('manual:12345678', 'b'*64, 1)


def test_product_pricing_exposes_goods_cost_without_treating_unknown_shipping_as_free(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        candidate_id, base, _ = multiple_skus(client, admin)
        pricing = base + '/pricing-plan'
        assert client.put(pricing, headers=admin, json=plan_body()).status_code == 200
        with app.state.database.sessions.begin() as session:
            rows = {row.sku_id:row for row in session.scalars(select(SourceMatch).where(
                SourceMatch.candidate_id == candidate_id, SourceMatch.selected.is_(True)))}
            rows['white'].quantity, rows['white'].shipping = 2, None
            rows['black'].shipping = Decimal('0')

        skus = {row['skuId']:row for row in client.get(pricing, headers=admin).json()['skus']}
        assert (skus['white']['supplierGoodsCost'], skus['white']['supplierCost']) == ('20.00', None)
        assert (skus['black']['supplierGoodsCost'], skus['black']['supplierCost']) == ('12.00', '12.00')
        white = client.get(base+'/skus/white/pricing-plan', headers=admin).json()
        assert white['supplierCost'] is None and white['stages'][0]['grossProfit'] is None

        with app.state.database.sessions.begin() as session:
            white = session.scalar(select(SourceMatch).where(SourceMatch.candidate_id == candidate_id,
                SourceMatch.sku_id == 'white', SourceMatch.selected.is_(True)))
            white.unit_price = None
        white = next(row for row in client.get(pricing, headers=admin).json()['skus'] if row['skuId'] == 'white')
        assert white['supplierGoodsCost'] is None and white['supplierCost'] is None

        with app.state.database.sessions.begin() as session:
            white = session.scalar(select(SourceMatch).where(SourceMatch.candidate_id == candidate_id,
                SourceMatch.sku_id == 'white', SourceMatch.selected.is_(True)))
            white.unit_price = Decimal('10')
            draft = session.get(SourcingDraft, candidate_id)
            original_payload = draft.payload
            draft.payload = {**original_payload, 'skus':[row for row in original_payload['skus'] if row['skuId'] != 'white']}
        white = next(row for row in client.get(pricing, headers=admin).json()['skus'] if row['skuId'] == 'white')
        assert not white['matched'] and white['supplierGoodsCost'] is None

        with app.state.database.sessions.begin() as session:
            session.get(SourcingDraft, candidate_id).payload = original_payload
            white = session.scalar(select(SourceMatch).where(SourceMatch.candidate_id == candidate_id,
                SourceMatch.sku_id == 'white', SourceMatch.selected.is_(True)))
            white.ai_info = {**white.ai_info, 'captureVersion':'b' * 64}
        white = next(row for row in client.get(pricing, headers=admin).json()['skus'] if row['skuId'] == 'white')
        assert white['supplierGoodsCost'] is None and white['supplierCost'] is None


def test_legacy_conflict_requires_explicit_product_plan(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        candidate_id, base, skus = multiple_skus(client, admin)
        with app.state.database.sessions.begin() as session:
            for sku, discount, gift in zip(skus, ('5','6'), ('10','5')):
                session.add(SkuPricingPlan(candidate_id=candidate_id, sku_id=sku['skuId'],
                    merchant_code=sku['merchantCode'], capture_sha256='a' * 64, normal_price=Decimal('20'),
                    listing_price=Decimal('40'), discount_zhe=Decimal(discount),
                    stages=[{'id':sku['skuId'], 'name':'起步期', 'gift':gift}], version=1, updated_at=1))
        assert client.get(base+'/pricing-plan', headers=admin).json()['status'] == 'needs_review'
        assert client.get(base+'/skus/white/pricing-plan', headers=admin).json()['stages'] == []
        with app.state.database.sessions.begin() as session:
            assert session.get(ProductPricingPlan, candidate_id) is None
            black = session.get(SkuPricingPlan, (candidate_id, 'black'))
            black.discount_zhe = Decimal('5')
            black.stages = [{'id':'black-id', 'name':'起步期', 'gift':'10.00'}]
        legacy = client.get(base+'/pricing-plan', headers=admin).json()
        assert legacy['status'] == 'legacy' and legacy['discountZhe'] == '5.00'
        assert client.put(base+'/pricing-plan', headers=admin, json=plan_body()).status_code == 200
        assert client.get(base+'/skus/black/pricing-plan', headers=admin).json()['promotionStatus'] == 'configured'


def test_candidate_collection_stage_and_error(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        candidate_id, _ = candidate(client, admin, legacy=False)
        assert candidate_phase(client, admin, candidate_id)['processingStatus'] == 'waiting_collection'
        with app.state.database.sessions.begin() as session:
            job_id = str(uuid4())
            session.add(NativeCollectionJob(id=job_id, candidate_id=candidate_id, task_id=uuid4().hex,
                state='queued', item_status='queued', created_at=1, updated_at=1))
        assert candidate_phase(client, admin, candidate_id)['processingStatus'] == 'collection_queued'
        with app.state.database.sessions.begin() as session:
            job = session.get(NativeCollectionJob, job_id)
            job.state, job.item_status = 'running', 'collecting'
        assert candidate_phase(client, admin, candidate_id)['processingStatus'] == 'collecting'
        with app.state.database.sessions.begin() as session:
            job = session.get(NativeCollectionJob, job_id)
            job.state, job.item_status, job.error_code = 'completed', 'failed', 'COLLECTION_FAILED'
        row = candidate_phase(client, admin, candidate_id)
        assert row['processingStatus'] == 'collection_failed'
        assert row['processingErrorCode'] == 'COLLECTION_FAILED'
        assert 'attempts' not in row
