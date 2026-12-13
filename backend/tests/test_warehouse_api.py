from dataclasses import replace
import asyncio
import secrets
import time
from uuid import uuid4

import httpx
from sqlalchemy import select

from app.rpa_queue.models import RpaTask
from app.selection.center_client import CenterClient, MappedShop
from app.warehouse.models import WarehouseRun
from test_foundation import context, groups


def prepared(context, monkeypatch, *, skill_version='2.0.0'):
    client, app, admin, settings = context
    device = str(uuid4())
    app.state.settings = replace(settings, direct_rpa_enabled=True, native_workstation_operations_enabled=True,
        center_origin='https://center.test', center_token='fixture-token', public_origin='https://ops.test')
    async def mapped(_self, **_options):
        return [MappedShop(device, 'local-a', '123', '测试店', True, None,
                           device_name='测试设备', skill_version=skill_version, executor_kind='workstation')]
    monkeypatch.setattr(CenterClient, 'mapped_shops', mapped)
    app.state.center_transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={'Cache-Control': 'no-store'}, json={'device_id': device, 'device_enabled': True}))
    request = {'requestKey': str(uuid4()), 'deviceId': device, 'localShopId': 'local-a',
               'platformShopId': '123', 'operation': 'online', 'productId': '1001'}
    return client, app, admin, device, request


def claim_headers(device, **extra):
    return {'Authorization': 'Bearer ' + secrets.token_urlsafe(40), 'X-Device-ID': device, **extra}


def warehouse_claim(client, device):
    auth = claim_headers(device, **{'X-Executor-Kind': 'workstation',
        'X-Workstation-Instance': str(uuid4()), 'X-Workstation-Generation': '1',
        'X-Operations-Capability': 'douyin.merchant_products', 'X-Operations-Capability-Version': '2'})
    claimed = client.post('/internal/worker/v1/direct/claim', headers=auth)
    assert claimed.status_code == 200, claimed.text
    assert claimed.headers['X-Operations-Capability-Version'] == '2'
    delivery = {'Authorization': auth['Authorization'], 'X-Device-ID': device, 'X-Operations-Attempt': '1'}
    return claimed.json(), delivery


def test_write_requires_specific_permission_valid_scope_and_rejects_delete(context, monkeypatch):
    client, _app, admin, _device, body = prepared(context, monkeypatch)
    token = client.post('/api/v1/tokens', headers=admin, json={
        'name': '仓库只读', 'permissions': ['warehouse.read']}).json()['token']
    reader = {'Authorization': 'Bearer ' + token}
    assert client.post('/api/v1/warehouse/runs', headers=reader, json=body).status_code == 403
    shops = client.get('/api/v1/warehouse/shops', headers=reader).json()['shops']
    assert shops[0]['shopName'] == '测试店' and shops[0]['warehouseAvailable'] is True
    group_id = groups(client, admin)['sourcing']
    scoped = client.post('/api/v1/tokens', headers=admin, json={
        'name': '限定候选组', 'permissions': ['warehouse.write'], 'groupIds': [group_id]}).json()['token']
    assert client.post('/api/v1/warehouse/runs', headers={'Authorization': 'Bearer ' + scoped},
                       json=body).status_code == 403
    deleted = client.post('/api/v1/warehouse/runs', headers=admin, json={**body, 'operation': 'delete'})
    assert deleted.status_code == 400 and '尚未启用' in deleted.json()['detail']
    assert client.post('/api/v1/warehouse/runs', headers=admin,
        json={**body, 'platformShopId': '999'}).status_code == 409
    assert client.post('/api/v1/warehouse/runs', headers=admin,
        json={**body, 'productId': 1001}).status_code == 422
    assert client.post('/api/v1/warehouse/runs', headers=admin,
        json={**body, 'cookie': 'fixture'}).status_code == 422


def test_old_skill_version_is_not_warehouse_available(context, monkeypatch):
    client, _app, admin, _device, body = prepared(context, monkeypatch, skill_version='1.1.0')
    shops = client.get('/api/v1/warehouse/shops', headers=admin).json()['shops']
    assert shops[0]['available'] is True and shops[0]['warehouseAvailable'] is False
    assert client.get('/api/v1/store-product-shops', headers=admin).json()['shops'][0]['warehouseAvailable'] is False
    assert client.post('/api/v1/warehouse/runs', headers=admin, json=body).status_code == 409


def test_write_is_idempotent_and_one_product_has_only_one_outstanding_write(context, monkeypatch):
    client, app, admin, _device, body = prepared(context, monkeypatch)
    first = client.post('/api/v1/warehouse/runs', headers=admin, json=body)
    assert first.status_code == 202 and first.json()['state'] == 'queued'
    assert client.post('/api/v1/warehouse/runs', headers=admin, json=body).json() == first.json()
    assert client.post('/api/v1/warehouse/runs', headers=admin,
        json={**body, 'operation': 'offline'}).status_code == 409
    assert client.post('/api/v1/warehouse/runs', headers=admin,
        json={**body, 'requestKey': str(uuid4()), 'operation': 'offline'}).status_code == 409
    with app.state.database.sessions() as session:
        row = session.scalar(select(RpaTask))
        assert (row.kind, row.skill_id, row.state) == ('warehouse', 'douyin.merchant_products', 'pending_wh')
        assert row.request == {'correlation_id': first.json()['runId'], 'operation': 'online', 'product_id': '1001'}
        assert session.scalar(select(WarehouseRun)).id == first.json()['runId']


def test_old_executors_cannot_claim_a_warehouse_task(context, monkeypatch):
    client, _app, admin, device, body = prepared(context, monkeypatch)
    run_id = client.post('/api/v1/warehouse/runs', headers=admin, json=body).json()['runId']
    url = '/internal/worker/v1/direct/claim'
    # Legacy worker: no executor/capability declaration.
    assert client.post(url, headers=claim_headers(device)).status_code == 204
    # Workstation without the merchant capability declaration.
    workstation = {'X-Executor-Kind': 'workstation', 'X-Workstation-Instance': str(uuid4()),
                   'X-Workstation-Generation': '1'}
    assert client.post(url, headers=claim_headers(device, **workstation)).status_code == 204
    # Marketing capability (even v3) does not cover warehouse writes.
    marketing = {**workstation, 'X-Operations-Capability': 'douyin.marketing',
                 'X-Operations-Capability-Version': '3'}
    assert client.post(url, headers=claim_headers(device, **marketing)).status_code == 204
    # Merchant capability without the v2 declaration is invalid.
    unversioned = {**workstation, 'X-Operations-Capability': 'douyin.merchant_products'}
    assert client.post(url, headers=claim_headers(device, **unversioned)).status_code == 422
    assert client.get('/api/v1/warehouse/runs/' + run_id, headers=admin).json()['state'] == 'queued'
    task, _delivery = warehouse_claim(client, device)
    assert task['skill_id'] == 'douyin.merchant_products'
    assert task['input']['operation'] == 'online' and task['input']['product_id'] == '1001'
    assert client.get('/api/v1/warehouse/runs/' + run_id, headers=admin).json()['state'] == 'running'


def test_worker_executor_with_merchant_v2_can_claim(context, monkeypatch):
    client, _app, admin, device, body = prepared(context, monkeypatch)
    client.post('/api/v1/warehouse/runs', headers=admin, json=body)
    auth = claim_headers(device, **{'X-Operations-Capability': 'douyin.merchant_products',
                                    'X-Operations-Capability-Version': '2'})
    claimed = client.post('/internal/worker/v1/direct/claim', headers=auth)
    assert claimed.status_code == 200 and claimed.json()['skill_id'] == 'douyin.merchant_products'


def test_receipt_checks_product_state_and_sensitive_fields(context, monkeypatch):
    client, app, admin, device, body = prepared(context, monkeypatch)
    run_id = client.post('/api/v1/warehouse/runs', headers=admin, json=body).json()['runId']
    task, delivery = warehouse_claim(client, device)
    data = {'product_id': '1001', 'outcome': 'applied', 'before_status': 1, 'after_status': 0}
    result = {'status': 'success', 'result': {'kind': 'douyin.merchant_products', 'operation': 'online',
        'platform_shop_id': '123', 'product_id': '1001', 'data': data}}
    url = f"/internal/worker/v1/direct/{task['task_id']}/result"
    for invalid in (
            {**result, 'result': {**result['result'], 'product_id': '1002'}},
            {**result, 'result': {**result['result'], 'operation': 'offline'}},
            {**result, 'result': {**result['result'], 'platform_shop_id': '999'}},
            {**result, 'result': {**result['result'], 'kind': 'douyin.marketing'}},
            {**result, 'result': {**result['result'], 'data': {**data, 'after_status': 1}}},
            {**result, 'result': {**result['result'], 'data': {**data, 'outcome': 'already'}}},
            {**result, 'result': {**result['result'], 'data': {**data, 'cookie': 'fixture'}}},
            {**result, 'result': {**result['result'], 'data': {**data, 'summary': 'https://x.test/?token=fixture'}}},
    ):
        assert client.post(url, headers=delivery, json=invalid).status_code == 422, invalid
    first = client.post(url, headers=delivery, json=result)
    assert first.status_code == 200
    assert client.post(url, headers=delivery, json=result).json() == first.json()
    run = client.get('/api/v1/warehouse/runs/' + run_id, headers=admin).json()
    assert run['state'] == 'succeeded' and run['result'] == data and run['errorCode'] is None
    with app.state.database.sessions() as session:
        assert session.get(RpaTask, task['task_id']).state == 'done'


def test_offline_already_outcome_and_before_write_failure_release_product(context, monkeypatch):
    client, app, admin, device, body = prepared(context, monkeypatch)
    body = {**body, 'operation': 'offline'}
    run_id = client.post('/api/v1/warehouse/runs', headers=admin, json=body).json()['runId']
    task, delivery = warehouse_claim(client, device)
    failed = client.post(f"/internal/worker/v1/direct/{task['task_id']}/result", headers=delivery, json={
        'status': 'failed', 'result': {'kind': 'douyin.merchant_products'},
        'error_code': 'SESSION_INVALID', 'error_message': '登录失效'})
    assert failed.status_code == 200
    run = client.get('/api/v1/warehouse/runs/' + run_id, headers=admin).json()
    assert (run['state'], run['errorCode']) == ('failed', 'SESSION_INVALID')
    # A before-write failure releases the product for a new request.
    retry = client.post('/api/v1/warehouse/runs', headers=admin,
                        json={**body, 'requestKey': str(uuid4())})
    assert retry.status_code == 202
    with app.state.database.sessions.begin() as session:
        # Skip the per-shop pacing gap after the finished attempt.
        session.get(RpaTask, task['task_id']).finished_at -= 120
    task, delivery = warehouse_claim(client, device)
    data = {'product_id': '1001', 'outcome': 'already', 'before_status': 1, 'after_status': 1}
    assert client.post(f"/internal/worker/v1/direct/{task['task_id']}/result", headers=delivery, json={
        'status': 'success', 'result': {'kind': 'douyin.merchant_products', 'operation': 'offline',
        'platform_shop_id': '123', 'product_id': '1001', 'data': data}}).status_code == 200
    assert client.get('/api/v1/warehouse/runs/' + retry.json()['runId'],
                      headers=admin).json()['state'] == 'succeeded'


def test_uncertain_write_is_locked_until_reconciled(context, monkeypatch):
    client, _app, admin, device, body = prepared(context, monkeypatch)
    run_id = client.post('/api/v1/warehouse/runs', headers=admin, json=body).json()['runId']
    task, delivery = warehouse_claim(client, device)
    response = client.post(f"/internal/worker/v1/direct/{task['task_id']}/result", headers=delivery, json={
        'status': 'failed', 'result': {'kind': 'douyin.merchant_products'},
        'error_code': 'PLATFORM_TIMEOUT', 'error_message': '操作结果待核实'})
    assert response.status_code == 200
    run = client.get('/api/v1/warehouse/runs/' + run_id, headers=admin).json()
    assert (run['state'], run['errorCode']) == ('unknown', 'WAREHOUSE_RESULT_UNKNOWN')
    assert client.post('/api/v1/warehouse/runs', headers=admin,
        json={**body, 'requestKey': str(uuid4()), 'operation': 'offline'}).status_code == 409
    writer = client.post('/api/v1/tokens', headers=admin, json={
        'name': '只写仓库', 'permissions': ['warehouse.write']}).json()['token']
    ack_url = f'/api/v1/warehouse/runs/{run_id}/acknowledge'
    assert client.post(ack_url, headers={'Authorization': 'Bearer ' + writer},
                       json={'observedState': 'applied', 'executionStopped': True}).status_code == 403
    assert client.post(ack_url, headers=admin, json={'observedState': 'applied'}).status_code == 422
    reviewed = client.post(ack_url, headers=admin,
                           json={'observedState': 'applied', 'executionStopped': True})
    assert reviewed.status_code == 200 and reviewed.json()['state'] == 'resolved'
    assert reviewed.json()['errorCode'] == 'WAREHOUSE_RESULT_UNKNOWN'
    assert client.post(ack_url, headers=admin,
                       json={'observedState': 'applied', 'executionStopped': True}).status_code == 409
    assert client.post('/api/v1/warehouse/runs', headers=admin,
        json={**body, 'requestKey': str(uuid4())}).status_code == 202


def test_signer_failure_is_terminal_not_requeued(context, monkeypatch):
    client, app, admin, device, body = prepared(context, monkeypatch)
    run_id = client.post('/api/v1/warehouse/runs', headers=admin, json=body).json()['runId']
    task, delivery = warehouse_claim(client, device)
    assert client.post(f"/internal/worker/v1/direct/{task['task_id']}/result", headers=delivery, json={
        'status': 'failed', 'result': {'kind': 'douyin.merchant_products'},
        'error_code': 'SIGNER_UNAVAILABLE', 'error_message': '签名服务不可用'}).status_code == 200
    run = client.get('/api/v1/warehouse/runs/' + run_id, headers=admin).json()
    assert (run['state'], run['errorCode']) == ('failed', 'SIGNER_UNAVAILABLE')
    with app.state.database.sessions() as session:
        assert session.get(RpaTask, task['task_id']).state == 'done'


def test_expired_lease_becomes_unknown_and_is_not_replayed(context, monkeypatch):
    from app.rpa_queue.reconcile import tick
    client, app, admin, device, body = prepared(context, monkeypatch)
    run_id = client.post('/api/v1/warehouse/runs', headers=admin, json=body).json()['runId']
    task, delivery = warehouse_claim(client, device)
    with app.state.database.sessions.begin() as session:
        session.get(RpaTask, task['task_id']).lease_until = int(time.time()) - 1
    assert asyncio.run(tick(app)) == 1
    run = client.get('/api/v1/warehouse/runs/' + run_id, headers=admin).json()
    assert (run['state'], run['errorCode']) == ('unknown', 'WAREHOUSE_RESULT_UNKNOWN')
    auth = claim_headers(device, **{'X-Executor-Kind': 'workstation',
        'X-Workstation-Instance': str(uuid4()), 'X-Workstation-Generation': '1',
        'X-Operations-Capability': 'douyin.merchant_products', 'X-Operations-Capability-Version': '2'})
    assert client.post('/internal/worker/v1/direct/claim', headers=auth).status_code == 204
    # A late receipt from the fenced attempt still settles the run.
    data = {'product_id': '1001', 'outcome': 'applied', 'before_status': 1, 'after_status': 0}
    assert client.post(f"/internal/worker/v1/direct/{task['task_id']}/result", headers=delivery, json={
        'status': 'success', 'result': {'kind': 'douyin.merchant_products', 'operation': 'online',
        'platform_shop_id': '123', 'product_id': '1001', 'data': data}}).status_code == 200
    assert client.get('/api/v1/warehouse/runs/' + run_id, headers=admin).json()['state'] == 'succeeded'
