"""Restart, cooldown and receipt fencing through the actual direct API."""
from concurrent.futures import ThreadPoolExecutor
import secrets
from threading import Barrier
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.main import create_app
from app.rpa_queue.models import RpaTask
from app.rpa_queue.service import expire_write_leases
from test_foundation import context
from test_sourcing_postgres import sourcing_database_url
from test_marketing_gift_create import auth, prepared as marketing
from test_warehouse_api import prepared as warehouse


DIRECT = '/internal/worker/v1/direct'
UNKNOWN = {'status': 'failed', 'error_code': 'PLATFORM_TIMEOUT', 'error_message': '待核实'}


def start(context, monkeypatch, *, kind='warehouse', changes=None):
    client, app, admin, device, body = (warehouse if kind == 'warehouse' else marketing)(context, monkeypatch)
    if changes is not None:
        body = {**{k: body[k] for k in ('deviceId', 'requestKey', 'localShopId', 'platformShopId')}, **changes}
    clock = [int(time.time())]
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    url = f'/api/v1/{kind}/runs'
    created = client.post(url, headers=admin, json=body)
    assert created.status_code == 202
    headers = auth(device)
    if kind == 'warehouse':
        headers.update({'X-Operations-Capability': 'douyin.merchant_products', 'X-Operations-Capability-Version': '2'})
    task = claim(client, headers)
    assert task['input']['operation'] == body['operation']
    return client, app, admin, headers, body, url + '/' + created.json()['runId'], clock, task


def claim(client, headers):
    response = client.post(DIRECT + '/claim', headers=headers)
    assert response.status_code == 200
    return response.json()


def deliver(client, headers, task, message):
    return client.post(f"{DIRECT}/{task['task_id']}/result", json=message,
        headers={**headers, 'X-Operations-Attempt': str(task['direct_attempt'])})


def wh_result(task, status=0):
    return {'status': 'success', 'result': {'kind': task['skill_id'], 'operation': 'verify',
        'platform_shop_id': '123', 'product_id': '1001',
        'data': {'correlation_id': task['input']['correlation_id'], 'status': status}}}


def test_crash_then_read_loss_keeps_one_check_and_unlocks_only_after_matching_target(context, monkeypatch):
    client, app, admin, headers, body, url, clock, original = start(context, monkeypatch)
    clock[0] += 181
    with app.state.database.sessions.begin() as session:
        assert expire_write_leases(session, now=clock[0]) == 1
    assert client.get(url, headers=admin).json()['state'] == 'unknown'
    assert client.post(DIRECT + '/claim', headers=headers).status_code == 204
    # Lose all connections to the database. No in-memory scheduling state survives.
    app.state.database.engine.dispose()
    clock[0] += 60
    legacy = {k: v for k, v in headers.items() if k not in (
        'X-Executor-Kind', 'X-Workstation-Instance', 'X-Workstation-Generation')}
    assert client.post(DIRECT + '/claim', headers=legacy).status_code == 204
    headers['X-Workstation-Instance'] = str(uuid4())
    first = claim(client, headers)
    assert first['task_id'] != original['task_id']
    assert first['input'] == {**original['input'], 'operation': 'verify'}
    assert client.post(DIRECT + '/claim', headers=headers).status_code == 204
    assert deliver(client, headers, first, wh_result(first, 1)).status_code == 200
    assert client.get(url, headers=admin).json()['state'] == 'unknown'
    new = {**body, 'requestKey': str(uuid4()), 'operation': 'offline'}
    assert client.post('/api/v1/warehouse/runs', headers=admin, json=new).status_code == 409
    clock[0] += 119
    assert client.post(DIRECT + '/claim', headers=headers).status_code == 204
    clock[0] += 1
    second = claim(client, headers)
    assert second['task_id'] == first['task_id'] and second['direct_attempt'] == 2
    assert deliver(client, headers, first, wh_result(first, 1)).status_code == 200
    assert deliver(client, headers, first, wh_result(first)).status_code == 409
    # Expire the recheck itself. Even a late matching read may not clear the lock.
    clock[0] += 181
    assert deliver(client, headers, second, wh_result(second)).status_code == 200
    assert client.get(url, headers=admin).json()['state'] == 'unknown'
    clock[0] += 300
    third = claim(client, headers)
    assert third['direct_attempt'] == 3 and third['input']['operation'] == 'verify'
    assert deliver(client, headers, third, wh_result(third)).status_code == 200
    assert deliver(client, headers, third, wh_result(third)).status_code == 200
    run = client.get(url, headers=admin).json()
    assert run['state'] == 'resolved' and run['result']['actor'] == 'workstation-verification'
    assert client.post('/api/v1/warehouse/runs', headers=admin, json=new).status_code == 202
    assert deliver(client, headers, original, UNKNOWN).status_code == 200
    assert client.get(url, headers=admin).json() == run
    assert client.post('/api/v1/warehouse/runs', headers=admin, json=body).json() == run
    with app.state.database.sessions() as session:
        assert session.get(RpaTask, original['task_id']).attempt == 1
        assert len(session.scalars(select(RpaTask)).all()) == 3


@pytest.mark.parametrize('wrong', ['shop', 'product', 'correlation', 'bool', 'signer'])
def test_wrong_or_unavailable_read_keeps_lock_and_manual_close_wins(context, monkeypatch, wrong):
    client, _, admin, headers, body, url, clock, original = start(context, monkeypatch)
    assert deliver(client, headers, original, UNKNOWN).status_code == 200
    clock[0] += 60
    check = claim(client, headers)
    msg = wh_result(check)
    if wrong == 'shop':
        msg['result']['platform_shop_id'] = '124'
    elif wrong == 'product':
        msg['result']['product_id'] = '1002'
    elif wrong == 'correlation':
        msg['result']['data']['correlation_id'] = str(uuid4())
    elif wrong == 'bool':
        msg['result']['data']['status'] = False
    else:
        msg = {**UNKNOWN, 'error_code': 'SIGNER_UNAVAILABLE'}
    assert deliver(client, headers, check, msg).status_code == 200
    assert client.get(url, headers=admin).json()['state'] == 'unknown'
    clock[0] += 120
    retry = claim(client, headers)
    assert retry['input']['operation'] == 'verify'
    manual = client.post(url + '/acknowledge', headers=admin,
                         json={'executionStopped': True, 'observedState': 'other'}).json()
    assert manual['state'] == 'resolved'
    assert deliver(client, headers, retry, wh_result(retry)).status_code == 200
    assert client.get(url, headers=admin).json() == manual
    clock[0] += 3600
    assert client.post(DIRECT + '/claim', headers=headers).status_code == 204


def test_gift_recheck_uses_recorded_id_and_all_amounts(context, monkeypatch):
    client, _, admin, headers, _, url, clock, original = start(context, monkeypatch, kind='marketing')
    attempted = clock[0]
    clock[0] += 5
    msg = {'status': 'failed', 'error_code': 'MARKETING_RESULT_UNKNOWN',
           'error_message': '活动 9001 的提交结果待核实，不重复提交'}
    assert deliver(client, headers, original, msg).status_code == 200
    assert client.get(url, headers=admin).json()['activityId'] == '9001'
    clock[0] += 60
    assert client.post(DIRECT + '/claim', headers=auth(headers['X-Device-ID'], '2')).status_code == 204
    for failure in ('activity', 'amount', 'time', None):
        check = claim(client, headers)
        req = check['input']
        assert req['operation'] == 'verify' and req['check_operation'] == 'create'
        assert req['activity_id'] == '9001' and (req['claimed_at'], req['stopped_at']) == (attempted, attempted + 5)
        begin = attempted - 10 if failure == 'time' else attempted
        data = {'correlation_id': req['correlation_id'], 'check_operation': 'create',
                'activity_id': '9002' if failure == 'activity' else '9001', 'promotion_type': 'newcomer_gift',
                'title': '新人礼金', 'gift_products': req['gift_products'], 'renew_switch_on': False,
                'start_time': begin, 'end_time': begin + 90 * 86400}
        if failure == 'amount':
            data['gift_products'][0]['amount_yuan'] = True
        result = {'kind': 'douyin.marketing', 'operation': 'verify', 'platform_shop_id': '123', 'data': data}
        assert deliver(client, headers, check, {'status': 'success', 'result': result}).status_code == 200
        assert client.get(url, headers=admin).json()['state'] == ('unknown' if failure else 'resolved')
        clock[0] += 3600
    assert client.post(DIRECT + '/claim', headers=headers).status_code == 204


def test_late_original_and_preserved_digest_race(context, monkeypatch):
    client, app, admin, headers, _, url, clock, original = start(
        context, monkeypatch, kind='marketing', changes={'operation': 'add', 'activityId': '456',
        'discount': '4.5', 'productIds': ['1001']})
    clock[0] += 181
    with app.state.database.sessions.begin() as session:
        expire_write_leases(session, now=clock[0])
    clock[0] += 60
    check = claim(client, headers)
    digest = 'a' * 64
    msg = {'status': 'failed', 'error_code': 'MARKETING_RESULT_UNKNOWN',
           'error_message': f'活动 456 的提交结果待核实，不重复提交 [v1:{digest}]'}
    assert deliver(client, headers, original, msg).status_code == 200
    evidence = {'correlation_id': check['input']['correlation_id'], 'activity_id': '456',
                'promotion_type': 'full_discount', 'check_operation': 'add', 'product_ids': ['1001'],
                'discount_tenths': 45}
    result = {'status': 'success', 'result': {'kind': check['skill_id'], 'operation': 'verify',
              'platform_shop_id': '123', 'data': evidence}}
    assert deliver(client, headers, check, result).status_code == 200
    assert client.get(url, headers=admin).json()['state'] == 'unknown'
    clock[0] += 120
    retry = claim(client, headers)
    assert retry['input']['preserved_sha256'] == digest
    evidence['preserved_sha256'] = digest
    assert deliver(client, headers, retry, result).status_code == 200
    assert client.get(url, headers=admin).json()['state'] == 'resolved'


def test_new_work_has_priority_and_legacy_package_cannot_release(context, monkeypatch):
    client, _, admin, headers, body, url, clock, original = start(context, monkeypatch)
    assert deliver(client, headers, original, UNKNOWN).status_code == 200
    clock[0] += 61
    assert client.post('/api/v1/warehouse/runs', headers=admin, json={
        **body, 'requestKey': str(uuid4()), 'productId': '1002'}).status_code == 202
    fresh = claim(client, headers)
    assert fresh['input']['product_id'] == '1002'
    assert deliver(client, headers, fresh, {**UNKNOWN, 'error_code': 'SESSION_INVALID'}).status_code == 200
    clock[0] += 60
    check = claim(client, headers)
    assert check['input']['operation'] == 'verify'
    assert deliver(client, headers, check, {**UNKNOWN, 'error_code': 'SKILL_INPUT_INVALID'}).status_code == 200
    assert client.get(url, headers=admin).json()['state'] == 'unknown'
    clock[0] += 120
    again = claim(client, headers)
    assert again['input'] == check['input'] and again['direct_attempt'] == 2


def test_concurrent_recheck_claims_and_duplicate_receipts(tmp_path, sourcing_database_url, monkeypatch):
    settings = Settings(database_url=sourcing_database_url, state_dir=tmp_path,
                        admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40))
    app = create_app(settings)
    with TestClient(app) as client:
        admin = {'Authorization': 'Bearer ' + settings.admin_token}
        _, _, _, headers, _, url, clock, original = start((client, app, admin, settings), monkeypatch)

        def concurrent(call):
            barrier = Barrier(4)

            def send(_):
                barrier.wait(timeout=10)
                return call()

            with ThreadPoolExecutor(max_workers=4) as pool:
                return list(pool.map(send, range(4)))

        assert all(r.status_code == 200 for r in concurrent(lambda: deliver(client, headers, original, UNKNOWN)))
        clock[0] += 60
        responses = concurrent(lambda: client.post(DIRECT + '/claim', headers=headers))
        assert sorted(r.status_code for r in responses) == [200, 204, 204, 204]
        only = next(r.json() for r in responses if r.status_code == 200)
        assert only['input']['operation'] == 'verify'
        assert all(r.status_code == 200 for r in concurrent(lambda: deliver(client, headers, only, wh_result(only))))
        assert client.get(url, headers=admin).json()['state'] == 'resolved'
        with app.state.database.sessions() as session:
            assert len(session.scalars(select(RpaTask)).all()) == 2
