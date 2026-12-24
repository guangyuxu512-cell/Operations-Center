import secrets
import asyncio
from dataclasses import replace
from uuid import uuid4

import httpx
from sqlalchemy import select

from app.rpa_queue.models import RpaTask
from app.rpa_queue import reconcile
from app.rpa_queue.service import QueueConflict, claim, current, enqueue
from app.selection.center_client import EligibleShop
from app.selection.execution import submit_creating_dispatches
from app.selection.models import SelectionDispatch
from app.store_products.models import StoreDispatch, StoreSync
from app.store_products import orchestrator as store_orchestrator
from test_foundation import context


def _prepared(context):
    client, app, _admin, settings = context
    device, dispatch = str(uuid4()), str(uuid4())
    token = secrets.token_urlsafe(40)
    app.state.settings = replace(settings, direct_rpa_enabled=True, center_origin='https://center.test')
    app.state.center_transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={'Cache-Control': 'no-store'}, json={'device_id': device, 'device_enabled': True}))
    with app.state.database.sessions.begin() as session:
        row = SelectionDispatch(id=dispatch, device_id=device, local_shop_id='local-a',
            platform_shop_id='123', operation='categories', request={'correlation_id': dispatch, 'operation': 'categories'},
            state='pending', created_at=1, updated_at=1)
        session.add(row)
        task = enqueue(session, kind='selection', dispatch_id=dispatch, device_id=device,
            local_shop_id='local-a', platform_shop_id='123', request=dict(row.request))
        row.center_task_id = task.id
    return client, app, device, token, task.id


def test_direct_selection_claim_and_receipt_are_device_bound_and_idempotent(context):
    client, app, device, token, task_id = _prepared(context)
    headers = {'Authorization': f'Bearer {token}', 'X-Device-ID': device}
    response = client.post('/internal/worker/v1/direct/claim', headers=headers)
    assert response.status_code == 200
    task = response.json()
    assert task['task_id'] == task_id and task['result_delivery'] == 'operations_direct'
    assert task['local_shops'][0]['platform_shop_id'] == '123'
    assert client.post('/internal/worker/v1/direct/claim', headers=headers).status_code == 204
    headers['X-Operations-Attempt'] = str(task['direct_attempt'])
    payload = {'status': 'success', 'result': {'kind': 'douyin.compass_selection',
        'operation': 'categories', 'platform_shop_id': '123', 'data': {'items': []}}}
    url = f'/internal/worker/v1/direct/{task_id}/result'
    assert client.post(url, headers={**headers, 'Authorization': 'Bearer ' + secrets.token_urlsafe(40)}, json=payload).status_code == 409
    first = client.post(url, headers=headers, json=payload)
    assert first.status_code == 200 and first.json()['accepted'] is True
    assert client.post(url, headers=headers, json=payload).json() == first.json()
    changed = {**payload, 'result': {**payload['result'], 'data': {'items': [1]}}}
    assert client.post(url, headers=headers, json=changed).status_code == 409
    with app.state.database.sessions() as session:
        dispatch = session.scalar(select(SelectionDispatch))
        assert dispatch.state == 'success' and dispatch.result == payload['result']
        assert session.get(RpaTask, task_id).state == 'done'


def test_signer_outage_retries_the_same_task_with_fenced_receipts(context):
    client, app, device, token, task_id = _prepared(context)
    headers = {'Authorization': f'Bearer {token}', 'X-Device-ID': device}
    first = client.post('/internal/worker/v1/direct/claim', headers=headers).json()
    assert first['direct_attempt'] == 1
    first_headers = {**headers, 'X-Operations-Attempt': '1'}
    url = f'/internal/worker/v1/direct/{task_id}/result'
    failure = {'status': 'failed', 'result': {'kind': 'douyin.compass_selection'},
               'error_code': 'SIGNER_UNAVAILABLE', 'error_message': '暂不可用'}
    ack = client.post(url, headers=first_headers, json=failure)
    assert ack.status_code == 200
    assert client.post(url, headers=first_headers, json=failure).json() == ack.json()
    assert client.post(url, headers=first_headers, json={**failure, 'error_message': 'changed'}).status_code == 409
    with app.state.database.sessions.begin() as session:
        task = session.get(RpaTask, task_id)
        assert task.state == 'pending' and task.lease_until > task.updated_at
        assert session.scalar(select(SelectionDispatch)).state == 'pending'
    assert client.post('/internal/worker/v1/direct/claim', headers=headers).status_code == 204
    with app.state.database.sessions.begin() as session:
        session.get(RpaTask, task_id).lease_until = 0
    second = client.post('/internal/worker/v1/direct/claim', headers=headers).json()
    assert second['task_id'] == task_id and second['direct_attempt'] == 2
    assert client.post(url, headers=first_headers, json=failure).json() == ack.json()
    assert client.post(url, headers={**first_headers, 'Authorization': 'Bearer ' + secrets.token_urlsafe(40)},
                       json=failure).status_code == 409
    success = {'status': 'success', 'result': {'kind': 'douyin.compass_selection',
        'operation': 'categories', 'platform_shop_id': '123', 'data': {'items': []}}}
    assert client.post(url, headers={**headers, 'X-Operations-Attempt': '2'}, json=success).status_code == 200
    assert client.post(url, headers=first_headers, json=failure).json() == ack.json()
    with app.state.database.sessions() as session:
        assert session.scalar(select(SelectionDispatch)).state == 'success'
        assert session.get(RpaTask, task_id).state == 'done'


def test_direct_claim_fails_closed_without_matching_center_device(context):
    client, app, device, token, _ = _prepared(context)
    app.state.center_transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={'Cache-Control': 'no-store'}, json={'device_id': str(uuid4()), 'device_enabled': True}))
    assert client.post('/internal/worker/v1/direct/claim',
        headers={'Authorization': f'Bearer {token}', 'X-Device-ID': device}).status_code == 403
    with app.state.database.sessions() as session:
        assert session.scalar(select(RpaTask)).state == 'pending'


def test_native_claim_is_opt_in_and_fenced_to_current_workstation_instance(context):
    client, app, device, token, task_id = _prepared(context)
    instance = str(uuid4())
    headers = {'Authorization': f'Bearer {token}', 'X-Device-ID': device,
               'X-Executor-Kind': 'workstation', 'X-Workstation-Instance': instance,
               'X-Workstation-Generation': '3'}
    url = '/internal/worker/v1/direct/claim'
    assert client.post(url, headers=headers).status_code == 204
    with app.state.database.sessions() as session:
        assert session.get(RpaTask, task_id).state == 'pending'
    app.state.settings = replace(app.state.settings, native_workstation_operations_enabled=True)
    seen = []
    def center(request):
        seen.append(request)
        assert request.url.path == '/api/v1/workstations/identity'
        assert request.url.params['instance_id'] == instance and request.url.params['generation'] == '3'
        assert request.headers['x-device-id'] == device
        return httpx.Response(200, headers={'Cache-Control': 'no-store'},
                              json={'device_id': device, 'device_enabled': True})
    app.state.center_transport = httpx.MockTransport(center)
    assert client.post(url, headers={k: v for k, v in headers.items() if k != 'X-Workstation-Generation'}).status_code == 422
    app.state.center_transport = httpx.MockTransport(lambda _request: httpx.Response(409))
    assert client.post(url, headers=headers).status_code == 409
    app.state.center_transport = httpx.MockTransport(center)
    claimed = client.post(url, headers=headers)
    assert claimed.status_code == 200 and claimed.json()['task_id'] == task_id and len(seen) == 1
    # A legacy poller cannot claim the same task during cutover.
    app.state.center_transport = httpx.MockTransport(lambda _request: httpx.Response(
        200, headers={'Cache-Control': 'no-store'}, json={'device_id': device, 'device_enabled': True}))
    assert client.post(url, headers={'Authorization': f'Bearer {token}', 'X-Device-ID': device}).status_code == 204


def test_cutover_blocks_only_target_legacy_claims_and_keeps_native_claim(context):
    client, app, device, token, task_id = _prepared(context)
    other = str(uuid4())
    with app.state.database.sessions.begin() as session:
        other_task = enqueue(session, kind='selection', dispatch_id=str(uuid4()), device_id=other,
            local_shop_id='other-local', platform_shop_id='456', request={'operation': 'categories'})
        other_task_id = other_task.id
    app.state.settings = replace(app.state.settings, native_workstation_operations_enabled=True,
                                 native_workstation_only_devices=(device,))
    app.state.center_transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={'Cache-Control': 'no-store'},
        json={'device_id': request.headers['x-device-id'], 'device_enabled': True}))
    url = '/internal/worker/v1/direct/claim'
    legacy = {'Authorization': f'Bearer {token}', 'X-Device-ID': device}
    assert client.post(url, headers=legacy).status_code == 204
    with app.state.database.sessions() as session:
        assert session.get(RpaTask, task_id).state == 'pending'
    other_headers = {**legacy, 'X-Device-ID': other}
    assert client.post(url, headers=other_headers).json()['task_id'] == other_task_id
    native = {**legacy, 'X-Executor-Kind': 'workstation', 'X-Workstation-Instance': str(uuid4()),
              'X-Workstation-Generation': '1'}
    assert client.post(url, headers=native).json()['task_id'] == task_id


def test_cutover_preserves_old_lease_and_receipt_and_can_be_rolled_back(context):
    client, app, device, token, task_id = _prepared(context)
    headers = {'Authorization': f'Bearer {token}', 'X-Device-ID': device}
    url = '/internal/worker/v1/direct/claim'
    first = client.post(url, headers=headers).json()
    app.state.settings = replace(app.state.settings, native_workstation_operations_enabled=True,
                                 native_workstation_only_devices=(device,))
    attempt = {**headers, 'X-Operations-Attempt': str(first['direct_attempt'])}
    assert client.post(f'/internal/worker/v1/direct/{task_id}/renew', headers=attempt).status_code == 200
    payload = {'status': 'success', 'result': {'kind': 'douyin.compass_selection',
        'operation': 'categories', 'platform_shop_id': '123', 'data': {'items': []}}}
    result = f'/internal/worker/v1/direct/{task_id}/result'
    first_ack = client.post(result, headers=attempt, json=payload)
    assert first_ack.status_code == 200
    assert client.post(result, headers=attempt, json=payload).json() == first_ack.json()
    with app.state.database.sessions.begin() as session:
        enqueue(session, kind='selection', dispatch_id=str(uuid4()), device_id=device,
                local_shop_id='local-b', platform_shop_id='456', request={'operation': 'categories'})
    assert client.post(url, headers=headers).status_code == 204
    app.state.settings = replace(app.state.settings, native_workstation_operations_enabled=False)
    assert client.post(url, headers=headers).status_code == 200


def test_expired_attempt_cannot_overwrite_a_new_attempt(context):
    _client, app, device, _token, task_id = _prepared(context)
    digest = 'a' * 64
    with app.state.database.sessions.begin() as session:
        first = claim(session, device, digest, now=100)
        assert first['direct_attempt'] == 1
    with app.state.database.sessions.begin() as session:
        second = claim(session, device, digest, now=281)
        assert second['direct_attempt'] == 2
        try:
            current(session, task_id, device, digest, 1, now=281, allow_expired=True)
        except QueueConflict:
            pass
        else:
            raise AssertionError('stale attempt was accepted')


def test_store_and_selection_share_one_shop_execution_slot(context):
    _client, app, device, _token, _task_id = _prepared(context)
    with app.state.database.sessions.begin() as session:
        enqueue(session, kind='store', dispatch_id=str(uuid4()), device_id=device, local_shop_id='local-a',
                platform_shop_id='123', request={'operation': 'list'})
    with app.state.database.sessions.begin() as session:
        assert claim(session, device, 'a' * 64, now=100) is not None
    with app.state.database.sessions.begin() as session:
        assert claim(session, device, 'a' * 64, now=101) is None


def test_jiancent_neither_inherits_nor_resets_live_shop_pacing(context):
    _client, app, device, _token, first_id = _prepared(context)
    sessions = app.state.database.sessions
    with sessions.begin() as session:
        first = session.get(RpaTask, first_id)
        first.state, first.finished_at = 'done', 100
        read_id = enqueue(session, kind='jiancent', dispatch_id=str(uuid4()), device_id=device,
                          local_shop_id='local-a', platform_shop_id='123', request={'operation': 'search'}).id
    with sessions.begin() as session:
        read = claim(session, device, 'a' * 64, now=101, workstation=True, jiancent_shop=('local-a', '123'))
        assert read['task_id'] == read_id
        task = session.get(RpaTask, read_id)
        task.state, task.finished_at = 'done', 102
        store = enqueue(session, kind='store', dispatch_id=str(uuid4()), device_id=device,
                        local_shop_id='local-a', platform_shop_id='123', request={'operation': 'list'}).id
    with sessions.begin() as session:
        assert claim(session, device, 'a' * 64, now=103) is None
        # Even if the read took nearly a minute, only the original selection clock matters.
        session.get(RpaTask, read_id).finished_at = 159
        assert claim(session, device, 'a' * 64, now=160)['task_id'] == store


def test_busy_shop_backlog_does_not_block_another_shop(context):
    _client, app, device, _token, first_id = _prepared(context)
    with app.state.database.sessions.begin() as session:
        session.get(RpaTask, first_id).created_at = 1
        for _ in range(50):
            queued = enqueue(session, kind='store', dispatch_id=str(uuid4()), device_id=device,
                             local_shop_id='local-a', platform_shop_id='123', request={'operation': 'list'})
            queued.created_at = 2
        other = enqueue(session, kind='store', dispatch_id=str(uuid4()), device_id=device,
                        local_shop_id='local-b', platform_shop_id='456', request={'operation': 'list'})
        other.created_at = 3
        other_id = other.id
    with app.state.database.sessions.begin() as session:
        assert claim(session, device, 'a' * 64, now=100) is not None
    with app.state.database.sessions.begin() as session:
        assert claim(session, device, 'a' * 64, now=101)['task_id'] == other_id


def test_legacy_inflight_does_not_send_new_store_work_to_center(context, monkeypatch):
    _client, app, device, _token, _task_id = _prepared(context)
    class Center:
        def __init__(self, *_args, **_kwargs):
            pass
        async def submit(self, *_args, **_kwargs):
            raise AssertionError('new work must not use center after direct cutover')
        async def task(self, _task_id):
            return {'status': 'running'}
    monkeypatch.setattr(store_orchestrator, 'CenterClient', Center)
    with app.state.database.sessions.begin() as session:
        for index in range(22):
            sync_id = str(uuid4())
            session.add(StoreSync(id=sync_id, request_key=str(uuid4()), device_id=device,
                local_shop_id=f'local-{index}', platform_shop_id=f'shop-{index}',
                state='running', execution_owner='legacy' if index == 0 else 'direct',
                created_at=1, updated_at=1))
            session.flush()
            session.add(StoreDispatch(id=str(uuid4()), sync_id=sync_id, product_state='on_sale',
                page=0, attempt=1, state='pending' if index == 0 else 'creating',
                center_task_id=str(uuid4()) if index == 0 else None, created_at=index, updated_at=1))
    asyncio.run(store_orchestrator.tick(app))
    asyncio.run(store_orchestrator.tick(app))
    with app.state.database.sessions() as session:
        assert len(session.scalars(select(RpaTask).where(RpaTask.kind == 'store')).all()) == 21
        assert not session.scalars(select(StoreDispatch).where(StoreDispatch.state == 'creating')).all()


def test_uncertain_old_selection_submission_keeps_its_original_route(context):
    _client, app, device, _token, _task_id = _prepared(context)
    submitted = []
    class Center:
        async def submit(self, shop, params):
            submitted.append(params['correlation_id'])
            return {'task_id': str(uuid4()), 'target_device_id': shop.device_id,
                    'skill_id': 'douyin.compass_selection'}
    old_id, new_id = str(uuid4()), str(uuid4())
    with app.state.database.sessions.begin() as session:
        for identifier, owner, shop in [(old_id, 'legacy', 'old'), (new_id, 'direct', 'new')]:
            session.add(SelectionDispatch(id=identifier, device_id=device, local_shop_id=shop,
                platform_shop_id=shop, operation='categories', execution_owner=owner,
                request={'correlation_id': identifier, 'operation': 'categories'},
                state='creating', created_at=1, updated_at=1))
    asyncio.run(submit_creating_dispatches(app, Center()))
    with app.state.database.sessions() as session:
        assert submitted == [old_id]
        assert session.get(SelectionDispatch, old_id).state == 'pending'
        assert session.get(SelectionDispatch, new_id).state == 'pending'
        assert session.scalar(select(RpaTask).where(RpaTask.dispatch_id == old_id)) is None
        assert session.scalar(select(RpaTask).where(RpaTask.dispatch_id == new_id)) is not None


def test_uncertain_old_store_sync_keeps_its_original_route(context, monkeypatch):
    _client, app, device, _token, _task_id = _prepared(context)
    submitted = []
    class Center:
        def __init__(self, *_args, **_kwargs):
            pass
        async def submit(self, shop, params, *, skill_id):
            submitted.append(params['correlation_id'])
            return {'task_id': str(uuid4()), 'target_device_id': shop.device_id, 'skill_id': skill_id}
        async def task(self, _task_id):
            return {'status': 'running'}
    monkeypatch.setattr(store_orchestrator, 'CenterClient', Center)
    old_id, new_id = str(uuid4()), str(uuid4())
    with app.state.database.sessions.begin() as session:
        for identifier, owner, shop in [(old_id, 'legacy', 'old'), (new_id, 'direct', 'new')]:
            sync_id = str(uuid4())
            session.add(StoreSync(id=sync_id, request_key=str(uuid4()), device_id=device,
                local_shop_id=shop, platform_shop_id=shop, execution_owner=owner,
                state='running', created_at=1, updated_at=1))
            session.flush()
            session.add(StoreDispatch(id=identifier, sync_id=sync_id, product_state='on_sale',
                page=0, attempt=1, state='creating', created_at=1, updated_at=1))
    asyncio.run(store_orchestrator.tick(app))
    with app.state.database.sessions() as session:
        assert submitted == [old_id]
        assert session.get(StoreDispatch, old_id).state == 'pending'
        assert session.get(StoreDispatch, new_id).state == 'pending'
        assert session.scalar(select(RpaTask).where(RpaTask.dispatch_id == old_id)) is None
        assert session.scalar(select(RpaTask).where(RpaTask.dispatch_id == new_id)) is not None


def test_store_failure_replay_creates_only_one_retry(context):
    client, app, device, token, _ = _prepared(context)
    sync_id, dispatch_id = str(uuid4()), str(uuid4())
    with app.state.database.sessions.begin() as session:
        session.add(StoreSync(id=sync_id, request_key=str(uuid4()), device_id=device, local_shop_id='local-b',
            platform_shop_id='456', state='running', created_at=1, updated_at=1))
        session.flush()
        row = StoreDispatch(id=dispatch_id, sync_id=sync_id, product_state='on_sale', page=0,
                            attempt=1, state='pending', created_at=1, updated_at=1)
        session.add(row)
        task = enqueue(session, kind='store', dispatch_id=dispatch_id, device_id=device, local_shop_id='local-b',
            platform_shop_id='456', request={'operation': 'list', 'state': 'on_sale', 'page': 0, 'page_size': 20,
                'sync_id': sync_id, 'correlation_id': dispatch_id}, pace_scope=f'store:{sync_id}', page_key=0)
        row.center_task_id = task.id
        store_task_id = task.id
    headers = {'Authorization': f'Bearer {token}', 'X-Device-ID': device}
    first = client.post('/internal/worker/v1/direct/claim', headers=headers).json()
    second = client.post('/internal/worker/v1/direct/claim', headers=headers).json()
    selected = first if first['task_id'] == store_task_id else second
    headers['X-Operations-Attempt'] = str(selected['direct_attempt'])
    body = {'status': 'failed', 'result': None, 'error_code': 'PLATFORM_REQUEST_FAILED', 'error_message': 'failed'}
    url = f'/internal/worker/v1/direct/{store_task_id}/result'
    assert client.post(url, headers=headers, json=body).status_code == 200
    assert client.post(url, headers=headers, json=body).status_code == 200
    with app.state.database.sessions() as session:
        rows = session.scalars(select(StoreDispatch).where(StoreDispatch.sync_id == sync_id)).all()
        assert sorted(row.state for row in rows) == ['creating', 'failed']


def test_unclaimed_work_moves_only_to_same_store_on_an_eligible_device(context, monkeypatch):
    _client, app, _device, _token, task_id = _prepared(context)
    other = str(uuid4())
    class Center:
        def __init__(self, *_args, **_kwargs):
            pass
        async def available_shops(self):
            return [EligibleShop(other, 'local-new', '123', ''), EligibleShop(str(uuid4()), 'other', '456', '')]
    monkeypatch.setattr(reconcile, 'CenterClient', Center)
    with app.state.database.sessions.begin() as session:
        session.get(RpaTask, task_id).updated_at = 1
    assert asyncio.run(reconcile.tick(app, now=100)) == 1
    with app.state.database.sessions() as session:
        task = session.get(RpaTask, task_id)
        dispatch = session.scalar(select(SelectionDispatch))
        assert (task.device_id, task.local_shop_id, task.platform_shop_id) == (other, 'local-new', '123')
        assert (dispatch.device_id, dispatch.local_shop_id) == (other, 'local-new')
