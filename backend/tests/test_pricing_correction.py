from copy import deepcopy
from decimal import Decimal
import os
import subprocess
import sys
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.security.scoped_tokens import MASTER
from app.selection.service import SelectionService
from app.sourcing.ai_draft import read as read_draft
from app.sourcing.models import ProductPricingPlan, SkuPricingPlan, SourceMatch, SourcingDraft, SourcingTransfer
from app.sourcing.transfer import _digest
from test_sourcing import setup_app
from test_sourcing_pricing import prepared


def transferred(client, admin):
    candidate, _group, base, code = prepared(client, admin)
    with client.app.state.database.sessions.begin() as session:
        match = session.scalar(select(SourceMatch).where(SourceMatch.candidate_id == candidate, SourceMatch.selected.is_(True)))
        match.unit_price, match.shipping = Decimal('11.50'), None
    plan = {'captureVersion':'a'*64, 'expectedVersion':0, 'discountZhe':'5',
        'stages':[{'id':'s1', 'name':'第一阶段', 'gift':'6'}, {'id':'s2', 'name':'第二阶段', 'gift':'4'},
                  {'id':'s3', 'name':'第三阶段', 'gift':'2'}],
        'skuPrices':[{'skuId':'white', 'normalPrice':'21.64'}]}
    assert client.put(base+'/pricing-plan', headers=admin, json=plan).status_code == 200
    with client.app.state.database.sessions.begin() as session:
        view = read_draft(SelectionService(session), MASTER, candidate)
        digest = _digest({key:value for key,value in view.items() if key not in ('updatedAt','stale')})
        session.add(SourcingTransfer(candidate_id=candidate, capture_sha256='a'*64, draft_sha256=digest,
            product_id='manual:12345678', updated_at=1))
    body = {'captureVersion':'a'*64, 'expectedVersion':1, 'requestId':str(uuid4()), 'skus':[
        {'skuId':'white', 'normalPrice':'23.64', 'shipping':'3.00', 'expectedGoodsCost':'11.50'}]}
    return candidate, base, code, body


def library(code, *, price='48.28', versions=('c'*64, 'c'*64), duplicate=False, unavailable=False):
    calls = []
    def handle(request):
        calls.append((request.method, request.url.path))
        assert request.method == 'GET'
        if unavailable:
            return httpx.Response(503)
        if request.url.path.endswith('/sku-identities'):
            n = sum(path.endswith('/sku-identities') for _method, path in calls) - 1
            skus = [{'skuId':'pdc-white', 'merchantCode':code}]
            if duplicate:
                skus.append({'skuId':'other', 'merchantCode':code})
            return httpx.Response(200, json={'productId':'manual:12345678', 'version':versions[min(n, 1)], 'skus':skus})
        return httpx.Response(200, json={'product':{'product_id':'manual:12345678'},
                                        'skus':[{'sku_id':'pdc-white', 'current_price':price}]})
    return httpx.MockTransport(handle), calls


def test_gift_edit_checks_echoed_price_against_the_verified_correction(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        _, base, code, correction = transferred(client, admin)
        app.state.product_library_transport, calls = library(code)
        assert client.post(base+'/pricing-correction', headers=admin, json=correction).status_code == 200
        calls.clear()
        url = base+'/pricing-plan'
        current = client.get(url, headers=admin).json()
        update = {'expectedVersion':current['version'], 'captureVersion':current['captureVersion'],
                  'discountZhe':current['discountZhe'], 'stages':current['stages'],
                  'skuPrices':[{'skuId':'white', 'normalPrice':'21.64'}]}
        update['stages'][0]['gift'] = 7
        assert client.put(url, headers=admin, json=update).status_code == 409
        update['skuPrices'][0]['normalPrice'] = '23.64'
        result = client.put(url, headers=admin, json=update)
        assert result.status_code == 200
        assert result.json()['skus'] == current['skus']
        assert result.json()['stages'][0]['gift'] == '7.00'
        detail = client.get(base+'/skus/white/pricing-plan', headers=admin).json()
        assert detail['stages'][0]['buyerPrice'] == '16.64'
        assert detail['shipping'] == '3.00' and detail['shippingEstimated']
        assert not calls


def test_correction_keeps_transfer_receipt_and_checks_real_price(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        candidate, base, code, body = transferred(client, admin)
        app.state.product_library_transport, calls = library(code)
        with app.state.database.sessions() as session:
            match = session.scalar(select(SourceMatch).where(SourceMatch.candidate_id == candidate, SourceMatch.selected.is_(True)))
            original_info = deepcopy(match.ai_info)
            sku_plan = session.get(SkuPricingPlan, (candidate, 'white'))
            original = (match.offer_id, match.source_spec, match.unit_price, match.quantity, match.shipping, match.selected,
                        match.merchant_code, match.updated_at, match.price_recorded_at,
                        deepcopy(session.get(SourcingDraft, candidate).payload), session.get(SourcingTransfer, candidate).draft_sha256,
                        session.get(ProductPricingPlan, candidate).discount_zhe, deepcopy(session.get(ProductPricingPlan, candidate).stages),
                        sku_plan.normal_price, sku_plan.listing_price, sku_plan.discount_zhe)
        response = client.post(base+'/pricing-correction', headers=admin, json=body)
        assert response.status_code == 200, response.text
        plan = response.json()
        assert plan['version'] == 2 and not plan['replayed']
        sku = plan['skus'][0]
        assert (sku['normalPrice'], sku['listingPrice'], sku['shipping'], sku['shippingEstimated'], sku['supplierCost']) == (
            '23.64', '47.28', '3.00', True, '14.50')
        detail = client.get(base+'/skus/white/pricing-plan', headers=admin).json()
        assert [(stage['buyerPrice'], stage['grossProfit'], stage['grossMarginPercent']) for stage in detail['stages']] == [
            ('17.64','1.73','9.81'), ('19.64','3.57','18.18'), ('21.64','5.41','25.00')]
        assert detail['shipping'] == '3.00' and detail['shippingEstimated']
        with app.state.database.sessions() as session:
            match = session.scalar(select(SourceMatch).where(SourceMatch.candidate_id == candidate, SourceMatch.selected.is_(True)))
            sku_plan = session.get(SkuPricingPlan, (candidate, 'white'))
            assert {key:value for key,value in match.ai_info.items() if key != 'pricingCorrection'} == original_info
            assert (match.offer_id, match.source_spec, match.unit_price, match.quantity, match.shipping, match.selected,
                    match.merchant_code, match.updated_at, match.price_recorded_at,
                    session.get(SourcingDraft, candidate).payload, session.get(SourcingTransfer, candidate).draft_sha256,
                    session.get(ProductPricingPlan, candidate).discount_zhe, session.get(ProductPricingPlan, candidate).stages,
                    sku_plan.normal_price, sku_plan.listing_price, sku_plan.discount_zhe) == original
        replay = client.post(base+'/pricing-correction', headers=admin, json=body)
        assert replay.status_code == 200 and replay.json()['replayed'] and replay.json()['version'] == 2
        assert client.post(base+'/transfer', headers=admin, json={}).json() == {
            'status':'completed', 'productId':'manual:12345678'}
        assert all(method == 'GET' for method, _path in calls)

        legacy = {'captureVersion':'a'*64, 'expectedVersion':2, 'normalPrice':'21.64',
                  'discountZhe':'5.00', 'stages':plan['stages']}
        assert client.put(base+'/skus/white/pricing-plan', headers=admin, json=legacy).status_code == 409
        legacy['normalPrice'] = '23.64'
        assert client.put(base+'/skus/white/pricing-plan', headers=admin, json=legacy).status_code == 200

        promo = client.get(base+'/pricing-plan', headers=admin).json()
        update = {'captureVersion':promo['captureVersion'], 'expectedVersion':promo['version'],
                  'discountZhe':'6.00', 'stages':promo['stages'], 'skuPrices':[]}
        saved = client.put(base+'/pricing-plan', headers=admin, json=update)
        assert saved.status_code == 200, saved.text
        assert (saved.json()['skus'][0]['normalPrice'], saved.json()['skus'][0]['listingPrice'],
                saved.json()['skus'][0]['shipping']) == ('28.37', '47.28', '3.00')
        update['expectedVersion'], update['discountZhe'] = saved.json()['version'], '5.00'
        restored = client.put(base+'/pricing-plan', headers=admin, json=update)
        assert restored.status_code == 200 and restored.json()['skus'][0]['normalPrice'] == '23.64'
        with app.state.database.sessions() as session:
            row = session.get(SkuPricingPlan, (candidate, 'white'))
            assert (row.normal_price, row.listing_price, row.discount_zhe) == (Decimal('21.64'), Decimal('43.28'), Decimal('5'))
        assert client.post(base+'/transfer', headers=admin, json={}).status_code == 200


@pytest.mark.parametrize(('case','status'), [
    ('wrong_price',409), ('duplicate_code',409), ('version_changed',409), ('unavailable',503),
    ('wrong_cost',409), ('wrong_capture',409), ('stale_plan',409), ('pending_transfer',409),
    ('extra_match_field',422), ('missing_auth',401),
])
def test_correction_rejects_unverified_or_unrelated_changes(tmp_path, case, status):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        candidate, base, code, body = transferred(client, admin)
        options = {}
        if case == 'wrong_price': options['price'] = '48.29'
        if case == 'duplicate_code': options['duplicate'] = True
        if case == 'version_changed': options['versions'] = ('c'*64, 'd'*64)
        if case == 'unavailable': options['unavailable'] = True
        app.state.product_library_transport, calls = library(code, **options)
        if case == 'wrong_cost': body['skus'][0]['expectedGoodsCost'] = '23.00'
        if case == 'wrong_capture': body['captureVersion'] = 'b'*64
        if case == 'stale_plan': body['expectedVersion'] = 0
        if case == 'extra_match_field': body['skus'][0]['supplierSkuId'] = 'different-supplier'
        if case == 'pending_transfer':
            with app.state.database.sessions.begin() as session:
                session.get(SourcingTransfer, candidate).product_id = None
        before = client.get(base+'/pricing-plan', headers=admin).json()
        response = client.post(base+'/pricing-correction', headers={} if case == 'missing_auth' else admin, json=body)
        assert response.status_code == status, response.text
        assert client.get(base+'/pricing-plan', headers=admin).json() == before
        with app.state.database.sessions() as session:
            selected = session.scalar(select(SourceMatch).where(SourceMatch.candidate_id == candidate, SourceMatch.selected.is_(True)))
            assert selected.shipping is None and 'pricingCorrection' not in selected.ai_info
            assert session.get(SkuPricingPlan, (candidate,'white')).listing_price == Decimal('43.28')
        assert all(method == 'GET' for method, _path in calls)


def test_request_id_cannot_be_reused_for_other_values(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        _candidate, base, code, body = transferred(client, admin)
        app.state.product_library_transport, _calls = library(code)
        assert client.post(base+'/pricing-correction', headers=admin, json=body).status_code == 200
        changed = deepcopy(body)
        changed['expectedVersion'] = 2
        changed['skus'][0]['shipping'] = '4.00'
        assert client.post(base+'/pricing-correction', headers=admin, json=changed).status_code == 409


def test_old_version_edit_marks_correction_stale_until_reverified(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        candidate, base, code, body = transferred(client, admin)
        app.state.product_library_transport, _calls = library(code)
        assert client.post(base+'/pricing-correction', headers=admin, json=body).status_code == 200
        with app.state.database.sessions.begin() as session:
            # Model a rollback to the old version and a subsequent legacy edit.
            session.get(SkuPricingPlan, (candidate, 'white')).version += 1
            session.get(ProductPricingPlan, candidate).version += 1
        stale = client.get(base+'/pricing-plan', headers=admin).json()
        assert stale['skus'][0]['pricingCorrectionStale']
        assert stale['skus'][0]['normalPrice'] is None and stale['skus'][0]['listingPrice'] is None
        assert client.get(base+'/skus/white/pricing-plan', headers=admin).json()['status'] == 'stale'
        corrected = deepcopy(body)
        corrected['expectedVersion'], corrected['requestId'] = stale['version'], str(uuid4())
        response = client.post(base+'/pricing-correction', headers=admin, json=corrected)
        assert response.status_code == 200 and response.json()['skus'][0]['listingPrice'] == '47.28'
        assert not response.json()['skus'][0]['pricingCorrectionStale']


@pytest.mark.skipif(not os.environ.get('OPS_OLD_BACKEND_PATH'), reason='需要显式指定隔离的旧版源码')
def test_actual_old_reader_and_old_edit_keep_receipt_safe(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        candidate, base, code, body = transferred(client, admin)
        app.state.product_library_transport, _calls = library(code)
        assert client.post(base+'/pricing-correction', headers=admin, json=body).status_code == 200
        old_script = r'''
import os
from app.config import Settings
from app.database import Database
from app.security.scoped_tokens import MASTER
from app.selection.service import SelectionService
from app.sourcing.ai_draft import read as read_draft
from app.sourcing.models import SourcingTransfer
from app.sourcing.product_pricing import ProductPricingInput, read, save
from app.sourcing.transfer import _digest
settings=Settings(database_url='sqlite+pysqlite:///'+os.environ['OPS_ROLLBACK_DB_PATH'], state_dir=None,
                  admin_token=None, recovery_key=None)
db=Database(settings); candidate=os.environ['OPS_ROLLBACK_CANDIDATE']
with db.sessions() as session:
 svc=SelectionService(session); value=read(svc,MASTER,candidate)
 assert (value['skus'][0]['normalPrice'],value['skus'][0]['listingPrice'],value['skus'][0]['supplierCost']) == ('21.64','43.28',None)
 view=read_draft(svc,MASTER,candidate)
 assert _digest({k:v for k,v in view.items() if k not in ('updatedAt','stale')}) == session.get(SourcingTransfer,candidate).draft_sha256
 payload={'captureVersion':value['captureVersion'],'expectedVersion':value['version'],'discountZhe':value['discountZhe'],'stages':value['stages'],'skuPrices':[]}
 save(svc,MASTER,candidate,ProductPricingInput.model_validate(payload))
print('old_reader_and_transfer_receipt_ok')
'''
        env = os.environ.copy()
        env['PYTHONPATH'] = os.environ['OPS_OLD_BACKEND_PATH'] + os.pathsep + env.get('PYTHONPATH', '')
        env['OPS_ROLLBACK_DB_PATH'] = (tmp_path/'ops.db').as_posix()
        env['OPS_ROLLBACK_CANDIDATE'] = candidate
        result = subprocess.run([sys.executable, '-c', old_script], env=env, cwd=tmp_path,
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == 'old_reader_and_transfer_receipt_ok'
        stale = client.get(base+'/pricing-plan', headers=admin).json()
        assert stale['skus'][0]['pricingCorrectionStale'] and stale['skus'][0]['normalPrice'] is None
        body.update(expectedVersion=stale['version'], requestId=str(uuid4()))
        assert client.post(base+'/pricing-correction', headers=admin, json=body).json()['skus'][0]['listingPrice'] == '47.28'


def test_floor_price_example_keeps_library_price_and_original_receipt(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        candidate, base, code, body = transferred(client, admin)
        with app.state.database.sessions.begin() as session:
            match = session.scalar(select(SourceMatch).where(SourceMatch.candidate_id == candidate, SourceMatch.selected.is_(True)))
            match.unit_price = Decimal('6.99')
            plan = session.get(SkuPricingPlan, (candidate, 'white'))
            plan.normal_price, plan.listing_price = Decimal('20.00'), Decimal('40.00')
            draft = session.get(SourcingDraft, candidate)
            draft.payload = {**draft.payload, 'skus':[{**row, 'salePrice':'40.00'} for row in draft.payload['skus']]}
            session.flush()
            view = read_draft(SelectionService(session), MASTER, candidate)
            session.get(SourcingTransfer, candidate).draft_sha256 = _digest(
                {key:value for key,value in view.items() if key not in ('updatedAt','stale')})
        body['skus'][0].update(normalPrice='22.00', expectedGoodsCost='6.99')
        app.state.product_library_transport, calls = library(code, price='45.00')
        response = client.post(base+'/pricing-correction', headers=admin, json=body)
        assert response.status_code == 200, response.text
        sku = response.json()['skus'][0]
        assert (sku['normalPrice'], sku['listingPrice'], sku['shipping']) == ('22.00','44.00','3.00')
        assert client.post(base+'/transfer', headers=admin, json={}).status_code == 200
        assert all(method == 'GET' for method, _path in calls)


def test_audited_multi_pack_cost_uses_existing_quantity_without_rewriting_it(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        candidate, base, code, body = transferred(client, admin)
        with app.state.database.sessions.begin() as session:
            match = session.scalar(select(SourceMatch).where(SourceMatch.candidate_id == candidate, SourceMatch.selected.is_(True)))
            match.unit_price, match.quantity = Decimal('5.75'), 2
            session.flush()
            view = read_draft(SelectionService(session), MASTER, candidate)
            session.get(SourcingTransfer, candidate).draft_sha256 = _digest(
                {key:value for key,value in view.items() if key not in ('updatedAt','stale')})
        app.state.product_library_transport, _calls = library(code)
        response = client.post(base+'/pricing-correction', headers=admin, json=body)
        assert response.status_code == 200, response.text
        assert response.json()['skus'][0]['supplierCost'] == '14.50'
        with app.state.database.sessions() as session:
            match = session.scalar(select(SourceMatch).where(SourceMatch.candidate_id == candidate, SourceMatch.selected.is_(True)))
            assert (match.unit_price, match.quantity) == (Decimal('5.75'), 2)
        assert client.post(base+'/transfer', headers=admin, json={}).status_code == 200


def test_multiple_skus_are_atomic_if_one_library_price_is_wrong(tmp_path):
    from test_product_pricing import multiple_skus, plan_body
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        candidate, base, rows = multiple_skus(client, admin)
        assert client.put(base+'/pricing-plan', headers=admin, json=plan_body()).status_code == 200
        with app.state.database.sessions.begin() as session:
            view = read_draft(SelectionService(session), MASTER, candidate)
            digest = _digest({key:value for key,value in view.items() if key not in ('updatedAt','stale')})
            session.add(SourcingTransfer(candidate_id=candidate, capture_sha256='a'*64, draft_sha256=digest,
                product_id='manual:12345678', updated_at=1))
        codes = {row['skuId']:row['merchantCode'] for row in rows}
        def pdc(request):
            assert request.method == 'GET'
            if request.url.path.endswith('/sku-identities'):
                return httpx.Response(200, json={'productId':'manual:12345678','version':'c'*64,
                    'skus':[{'skuId':sku_id, 'merchantCode':code} for sku_id,code in codes.items()]})
            return httpx.Response(200, json={'product':{'product_id':'manual:12345678'}, 'skus':[
                {'sku_id':'white','current_price':'47.00'}, {'sku_id':'black','current_price':'52.00'}]})
        app.state.product_library_transport = httpx.MockTransport(pdc)
        body = {'captureVersion':'a'*64,'expectedVersion':1,'requestId':str(uuid4()),'skus':[
            {'skuId':'white','normalPrice':'23.00','shipping':'3.00','expectedGoodsCost':'10.00'},
            {'skuId':'black','normalPrice':'25.00','shipping':'3.00','expectedGoodsCost':'12.00'}]}
        before = client.get(base+'/pricing-plan', headers=admin).json()
        assert client.post(base+'/pricing-correction', headers=admin, json=body).status_code == 409
        assert client.get(base+'/pricing-plan', headers=admin).json() == before
        with app.state.database.sessions() as session:
            for match in session.scalars(select(SourceMatch).where(SourceMatch.candidate_id == candidate, SourceMatch.selected.is_(True))):
                assert 'pricingCorrection' not in match.ai_info


def test_correction_requires_source_permission_and_candidate_group(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        candidate, base, code, body = transferred(client, admin)
        app.state.product_library_transport, calls = library(code)
        groups = client.get('/api/v1/groups', headers=admin).json()['groups']
        current_group = client.get('/api/v1/candidates', headers=admin).json()['items'][0]['groupId']
        other_group = next(group['groupId'] for group in groups if group['groupId'] != current_group)
        def token(permissions, group):
            response = client.post('/api/v1/tokens', headers=admin,
                json={'name':str(uuid4()),'permissions':permissions,'groupIds':[group]})
            assert response.status_code == 201
            return {'Authorization':'Bearer '+response.json()['token']}
        read_only = token(['candidate.read','collection.read'], current_group)
        wrong_group = token(['candidate.read','candidate.source','collection.read'], other_group)
        assert client.post(base+'/pricing-correction', headers=read_only, json=body).status_code == 403
        assert client.post(base+'/pricing-correction', headers=wrong_group, json=body).status_code == 404
        assert calls == []
        with app.state.database.sessions() as session:
            assert session.get(ProductPricingPlan, candidate).version == 1
