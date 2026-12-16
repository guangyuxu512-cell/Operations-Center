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


def prepared(context, monkeypatch, *, skill='3.1.0', version='0.6.0-dev.113'):
    client, app, admin, settings = context
    device = str(uuid4())
    app.state.settings = replace(settings, direct_rpa_enabled=True, native_workstation_operations_enabled=True,
        center_origin='https://center.test', center_token='fixture-token', public_origin='https://ops.test')
    async def mapped(_self, **_options):
        return [MappedShop(device, 'local-a', '123', '测试店', True, None, skill_version=skill,
                           executor_kind='workstation', workstation_version=version)]
    monkeypatch.setattr(CenterClient, 'mapped_shops', mapped)
    app.state.center_transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={'Cache-Control': 'no-store'}, json={'device_id': device, 'device_enabled': True}))
    body = {'requestKey': str(uuid4()), 'deviceId': device, 'localShopId': 'local-a',
            'platformShopId': '123', 'operation': 'create', 'promotionType': 'newcomer_gift',
            'title': '新人礼金', 'giftProducts': [{'productId': '1001', 'amountYuan': 1},
                                                  {'productId': '1002', 'amountYuan': 2}]}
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


def success_receipt(amounts=((('1001', 1), ('1002', 2))), activity='777'):
    return {'status': 'success', 'result': {'kind': 'douyin.marketing', 'operation': 'create',
        'platform_shop_id': '123', 'data': {'activity_id': activity, 'name': '试点礼金',
        'requested_product_ids': [item[0] for item in amounts],
        'product_amounts': [{'product_id': pid, 'amount_yuan': yuan} for pid, yuan in amounts],
        'after_count': len(amounts), 'start_time': 1797000000, 'end_time': 1804776000,
        'renew_switch_on': False}}}


@pytest.mark.parametrize('patch', [
    {'title': '新' * 26},
    {'title': None},
    {'durationDays': 181},
    {'durationDays': 365},
    {'durationDays': 0},
    {'activityId': '456'},
    {'giftProducts': []},
    {'giftProducts': [{'productId': '1001', 'amountYuan': 1}, {'productId': '1001', 'amountYuan': 2}]},
    {'discount': '4.5'},
    {'productIds': ['1001']},
    {'discountProducts': [{'productId': '1001', 'skus': [
        {'skuId': '2001', 'listingPriceFen': 4694, 'activityPriceFen': 4594}]}]},
    {'renewSwitchOn': 'yes'},
    {'renewSwitchOn': 1},
    {'page': 2},
])
def test_gift_create_field_validation(context, monkeypatch, patch):
    client, _app, admin, _device, body = prepared(context, monkeypatch)
    body.update(patch)
    assert client.post('/api/v1/marketing/runs', headers=admin, json=body).status_code == 422


@pytest.mark.parametrize('amount', [1.1, 2.0, '2', True, 0, -1])
def test_gift_create_amount_requires_positive_integer_yuan(context, monkeypatch, amount):
    client, _app, admin, _device, body = prepared(context, monkeypatch)
    body['giftProducts'][0]['amountYuan'] = amount
    assert client.post('/api/v1/marketing/runs', headers=admin, json=body).status_code == 422


def test_full_discount_create_remove_and_gift_remove_still_rejected(context, monkeypatch):
    client, _app, admin, _device, body = prepared(context, monkeypatch)
    full_create = {key: value for key, value in body.items() if key not in ('giftProducts', 'title')}
    full_create.update(promotionType='full_discount', discount='4.5', productIds=['1001'])
    assert client.post('/api/v1/marketing/runs', headers=admin, json=full_create).status_code == 422
    full_remove = {**full_create, 'operation': 'remove', 'activityId': '456'}
    assert client.post('/api/v1/marketing/runs', headers=admin, json=full_remove).status_code == 422
    gift_remove = {key: value for key, value in body.items() if key != 'title'}
    gift_remove.update(operation='remove', activityId='456')
    assert client.post('/api/v1/marketing/runs', headers=admin, json=gift_remove).status_code == 422


def test_create_records_new_activity_and_blocks_parallel_create(context, monkeypatch):
    client, app, admin, device, body = prepared(context, monkeypatch)
    shop = client.get('/api/v1/marketing/shops', headers=admin).json()['shops'][0]
    assert shop['newcomerGiftAvailable'] is True
    assert shop['newcomerGiftCreateAvailable'] is True
    run = client.post('/api/v1/marketing/runs', headers=admin, json=body)
    assert run.status_code == 202
    assert client.post('/api/v1/marketing/runs', headers=admin, json=body).json() == run.json()
    assert client.post('/api/v1/marketing/runs', headers=admin,
                       json={**body, 'requestKey': str(uuid4())}).status_code == 409
    with app.state.database.sessions() as session:
        row = session.scalar(select(RpaTask))
        assert row.state == 'pending_v3'
        assert row.request['promotion_type'] == 'newcomer_gift'
        assert row.request['operation'] == 'create'
        assert row.request['title'] == '新人礼金'
        assert row.request['duration_days'] == 90
        assert row.request['renew_switch_on'] is False
        assert row.request['gift_products'] == [{'product_id': '1001', 'amount_yuan': 1},
                                                {'product_id': '1002', 'amount_yuan': 2}]
        saved = session.get(MarketingRun, run.json()['runId'])
        assert saved.request['title'] == '新人礼金'
        assert saved.request['durationDays'] == 90
        assert saved.request['renewSwitchOn'] is False
        assert 'discountProducts' not in saved.request
    assert client.post('/internal/worker/v1/direct/claim', headers=auth(device, '2')).status_code == 204
    _claimed, delivered = claim_and_deliver(client, device, success_receipt())
    assert delivered.status_code == 200
    result = client.get('/api/v1/marketing/runs/' + run.json()['runId'], headers=admin).json()
    assert result['state'] == 'succeeded' and result['activityId'] == '777'
    assert result['result']['after_count'] == 2
    assert result['result']['product_amounts'] == [{'product_id': '1001', 'amount_yuan': 1},
                                                    {'product_id': '1002', 'amount_yuan': 2}]


def test_create_explicit_duration_and_renew_reach_payload(context, monkeypatch):
    client, app, admin, _device, body = prepared(context, monkeypatch)
    body.update(durationDays=180, renewSwitchOn=True, title='新' * 25)
    run = client.post('/api/v1/marketing/runs', headers=admin, json=body)
    assert run.status_code == 202
    with app.state.database.sessions() as session:
        row = session.scalar(select(RpaTask))
        assert row.request['duration_days'] == 180
        assert row.request['renew_switch_on'] is True
        saved = session.get(MarketingRun, run.json()['runId'])
        assert saved.request['durationDays'] == 180 and saved.request['renewSwitchOn'] is True


def test_amount_mismatch_locks_unknown_until_reconciled(context, monkeypatch):
    client, _app, admin, device, body = prepared(context, monkeypatch)
    run = client.post('/api/v1/marketing/runs', headers=admin, json=body)
    assert run.status_code == 202
    _claimed, delivered = claim_and_deliver(
        client, device, success_receipt(amounts=(('1001', 3), ('1002', 2))))
    assert delivered.status_code == 200
    result = client.get('/api/v1/marketing/runs/' + run.json()['runId'], headers=admin).json()
    assert (result['state'], result['errorCode']) == ('unknown', 'MARKETING_RESULT_UNKNOWN')
    assert result['activityId'] == '777'
    assert client.post('/api/v1/marketing/runs', headers=admin,
                       json={**body, 'requestKey': str(uuid4())}).status_code == 409
    acknowledged = client.post(f"/api/v1/marketing/runs/{run.json()['runId']}/acknowledge",
                               headers=admin, json={'observedState': 'other', 'executionStopped': True})
    assert acknowledged.status_code == 200 and acknowledged.json()['state'] == 'resolved'
    assert client.post('/api/v1/marketing/runs', headers=admin,
                       json={**body, 'requestKey': str(uuid4())}).status_code == 202


def test_create_unknown_result_blocks_new_create(context, monkeypatch):
    client, _app, admin, device, body = prepared(context, monkeypatch)
    run = client.post('/api/v1/marketing/runs', headers=admin, json=body)
    receipt = {'status': 'failed', 'result': {'kind': 'douyin.marketing'},
               'error_code': 'MARKETING_RESULT_UNKNOWN', 'error_message': '活动需要核对'}
    _claimed, delivered = claim_and_deliver(client, device, receipt)
    assert delivered.status_code == 200
    result = client.get('/api/v1/marketing/runs/' + run.json()['runId'], headers=admin).json()
    assert (result['state'], result['errorCode']) == ('unknown', 'MARKETING_RESULT_UNKNOWN')
    assert client.post('/api/v1/marketing/runs', headers=admin,
                       json={**body, 'requestKey': str(uuid4())}).status_code == 409


def test_before_write_failure_releases_shop(context, monkeypatch):
    client, _app, admin, device, body = prepared(context, monkeypatch)
    run = client.post('/api/v1/marketing/runs', headers=admin, json=body)
    receipt = {'status': 'failed', 'result': {'kind': 'douyin.marketing'},
               'error_code': 'PRODUCT_INELIGIBLE', 'error_message': '商品不符合礼金资格'}
    _claimed, delivered = claim_and_deliver(client, device, receipt)
    assert delivered.status_code == 200
    result = client.get('/api/v1/marketing/runs/' + run.json()['runId'], headers=admin).json()
    assert (result['state'], result['errorCode']) == ('failed', 'PRODUCT_INELIGIBLE')
    assert client.post('/api/v1/marketing/runs', headers=admin,
                       json={**body, 'requestKey': str(uuid4())}).status_code == 202


@pytest.mark.parametrize('skill', ['2.0.0', '3.0.4'])
def test_skill_below_3_1_cannot_submit_create_but_can_add(context, monkeypatch, skill):
    client, app, admin, _device, body = prepared(context, monkeypatch, skill=skill)
    shop = client.get('/api/v1/marketing/shops', headers=admin).json()['shops'][0]
    assert shop['newcomerGiftAvailable'] is True
    assert shop['newcomerGiftCreateAvailable'] is False
    assert client.post('/api/v1/marketing/runs', headers=admin, json=body).status_code == 409
    add = {key: value for key, value in body.items() if key != 'title'}
    add.update(operation='add', activityId='456', requestKey=str(uuid4()))
    run = client.post('/api/v1/marketing/runs', headers=admin, json=add)
    assert run.status_code == 202
    with app.state.database.sessions() as session:
        row = session.scalar(select(RpaTask))
        assert row.state == 'pending_v2'
        saved = session.get(MarketingRun, run.json()['runId'])
        # Non-create snapshots keep the earlier shape for rollback readability.
        assert 'title' not in saved.request
        assert 'durationDays' not in saved.request
        assert 'renewSwitchOn' not in saved.request
        assert 'discountProducts' not in saved.request
