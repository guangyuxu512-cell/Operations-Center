from hashlib import sha256
import json
import secrets
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.main import create_app
from app.selection.models import SelectionDispatch, SelectionRun, Strategy


def setup_app(tmp_path):
    settings = Settings(database_url=f"sqlite+pysqlite:///{(tmp_path / 'ops.db').as_posix()}",
        state_dir=tmp_path, admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40),
        local_schema=True, center_origin='https://central.test', public_origin='https://operations.test')
    app = create_app(settings)
    dispatch_id, task_id, device_id, run_id, strategy_id = [str(uuid4()) for _ in range(5)]
    context = {'task_id': task_id, 'device_id': device_id, 'origin': 'https://operations.test',
               'correlation_id': dispatch_id, 'operation': 'basic', 'local_shop_id': 'shop-a',
               'platform_shop_id': '123'}

    def central(request):
        assert request.url.path.endswith('/selection-delivery-context')
        assert request.headers['authorization'] == 'Bearer synthetic-worker'
        assert request.headers['x-device-id'] == device_id
        return httpx.Response(200, json=context)

    app.state.center_transport = httpx.MockTransport(central)
    client = TestClient(app)
    client.__enter__()
    with app.state.database.sessions.begin() as session:
        session.add(Strategy(id=strategy_id, name='测试策略', name_key='测试策略', conditions={},
                             enabled=True, version=1, created_at=1, updated_at=1))
        session.flush()
        session.add(SelectionRun(id=run_id, submission_key=str(uuid4()), strategy_id=strategy_id,
                                 strategy_version=1, conditions={}, state='running', created_at=1, updated_at=1))
        session.flush()
        session.add(SelectionDispatch(id=dispatch_id, run_id=run_id, center_task_id=None, device_id=device_id,
                    local_shop_id='shop-a', platform_shop_id='123', operation='basic', request={},
                    state='creating', created_at=1, updated_at=1))
    return app, client, task_id, device_id, context


def test_worker_delivery_is_task_bound_idempotent_and_never_persists_credentials(tmp_path):
    app, client, task_id, device_id, _context = setup_app(tmp_path)
    try:
        payload = {'status': 'success', 'result': {'kind': 'douyin.compass_selection', 'operation': 'basic',
                   'platform_shop_id': '123', 'data': {'product_id': '456'}}, 'error_code': None, 'error_message': None}
        body = json.dumps(payload, separators=(',', ':')).encode()
        headers = {'Authorization': 'Bearer synthetic-worker', 'X-Device-ID': device_id}
        url = f'/internal/worker/v1/selection-results/{task_id}'
        response = client.post(url, content=body, headers=headers)
        assert response.status_code == 200
        assert response.json() == {'task_id': task_id, 'accepted': True, 'payload_sha256': sha256(body).hexdigest()}
        assert client.post(url, content=body, headers=headers).status_code == 200
        changed = json.dumps({**payload, 'result': {**payload['result'], 'data': {'product_id': '789'}}}).encode()
        assert client.post(url, content=changed, headers=headers).status_code == 409
        with app.state.database.sessions() as session:
            row = session.scalar(select(SelectionDispatch))
            assert row.center_task_id == task_id and row.state == 'success'
            assert 'synthetic-worker' not in json.dumps(row.result)
    finally:
        client.__exit__(None, None, None)


def test_worker_delivery_rejects_wrong_identity_or_sensitive_result(tmp_path):
    app, client, task_id, device_id, context = setup_app(tmp_path)
    try:
        headers = {'Authorization': 'Bearer synthetic-worker', 'X-Device-ID': device_id}
        url = f'/internal/worker/v1/selection-results/{task_id}'
        payload = {'status': 'success', 'result': {'kind': 'douyin.compass_selection', 'operation': 'basic',
                   'platform_shop_id': '123', 'data': {'cookie': 'synthetic-secret'}},
                   'error_code': None, 'error_message': None}
        assert client.post(url, json=payload, headers=headers).status_code == 422
        payload['result']['data'] = {'product_id': '456'}
        context['platform_shop_id'] = 'other-shop'
        assert client.post(url, json=payload, headers=headers).status_code == 422
        with app.state.database.sessions() as session:
            assert session.scalar(select(SelectionDispatch)).state == 'creating'
    finally:
        client.__exit__(None, None, None)


@pytest.mark.parametrize(('operation', 'code', 'message', 'expected'), [
    ('basic', 600002, '平台返回无权限', '平台返回无权限'),
    ('basic', 600002, '罗盘请求被平台拒绝', '设备选品未完成'),
    ('basic', 123, '平台返回无权限', '设备选品未完成'),
    ('rank', 600002, '平台返回无权限', '设备选品未完成'),
])
def test_only_fixed_basic_permission_signal_is_retained(tmp_path, operation, code, message, expected):
    app, client, task_id, device_id, context = setup_app(tmp_path)
    try:
        context['operation'] = operation
        with app.state.database.sessions.begin() as session:
            session.scalar(select(SelectionDispatch)).operation = operation
        payload = {'status':'failed', 'result':{'kind':'douyin.compass_selection', 'platform_code':code}}
        payload.update(error_code='PLATFORM_BUSINESS_REJECTED', error_message=message)
        headers = {'Authorization':'Bearer synthetic-worker', 'X-Device-ID':device_id}
        response = client.post(f'/internal/worker/v1/selection-results/{task_id}', json=payload, headers=headers)
        assert response.status_code == 200
        with app.state.database.sessions() as session:
            row = session.scalar(select(SelectionDispatch))
            assert row.error_code == 'PLATFORM_BUSINESS_REJECTED'
            assert row.error_message == expected
    finally:
        client.__exit__(None, None, None)
