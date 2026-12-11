from dataclasses import replace
import secrets
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from app.marketing.models import MarketingRun
from app.rpa_queue.models import RpaTask
from app.selection.center_client import CenterClient, MappedShop
from test_foundation import context


def prepared(context, monkeypatch, *, skill='3.0.0', version='0.6.0-dev.113'):
    client, app, admin, settings = context
    device = str(uuid4())
    app.state.settings = replace(settings, direct_rpa_enabled=True, native_workstation_operations_enabled=True,
        center_origin='https://center.test', center_token='<redacted>', public_origin='https://ops.test')
    async def mapped(_self, **_options):
        return [MappedShop(device, 'local-a', '123', '测试店', True, None, skill_version=skill,
                           executor_kind='workstation', workstation_version=version)]
    monkeypatch.setattr(CenterClient, 'mapped_shops', mapped)
    app.state.center_transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={'Cache-Control': 'no-store'}, json={'device_id': device, 'device_enabled': True}))
    body = {'requestKey': str(uuid4()), 'deviceId': device, 'localShopId': 'local-a',
            'platformShopId': '123', 'operation': 'add', 'promotionType': 'single_discount',
            'activityId': '456',
            'discountProducts': [
                {'productId': '1001', 'skus': [{'skuId': '2001', 'listingPriceFen': 4694,
                                                'activityPriceFen': 4594}]},
                {'productId': '1002', 'skus': [{'skuId': '2002', 'listingPriceFen': 1080,
                                                'activityPriceFen': 980}]}]}
    return client, app, admin, device, body


def auth(device, version='3'):
    headers = {'Authorization': 'Bearer ' + secrets.token_urlsafe(40), 'X-Device-ID': device,
            'X-Executor-Kind': 'workstation', 'X-Workstation-Instance': str(uuid4()),
            'X-Workstation-Generation': '1', 'X-Operations-Capability': 'douyin.marketing'}
    if version is not None:
        headers['X-Operations-Capability-Version'] = version
    return headers


def claim_and_deliver(client, device, receipt, *, version='3'):
    headers = auth(device, version)
    claimed = client.post('/internal/worker/v1/direct/claim', headers=headers)
    assert claimed.status_code == 200
    delivery = {'Authorization': headers['Authorization'], 'X-Device-ID': device,
                'X-Operations-Attempt': '1'}
    url = f"/internal/worker/v1/direct/{claimed.json()['task_id']}/result"
    return claimed, client.post(url, headers=delivery, json=receipt)


@pytest.mark.parametrize('listing,activity', [(4694, 4694), (4694, 4650), (20000, 19950), (4694, 0),
                                              (4694, 4594.0), ('4694', 4594), (4694, True)])
def test_sku_price_guardrail(context, monkeypatch, listing, activity):
    client, _app, admin, _device, body = prepared(context, monkeypatch)
    body['discountProducts'][0]['skus'][0].update(listingPriceFen=listing, activityPriceFen=activity)
    assert client.post('/api/v1/marketing/runs', headers=admin, json=body).status_code == 422


def test_sku_price_at_one_percent_boundary_is_accepted(context, monkeypatch):
    client, _app, admin, _device, body = prepared(context, monkeypatch)
    body['discountProducts'][0]['skus'][0].update(listingPriceFen=20000, activityPriceFen=19800)
    assert client.post('/api/v1/marketing/runs', headers=admin, json=body).status_code == 202


@pytest.mark.parametrize('patch', [
    {'operation': 'create'},
    {'operation': 'create', 'activityId': None, 'title': None},
    {'operation': 'create', 'activityId': None, 'title': '常驻活动', 'durationDays': 366},
    {'operation': 'remove', 'discountProducts': []},
    {'operation': 'list', 'discountProducts': [{'productId': '1001', 'skus': [
        {'skuId': '2001', 'listingPriceFen': 4694, 'activityPriceFen': 4594}]}]},
    {'discount': '4.5'},
    {'productIds': ['1001']},
    {'page': 2},
])
def test_single_discount_operation_fields(context, monkeypatch, patch):
    client, _app, admin, _device, body = prepared(context, monkeypatch)
    body.update(patch)
    if patch.get('operation') == 'remove':
        body['productIds'] = []
    assert client.post('/api/v1/marketing/runs', headers=admin, json=body).status_code == 422


def test_create_requires_single_discount_and_vice_versa(context, monkeypatch):
    client, _app, admin, _device, body = prepared(context, monkeypatch)
    for promotion in ('full_discount', 'newcomer_gift'):
        assert client.post('/api/v1/marketing/runs', headers=admin,
                           json={**body, 'promotionType': promotion, 'operation': 'create'}).status_code == 422


def test_add_is_device_bound_idempotent_and_v2_cannot_claim(context, monkeypatch):
    client, app, admin, device, body = prepared(context, monkeypatch)
    assert client.get('/api/v1/marketing/shops', headers=admin).json()['shops'][0]['singleDiscountAvailable'] is True
    first = client.post('/api/v1/marketing/runs', headers=admin, json=body)
    assert first.status_code == 202
    assert client.post('/api/v1/marketing/runs', headers=admin, json=body).json() == first.json()
    assert client.post('/api/v1/marketing/runs', headers=admin,
                       json={**body, 'requestKey': str(uuid4())}).status_code == 409
    with app.state.database.sessions() as session:
        row = session.scalar(select(RpaTask))
        assert row.state == 'pending_v3'
        assert row.request['promotion_type'] == 'single_discount'
        assert row.request['discount_products'][0]['skus'][0]['activity_price_fen'] == 4594
        saved = session.get(MarketingRun, first.json()['runId'])
        assert saved.request['promotionType'] == 'single_discount'
        assert saved.request['discountProducts'][1]['productId'] == '1002'
    assert client.post('/internal/worker/v1/direct/claim', headers=auth(device, '2')).status_code == 204
    receipt = {'status': 'success', 'result': {'kind': 'douyin.marketing', 'operation': 'add',
        'platform_shop_id': '123', 'data': {'activity_id': '456', 'campaign_id': '654',
        'requested_product_ids': ['1001', '1002'],
        'sku_prices': [{'product_id': '1001', 'sku_id': '2001', 'activity_price_fen': 4594},
                       {'product_id': '1002', 'sku_id': '2002', 'activity_price_fen': 980}],
        'added_product_ids': ['1001'], 'updated_product_ids': ['1002'], 'already_product_ids': [],
        'before_count': 1, 'after_count': 2, 'preserved_originals': True}}}
    headers = auth(device)
    claimed = client.post('/internal/worker/v1/direct/claim', headers=headers)
    assert claimed.status_code == 200 and claimed.headers['X-Operations-Capability-Version'] == '3'
    delivery = {'Authorization': headers['Authorization'], 'X-Device-ID': device,
                'X-Operations-Attempt': '1'}
    url = f"/internal/worker/v1/direct/{claimed.json()['task_id']}/result"
    wrong = {**receipt, 'result': {**receipt['result'], 'data': {**receipt['result']['data'],
        'sku_prices': [{'product_id': '1001', 'sku_id': '2001', 'activity_price_fen': 4500},
                       {'product_id': '1002', 'sku_id': '2002', 'activity_price_fen': 980}]}}}
    assert client.post(url, headers=delivery, json=wrong).status_code == 422
    assert client.post(url, headers=delivery, json=receipt).status_code == 200
    result = client.get('/api/v1/marketing/runs/' + first.json()['runId'], headers=admin).json()
    assert result['state'] == 'succeeded' and result['result']['after_count'] == 2


def test_create_records_new_activity_and_blocks_parallel_create(context, monkeypatch):
    client, app, admin, device, body = prepared(context, monkeypatch)
    create = {**body, 'operation': 'create', 'activityId': None, 'title': '常驻直降', 'durationDays': 365}
    run = client.post('/api/v1/marketing/runs', headers=admin, json=create)
    assert run.status_code == 202
    assert client.post('/api/v1/marketing/runs', headers=admin,
                       json={**create, 'requestKey': str(uuid4())}).status_code == 409
    receipt = {'status': 'success', 'result': {'kind': 'douyin.marketing', 'operation': 'create',
        'platform_shop_id': '123', 'data': {'activity_id': '777', 'campaign_id': '778',
        'requested_product_ids': ['1001', '1002'],
        'sku_prices': [{'product_id': '1001', 'sku_id': '2001', 'activity_price_fen': 4594,
                        'general_final_price_fen': 4594, 'lowest_final_price_fen': 3794},
                       {'product_id': '1002', 'sku_id': '2002', 'activity_price_fen': 980}],
        'after_count': 2}}}
    _claimed, delivered = claim_and_deliver(client, device, receipt)
    assert delivered.status_code == 200
    result = client.get('/api/v1/marketing/runs/' + run.json()['runId'], headers=admin).json()
    assert result['state'] == 'succeeded' and result['activityId'] == '777'
    assert result['result']['sku_prices'][0]['lowest_final_price_fen'] == 3794


def test_remove_receipt_counts(context, monkeypatch):
    client, _app, admin, device, body = prepared(context, monkeypatch)
    remove = {key: value for key, value in body.items() if key != 'discountProducts'}
    remove.update(operation='remove', productIds=['1001', '1002'])
    run = client.post('/api/v1/marketing/runs', headers=admin, json=remove)
    assert run.status_code == 202
    receipt = {'status': 'success', 'result': {'kind': 'douyin.marketing', 'operation': 'remove',
        'platform_shop_id': '123', 'data': {'activity_id': '456',
        'requested_product_ids': ['1001', '1002'], 'removed_product_ids': ['1001'],
        'absent_product_ids': ['1002'], 'before_count': 3, 'after_count': 2,
        'preserved_originals': True}}}
    _claimed, delivered = claim_and_deliver(client, device, receipt)
    assert delivered.status_code == 200
    assert client.get('/api/v1/marketing/runs/' + run.json()['runId'], headers=admin).json()['state'] == 'succeeded'


def test_detail_list_returns_sku_prices(context, monkeypatch):
    client, _app, admin, device, body = prepared(context, monkeypatch)
    detail = {key: value for key, value in body.items() if key != 'discountProducts'}
    detail.update(operation='list', page=1, pageSize=20)
    run = client.post('/api/v1/marketing/runs', headers=admin, json=detail)
    assert run.status_code == 202
    receipt = {'status': 'success', 'result': {'kind': 'douyin.marketing', 'operation': 'list',
        'platform_shop_id': '123', 'data': {'activity_id': '456', 'name': '常驻直降', 'mode': 'amount_off',
        'items': [{'product_id': '1001', 'skus': [{'product_id': '1001', 'sku_id': '2001',
            'origin_price_fen': 4694, 'activity_price_fen': 4594, 'user_limit': 1}]}],
        'page': 1, 'page_size': 20, 'total': 1}}}
    _claimed, delivered = claim_and_deliver(client, device, receipt)
    assert delivered.status_code == 200
    result = client.get('/api/v1/marketing/runs/' + run.json()['runId'], headers=admin).json()
    assert result['result']['items'][0]['skus'][0]['activity_price_fen'] == 4594


@pytest.mark.parametrize('skill,version', [('2.0.0', '0.6.0-dev.113'), ('3.0.0', '0.6.0-dev.112')])
def test_unsupported_workstation_cannot_submit_single(context, monkeypatch, skill, version):
    client, _app, admin, _device, body = prepared(context, monkeypatch, skill=skill, version=version)
    shops = client.get('/api/v1/marketing/shops', headers=admin).json()['shops'][0]
    assert shops['singleDiscountAvailable'] is False
    assert client.post('/api/v1/marketing/runs', headers=admin, json=body).status_code == 409


def test_create_unknown_result_blocks_new_create_until_reconciled(context, monkeypatch):
    client, _app, admin, device, body = prepared(context, monkeypatch)
    create = {**body, 'operation': 'create', 'activityId': None, 'title': '常驻直降'}
    run = client.post('/api/v1/marketing/runs', headers=admin, json=create)
    receipt = {'status': 'failed', 'result': {'kind': 'douyin.marketing'},
               'error_code': 'MARKETING_RESULT_UNKNOWN', 'error_message': '活动需要核对'}
    _claimed, delivered = claim_and_deliver(client, device, receipt)
    assert delivered.status_code == 200
    result = client.get('/api/v1/marketing/runs/' + run.json()['runId'], headers=admin).json()
    assert (result['state'], result['errorCode']) == ('unknown', 'MARKETING_RESULT_UNKNOWN')
    assert client.post('/api/v1/marketing/runs', headers=admin,
                       json={**create, 'requestKey': str(uuid4())}).status_code == 409


def test_before_write_failure_releases_activity(context, monkeypatch):
    client, _app, admin, device, body = prepared(context, monkeypatch)
    run = client.post('/api/v1/marketing/runs', headers=admin, json=body)
    receipt = {'status': 'failed', 'result': {'kind': 'douyin.marketing'},
               'error_code': 'PRICE_GUARDRAIL', 'error_message': '活动价未通过护栏'}
    _claimed, delivered = claim_and_deliver(client, device, receipt)
    assert delivered.status_code == 200
    result = client.get('/api/v1/marketing/runs/' + run.json()['runId'], headers=admin).json()
    assert (result['state'], result['errorCode']) == ('failed', 'PRICE_GUARDRAIL')
    assert client.post('/api/v1/marketing/runs', headers=admin,
                       json={**body, 'requestKey': str(uuid4())}).status_code == 202
