from dataclasses import replace
import secrets
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.marketing.models import MarketingRun
from app.rpa_queue.models import RpaTask
from app.selection.center_client import CenterClient, MappedShop
from test_foundation import context
from test_marketing_queue import add_run
from test_sourcing_postgres import sourcing_database_url
from app.rpa_queue.service import claim


def prepared(context, monkeypatch, *, skill='2.0.0', version='0.6.0-dev.113'):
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
            'platformShopId': '123', 'operation': 'add', 'promotionType': 'newcomer_gift',
            'activityId': '456', 'giftProducts': [{'productId': '1001', 'amountYuan': 1},
                                                   {'productId': '1002', 'amountYuan': 2}]}
    return client, app, admin, device, body


def auth(device, version='2'):
    headers = {'Authorization': 'Bearer ' + secrets.token_urlsafe(40), 'X-Device-ID': device,
            'X-Executor-Kind': 'workstation', 'X-Workstation-Instance': str(uuid4()),
            'X-Workstation-Generation': '1', 'X-Operations-Capability': 'douyin.marketing'}
    if version is not None:
        headers['X-Operations-Capability-Version'] = version
    return headers


@pytest.mark.parametrize('amount', [1.1, 2.0, '2', True, 0, -1])
def test_gift_amount_requires_positive_integer_yuan(context, monkeypatch, amount):
    client, _app, admin, _device, body = prepared(context, monkeypatch)
    body['giftProducts'][0]['amountYuan'] = amount
    assert client.post('/api/v1/marketing/runs', headers=admin, json=body).status_code == 422


def test_gift_is_device_bound_idempotent_and_old_workstation_cannot_claim(context, monkeypatch):
    client, app, admin, device, body = prepared(context, monkeypatch)
    assert client.get('/api/v1/marketing/shops', headers=admin).json()['shops'][0]['newcomerGiftAvailable'] is True
    first = client.post('/api/v1/marketing/runs', headers=admin, json=body)
    assert first.status_code == 202
    assert client.post('/api/v1/marketing/runs', headers=admin, json=body).json() == first.json()
    assert client.post('/api/v1/marketing/runs', headers=admin,
                       json={**body, 'requestKey': str(uuid4())}).status_code == 409
    assert client.post('/api/v1/marketing/runs', headers=admin,
                       json={**body, 'requestKey': str(uuid4()), 'giftProducts': body['giftProducts'] * 2}).status_code == 422
    with app.state.database.sessions() as session:
        row = session.scalar(select(RpaTask))
        assert row.request['promotion_type'] == 'newcomer_gift'
        assert row.state == 'pending_v2'
        assert row.request['gift_products'] == [{'product_id': '1001', 'amount_yuan': 1},
                                                {'product_id': '1002', 'amount_yuan': 2}]
    old = auth(device, None)
    assert client.post('/internal/worker/v1/direct/claim', headers=old).status_code == 204
    current = {**old, 'X-Operations-Capability-Version': '2'}
    claimed = client.post('/internal/worker/v1/direct/claim', headers=current)
    assert claimed.status_code == 200 and claimed.json()['input']['promotion_type'] == 'newcomer_gift'
    assert claimed.headers['X-Operations-Capability-Version'] == '2'
    receipt = {'status': 'success', 'result': {'kind': 'douyin.marketing', 'operation': 'add',
        'platform_shop_id': '123', 'data': {'activity_id': '456', 'requested_product_ids': ['1001', '1002'],
        'product_amounts': [{'product_id': '1001', 'amount_yuan': 1}, {'product_id': '1002', 'amount_yuan': 2}],
        'added_product_ids': ['1001'], 'updated_product_ids': ['1002'], 'already_product_ids': [],
        'before_count': 2, 'after_count': 3, 'preserved_originals': True}}}
    delivery = {'Authorization': old['Authorization'], 'X-Device-ID': device, 'X-Operations-Attempt': '1'}
    url = f"/internal/worker/v1/direct/{claimed.json()['task_id']}/result"
    wrong = {**receipt, 'result': {**receipt['result'], 'data': {**receipt['result']['data'],
        'product_amounts': [{'product_id': '1001', 'amount_yuan': 2}, {'product_id': '1002', 'amount_yuan': 2}]}}}
    assert client.post(url, headers=delivery, json=wrong).status_code == 422
    assert client.post(url, headers=delivery, json=receipt).status_code == 200
    assert client.get('/api/v1/marketing/runs/' + first.json()['runId'], headers=admin).json()['state'] == 'succeeded'


@pytest.mark.parametrize('version,skill,gift,create,single', [
    ('0.6.0-mac.3', '3.2.0', True, True, True),
    ('0.6.0-mac.4', '3.0.0', True, False, True),
    ('0.6.0-mac.3', '2.0.0', True, False, False),
    ('0.6.0-mac.3', '1.0.0', False, False, False),
    ('0.6.0-mac.2', '3.2.0', False, False, False),
    ('0.5.9-mac.5', '3.2.0', False, False, False),
    ('0.6.0-mac.3x', '3.2.0', False, False, False),
    ('0.6.0-other.113', '3.2.0', False, False, False),
    ('0.6.0-dev.112', '3.2.0', False, False, False),
    ('0.6.0-dev.113', '3.2.0', True, True, True),
    ('0.6.0', '3.2.0', True, True, True),
])
def test_marketing_version_and_skill_together(context, monkeypatch, version, skill, gift, create, single):
    client, _app, admin, _device, body = prepared(context, monkeypatch, version=version, skill=skill)
    shop = client.get('/api/v1/marketing/shops', headers=admin).json()['shops'][0]
    assert (shop['newcomerGiftAvailable'], shop['newcomerGiftCreateAvailable'],
            shop['singleDiscountAvailable']) == (gift, create, single)
    for kind, available in [('newcomer_gift', gift), ('single_discount', single)]:
        query = {k: body[k] for k in ('deviceId', 'localShopId', 'platformShopId')}
        query.update(operation='list', promotionType=kind, requestKey=str(uuid4()))
        reply = client.post('/api/v1/marketing/runs', headers=admin, json=query)
        assert reply.status_code == (202 if available else 409)
        if available:
            assert reply.json()['deviceId'] == body['deviceId']


@pytest.mark.parametrize('skill,version', [('1.0.0', '0.6.0-dev.113'), ('2.0.0', '0.6.0-dev.112')])
def test_unsupported_workstation_cannot_submit_gift(context, monkeypatch, skill, version):
    client, _app, admin, _device, body = prepared(context, monkeypatch, skill=skill, version=version)
    assert client.get('/api/v1/marketing/shops', headers=admin).json()['shops'][0]['newcomerGiftAvailable'] is False
    assert client.post('/api/v1/marketing/runs', headers=admin, json=body).status_code == 409


def test_gift_detail_and_old_discount_idempotency(context, monkeypatch):
    client, app, admin, device, body = prepared(context, monkeypatch)
    detail = {key: value for key, value in body.items() if key not in ('giftProducts',)}
    detail.update(operation='list', requestKey=str(uuid4()), page=2, pageSize=50)
    run = client.post('/api/v1/marketing/runs', headers=admin, json=detail)
    assert run.status_code == 202
    with app.state.database.sessions() as session:
        row = session.scalar(select(RpaTask).where(RpaTask.dispatch_id == run.json()['runId']))
        assert row.request['activity_id'] == '456' and row.request['operation'] == 'list'
        assert row.request['page'] == 2 and row.request['page_size'] == 50
    discount = {key: value for key, value in body.items() if key not in ('giftProducts', 'promotionType')}
    discount.update(requestKey=str(uuid4()), activityId='789', discount='4.5', productIds=['1001'])
    first = client.post('/api/v1/marketing/runs', headers=admin, json=discount)
    assert first.status_code == 202
    with app.state.database.sessions.begin() as session:
        saved = session.get(MarketingRun, first.json()['runId'])
        assert 'promotionType' not in saved.request and 'giftProducts' not in saved.request
    assert client.post('/api/v1/marketing/runs', headers=admin, json=discount).json() == first.json()


def test_older_marketing_client_skips_gift_backlog_for_same_shop(context, monkeypatch):
    client, app, admin, device, body = prepared(context, monkeypatch)
    gift = client.post('/api/v1/marketing/runs', headers=admin, json=body)
    discount = {key: value for key, value in body.items() if key not in ('giftProducts', 'promotionType')}
    discount.update(requestKey=str(uuid4()), activityId='789', discount='4.5', productIds=['1001'])
    existing = client.post('/api/v1/marketing/runs', headers=admin, json=discount)
    assert gift.status_code == existing.status_code == 202
    with app.state.database.sessions.begin() as session:
        for dispatch_id, when in ((gift.json()['runId'], 1), (existing.json()['runId'], 2)):
            row = session.scalar(select(RpaTask).where(RpaTask.dispatch_id == dispatch_id))
            row.created_at = when
    response = client.post('/internal/worker/v1/direct/claim', headers=auth(device, None))
    assert response.status_code == 200
    assert response.json()['input']['activity_id'] == '789'
    with app.state.database.sessions() as session:
        gift_task = session.scalar(select(RpaTask).where(RpaTask.dispatch_id == gift.json()['runId']))
        assert gift_task.state == 'pending_v2'


def test_postgres_old_client_skips_gift_backlog(sourcing_database_url):
    engine = create_engine(sourcing_database_url)
    device = str(uuid4())
    try:
        with Session(engine) as session, session.begin():
            _gift_run, gift_id = add_run(session, device=device, activity='456')
            _full_run, full_id = add_run(session, device=device, activity='789')
            gift = session.get(RpaTask, gift_id)
            gift.request = {**gift.request, 'promotion_type': 'newcomer_gift'}
            gift.state = 'pending_v2'
            session.get(RpaTask, full_id).created_at = 2
        with Session(engine) as session, session.begin():
            selected = claim(session, device, 'a' * 64, now=100, allow_marketing=True)
            assert selected is not None and selected['task_id'] == full_id
            assert session.get(RpaTask, gift_id).state == 'pending_v2'
    finally:
        engine.dispose()


def test_gift_unknown_result_keeps_activity_write_locked(context, monkeypatch):
    client, _app, admin, device, body = prepared(context, monkeypatch)
    run = client.post('/api/v1/marketing/runs', headers=admin, json=body)
    headers = auth(device)
    task = client.post('/internal/worker/v1/direct/claim', headers=headers).json()
    delivery = {'Authorization': headers['Authorization'], 'X-Device-ID': device, 'X-Operations-Attempt': '1'}
    receipt = {'status': 'failed', 'result': {'kind': 'douyin.marketing'},
               'error_code': 'MARKETING_RESULT_UNKNOWN', 'error_message': '活动需要核对'}
    assert client.post(f"/internal/worker/v1/direct/{task['task_id']}/result", headers=delivery, json=receipt).status_code == 200
    result = client.get('/api/v1/marketing/runs/' + run.json()['runId'], headers=admin).json()
    assert (result['state'], result['errorCode']) == ('unknown', 'MARKETING_RESULT_UNKNOWN')
    assert client.post('/api/v1/marketing/runs', headers=admin,
                       json={**body, 'requestKey': str(uuid4())}).status_code == 409


def test_gift_read_retry_remains_in_v2_queue(context, monkeypatch):
    client, app, admin, device, body = prepared(context, monkeypatch)
    body = {key: value for key, value in body.items() if key != 'giftProducts'}
    body['operation'] = 'list'
    assert client.post('/api/v1/marketing/runs', headers=admin, json=body).status_code == 202
    headers = auth(device)
    task = client.post('/internal/worker/v1/direct/claim', headers=headers).json()
    delivery = {'Authorization': headers['Authorization'], 'X-Device-ID': device, 'X-Operations-Attempt': '1'}
    receipt = {'status': 'failed', 'result': {'kind': 'douyin.marketing'},
               'error_code': 'SIGNER_UNAVAILABLE', 'error_message': '签名暂不可用'}
    assert client.post(f"/internal/worker/v1/direct/{task['task_id']}/result", headers=delivery, json=receipt).status_code == 200
    with app.state.database.sessions.begin() as session:
        queued = session.get(RpaTask, task['task_id'])
        assert queued.state == 'pending_v2'
        queued.lease_until = 0
    assert client.post('/internal/worker/v1/direct/claim', headers=auth(device, None)).status_code == 204
    assert client.post('/internal/worker/v1/direct/claim', headers=headers).json()['task_id'] == task['task_id']


def test_expired_gift_read_returns_to_v2_queue(context, monkeypatch):
    client, app, admin, device, body = prepared(context, monkeypatch)
    body = {key: value for key, value in body.items() if key != 'giftProducts'}
    body['operation'] = 'list'
    assert client.post('/api/v1/marketing/runs', headers=admin, json=body).status_code == 202
    headers = auth(device)
    first = client.post('/internal/worker/v1/direct/claim', headers=headers).json()
    with app.state.database.sessions.begin() as session:
        session.get(RpaTask, first['task_id']).lease_until = 0
    assert client.post('/internal/worker/v1/direct/claim', headers=auth(device, None)).status_code == 204
    with app.state.database.sessions() as session:
        assert session.get(RpaTask, first['task_id']).state == 'pending_v2'
    assert client.post('/internal/worker/v1/direct/claim', headers=headers).json()['direct_attempt'] == 2


def test_invalid_capability_version_header_is_rejected(context, monkeypatch):
    client, _app, _admin, device, _body = prepared(context, monkeypatch)
    assert client.post('/internal/worker/v1/direct/claim', headers=auth(device, '4')).status_code == 422
