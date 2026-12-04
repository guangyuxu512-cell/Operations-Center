from dataclasses import replace
from datetime import UTC, datetime
import asyncio
import secrets
import time
from uuid import uuid4

import httpx
from sqlalchemy import select

from app.marketing.models import MarketingRun
from app.rpa_queue.models import RpaTask
from app.selection.center_client import CenterClient, MappedShop
from test_foundation import context, groups


def prepared(context, monkeypatch):
    client, app, admin, settings = context
    device = str(uuid4())
    app.state.settings = replace(settings, direct_rpa_enabled=True, native_workstation_operations_enabled=True,
        center_origin='https://center.test', center_token='fixture-token', public_origin='https://ops.test')
    async def mapped(_self, **_options):
        return [MappedShop(device, 'local-a', '123', '测试店', True, None,
                           device_name='测试工作站', skill_version='1.0.0', executor_kind='workstation')]
    monkeypatch.setattr(CenterClient, 'mapped_shops', mapped)
    app.state.center_transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={'Cache-Control': 'no-store'}, json={'device_id': device, 'device_enabled': True}))
    request = {'requestKey': str(uuid4()), 'deviceId': device, 'localShopId': 'local-a',
               'platformShopId': '123', 'operation': 'add', 'activityId': '456',
               'discount': '4.5', 'productIds': ['1001', '1002']}
    return client, app, admin, device, request


def test_write_requires_specific_permission_valid_scope_and_device(context, monkeypatch):
    client, _app, admin, _device, body = prepared(context, monkeypatch)
    token = client.post('/api/v1/tokens', headers=admin, json={
        'name': '营销只读', 'permissions': ['marketing.read']}).json()['token']
    reader = {'Authorization': 'Bearer ' + token}
    assert client.post('/api/v1/marketing/runs', headers=reader, json=body).status_code == 403
    assert client.get('/api/v1/marketing/shops', headers=reader).json()['shops'][0]['shopName'] == '测试店'
    group_id = groups(client, admin)['sourcing']
    scoped = client.post('/api/v1/tokens', headers=admin, json={
        'name': '限定候选组', 'permissions': ['marketing.write'], 'groupIds': [group_id]}).json()['token']
    assert client.post('/api/v1/marketing/runs', headers={'Authorization': 'Bearer ' + scoped}, json=body).status_code == 403
    assert client.post('/api/v1/marketing/runs', headers=admin,
        json={**body, 'platformShopId': '999'}).status_code == 409
    assert client.post('/api/v1/marketing/runs', headers=admin,
        json={**body, 'productIds': ['1001', '1001']}).status_code == 422
    assert client.post('/api/v1/marketing/runs', headers=admin,
        json={**body, 'discount': '4.55'}).status_code == 422
    assert client.post('/api/v1/marketing/runs', headers=admin,
        json={**body, 'cookie': 'fixture'}).status_code == 422


def test_write_is_idempotent_and_one_activity_has_only_one_outstanding_write(context, monkeypatch):
    client, app, admin, _device, body = prepared(context, monkeypatch)
    first = client.post('/api/v1/marketing/runs', headers=admin, json=body)
    assert first.status_code == 202
    assert client.post('/api/v1/marketing/runs', headers=admin, json=body).json() == first.json()
    assert client.post('/api/v1/marketing/runs', headers=admin,
        json={**body, 'productIds': ['1003']}).status_code == 409
    assert client.post('/api/v1/marketing/runs', headers=admin,
        json={**body, 'requestKey': str(uuid4())}).status_code == 409
    with app.state.database.sessions() as session:
        row = session.scalar(select(RpaTask))
        assert row.request['discount_tenths'] == 45 and row.request['product_ids'] == ['1001', '1002']
        assert session.scalar(select(MarketingRun)).id == first.json()['runId']


def test_workstation_receipt_checks_original_products_and_is_idempotent(context, monkeypatch):
    client, app, admin, device, body = prepared(context, monkeypatch)
    run_id = client.post('/api/v1/marketing/runs', headers=admin, json=body).json()['runId']
    token = secrets.token_urlsafe(40)
    auth = {'Authorization': 'Bearer ' + token, 'X-Device-ID': device,
            'X-Executor-Kind': 'workstation', 'X-Workstation-Instance': str(uuid4()),
            'X-Workstation-Generation': '1', 'X-Operations-Capability': 'douyin.marketing'}
    claimed = client.post('/internal/worker/v1/direct/claim', headers=auth)
    assert claimed.status_code == 200 and claimed.json()['skill_id'] == 'douyin.marketing'
    task_id = claimed.json()['task_id']
    delivery = {'Authorization': auth['Authorization'], 'X-Device-ID': device, 'X-Operations-Attempt': '1'}
    data = {'activity_id': '456', 'requested_product_ids': ['1001', '1002'], 'added_product_ids': ['1001'],
            'already_product_ids': ['1002'], 'before_count': 703, 'after_count': 704, 'preserved_originals': True}
    result = {'status': 'success', 'result': {'kind': 'douyin.marketing', 'operation': 'add',
        'platform_shop_id': '123', 'data': data}}
    url = f'/internal/worker/v1/direct/{task_id}/result'
    invalid = {**result, 'result': {**result['result'], 'data': {**data, 'preserved_originals': False}}}
    assert client.post(url, headers=delivery, json=invalid).status_code == 422
    first = client.post(url, headers=delivery, json=result)
    assert first.status_code == 200
    assert client.post(url, headers=delivery, json=result).json() == first.json()
    assert client.get('/api/v1/marketing/runs/' + run_id, headers=admin).json()['state'] == 'succeeded'
    with app.state.database.sessions() as session:
        assert session.get(RpaTask, task_id).state == 'done'


def test_uncertain_write_is_not_retried_or_released(context, monkeypatch):
    client, _app, admin, device, body = prepared(context, monkeypatch)
    run_id = client.post('/api/v1/marketing/runs', headers=admin, json=body).json()['runId']
    token = secrets.token_urlsafe(40)
    auth = {'Authorization': 'Bearer ' + token, 'X-Device-ID': device,
            'X-Executor-Kind': 'workstation', 'X-Workstation-Instance': str(uuid4()),
            'X-Workstation-Generation': '1', 'X-Operations-Capability': 'douyin.marketing'}
    task = client.post('/internal/worker/v1/direct/claim', headers=auth).json()
    delivery = {'Authorization': auth['Authorization'], 'X-Device-ID': device, 'X-Operations-Attempt': '1'}
    response = client.post(f"/internal/worker/v1/direct/{task['task_id']}/result", headers=delivery, json={
        'status': 'failed', 'result': {'kind': 'douyin.marketing'},
        'error_code': 'PLATFORM_TIMEOUT', 'error_message': '操作结果待核实'})
    assert response.status_code == 200
    run = client.get('/api/v1/marketing/runs/' + run_id, headers=admin).json()
    assert (run['state'], run['errorCode']) == ('unknown', 'MARKETING_RESULT_UNKNOWN')
    assert client.post('/api/v1/marketing/runs', headers=admin,
        json={**body, 'requestKey': str(uuid4())}).status_code == 409
    writer = client.post('/api/v1/tokens', headers=admin, json={
        'name': '只写营销', 'permissions': ['marketing.write']}).json()['token']
    ack_url = f'/api/v1/marketing/runs/{run_id}/acknowledge'
    assert client.post(ack_url, headers={'Authorization': 'Bearer ' + writer},
                       json={'observedState': 'applied', 'executionStopped': True}).status_code == 403
    assert client.post(ack_url, headers=admin, json={'observedState': 'applied'}).status_code == 422
    assert client.post(ack_url, headers=admin,
                       json={'observedState': 'applied', 'executionStopped': False}).status_code == 422
    reviewed = client.post(ack_url, headers=admin,
                           json={'observedState': 'applied', 'executionStopped': True})
    assert reviewed.status_code == 200 and reviewed.json()['state'] == 'resolved'
    assert reviewed.json()['errorCode'] == 'MARKETING_RESULT_UNKNOWN'
    assert reviewed.json()['result']['observedState'] == 'applied'
    assert client.post(ack_url, headers=admin,
                       json={'observedState': 'applied', 'executionStopped': True}).status_code == 409
    assert client.post('/api/v1/marketing/runs', headers=admin,
        json={**body, 'requestKey': str(uuid4())}).status_code == 202


def test_activity_list_is_paginated_and_read_only(context, monkeypatch):
    client, _app, admin, device, source = prepared(context, monkeypatch)
    body = {key: source[key] for key in ('requestKey', 'deviceId', 'localShopId', 'platformShopId')}
    body.update(operation='list', page=1, pageSize=20)
    run_id = client.post('/api/v1/marketing/runs', headers=admin, json=body).json()['runId']
    token = secrets.token_urlsafe(40)
    auth = {'Authorization': 'Bearer ' + token, 'X-Device-ID': device,
            'X-Executor-Kind': 'workstation', 'X-Workstation-Instance': str(uuid4()),
            'X-Workstation-Generation': '1', 'X-Operations-Capability': 'douyin.marketing'}
    task = client.post('/internal/worker/v1/direct/claim', headers=auth).json()
    assert task['input']['page'] == 1 and task['input']['page_size'] == 20
    delivery = {'Authorization': auth['Authorization'], 'X-Device-ID': device, 'X-Operations-Attempt': '1'}
    data = {'items': [{'activity_id': '456', 'name': '测试折扣', 'discount_tenths': 45,
                       'product_count': None, 'activity_status': 1, 'start_time': 1, 'end_time': 100}],
            'page': 1, 'page_size': 20, 'total': 1}
    result = {'status': 'success', 'result': {'kind': 'douyin.marketing', 'operation': 'list',
                                              'platform_shop_id': '123', 'data': data}}
    url = f"/internal/worker/v1/direct/{task['task_id']}/result"
    invalid = {**result, 'result': {**result['result'], 'data': {**data, 'page': 2}}}
    assert client.post(url, headers=delivery, json=invalid).status_code == 422
    assert client.post(url, headers=delivery, json=result).status_code == 200
    assert client.get('/api/v1/marketing/runs/' + run_id, headers=admin).json()['result'] == data


def test_marketing_discovery_requires_actual_workstation_capability(context):
    client, app, admin, settings = context
    device = str(uuid4())
    app.state.settings = replace(settings, direct_rpa_enabled=True, native_workstation_operations_enabled=True,
        center_origin='https://center.test', center_token='fixture-token', public_origin='https://ops.test',
        native_workstation_only_devices=(device,))
    advertised = [True]

    def center(request):
        if request.url.path == '/api/v1/devices':
            return httpx.Response(200, json={'items': [{'device_id': device, 'enabled': True,
                'workstation_runtime': {'app_version': '0.6.0-dev.112', 'connection_status': 'online',
                                        'last_seen_at': datetime.now(UTC).isoformat()}}], 'total': 1})
        if request.url.path.endswith('/skill-capabilities'):
            skills = [{'skill_id': 'douyin.marketing', 'runtime': 'rpa', 'version': '1.0.0',
                       'classification': 'business'}] if advertised[0] else []
            return httpx.Response(200, json=skills)
        assert request.url.path.endswith('/local-shops')
        assert request.url.params.get('executor_kind') == 'workstation'
        return httpx.Response(200, json={'available': True, 'shops': [{'local_shop_id': 'local-a',
            'platform_shop_id': '123', 'shop_name': '测试店', 'platform': 'douyin', 'session_status': 'valid'}]})

    app.state.center_transport = httpx.MockTransport(center)
    shops = client.get('/api/v1/marketing/shops', headers=admin).json()['shops']
    assert len(shops) == 1 and shops[0]['available'] is True
    body = {'requestKey': str(uuid4()), 'deviceId': device, 'localShopId': 'local-a',
            'platformShopId': '123', 'operation': 'list'}
    assert client.post('/api/v1/marketing/runs', headers=admin, json=body).status_code == 202
    advertised[0] = False
    shops = client.get('/api/v1/marketing/shops', headers=admin).json()['shops']
    assert len(shops) == 1 and shops[0]['reason'] == 'SKILL_UNAVAILABLE'
    assert client.post('/api/v1/marketing/runs', headers=admin,
                       json={**body, 'requestKey': str(uuid4())}).status_code == 409


def test_old_workstation_cannot_claim_a_marketing_task(context, monkeypatch):
    client, _app, admin, device, body = prepared(context, monkeypatch)
    run_id = client.post('/api/v1/marketing/runs', headers=admin, json=body).json()['runId']
    auth = {'Authorization': 'Bearer ' + secrets.token_urlsafe(40), 'X-Device-ID': device,
            'X-Executor-Kind': 'workstation', 'X-Workstation-Instance': str(uuid4()),
            'X-Workstation-Generation': '1'}
    url = '/internal/worker/v1/direct/claim'
    assert client.post(url, headers=auth).status_code == 204
    assert client.get('/api/v1/marketing/runs/' + run_id, headers=admin).json()['state'] == 'queued'
    current = client.post(url, headers={**auth, 'X-Operations-Capability': 'douyin.marketing'})
    assert current.status_code == 200 and current.json()['skill_id'] == 'douyin.marketing'


def test_offline_expiry_is_reconciled_without_device_and_late_receipt_is_accepted(context, monkeypatch):
    from app.rpa_queue.reconcile import tick
    client, app, admin, device, body = prepared(context, monkeypatch)
    run_id = client.post('/api/v1/marketing/runs', headers=admin, json=body).json()['runId']
    token = secrets.token_urlsafe(40)
    auth = {'Authorization': 'Bearer ' + token, 'X-Device-ID': device,
            'X-Executor-Kind': 'workstation', 'X-Workstation-Instance': str(uuid4()),
            'X-Workstation-Generation': '1', 'X-Operations-Capability': 'douyin.marketing'}
    task = client.post('/internal/worker/v1/direct/claim', headers=auth).json()
    with app.state.database.sessions.begin() as session:
        session.get(RpaTask, task['task_id']).lease_until = int(time.time()) - 1
    assert asyncio.run(tick(app)) == 1
    status = client.get('/api/v1/marketing/runs/' + run_id, headers=admin).json()
    assert (status['state'], status['errorCode']) == ('unknown', 'MARKETING_RESULT_UNKNOWN')
    assert client.post('/api/v1/marketing/runs', headers=admin,
                       json={**body, 'requestKey': str(uuid4())}).status_code == 409
    receipt = {'status': 'success', 'result': {'kind': 'douyin.marketing', 'operation': 'add',
        'platform_shop_id': '123', 'data': {'activity_id': '456', 'requested_product_ids': ['1001', '1002'],
        'added_product_ids': ['1001'], 'already_product_ids': ['1002'], 'before_count': 703,
        'after_count': 704, 'preserved_originals': True}}}
    delivery = {'Authorization': auth['Authorization'], 'X-Device-ID': device, 'X-Operations-Attempt': '1'}
    assert client.post(f"/internal/worker/v1/direct/{task['task_id']}/result", headers=delivery, json=receipt).status_code == 200
    assert client.get('/api/v1/marketing/runs/' + run_id, headers=admin).json()['state'] == 'succeeded'
