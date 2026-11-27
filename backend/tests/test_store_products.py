import asyncio
from datetime import UTC, datetime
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
from app.store_products.models import StoreDispatch, StoreProduct, StoreProductAssignment, StoreSync
from app.store_products.orchestrator import tick
from app.store_products.schemas import PageData
from app.store_products.service import accept_page, start_sync
from app.selection.center_client import EligibleShop, MappedShop


@pytest.fixture
def context(tmp_path, monkeypatch):
    async def idle(_app):
        await asyncio.Event().wait()
    monkeypatch.setattr('app.main.store_product_dispatcher', idle)
    admin, device_id = secrets.token_urlsafe(40), str(uuid4())
    settings = Settings(database_url=f"sqlite+pysqlite:///{(tmp_path / 'ops.db').as_posix()}",
        state_dir=tmp_path, admin_token=admin, recovery_key=secrets.token_urlsafe(40), local_schema=True,
        center_origin='https://center.test', center_token='synthetic-center', public_origin='https://ops.test')
    app, tasks = create_app(settings), {}

    def center(request):
        if request.url.path == '/api/v1/devices':
            return httpx.Response(200, json={'items': [{'device_id': device_id, 'enabled': True,
                'worker_runtime': {'worker_version': '0.5.19', 'connection_status': 'online',
                                   'last_seen_at': datetime.now(UTC).isoformat()}}], 'total': 1})
        if request.url.path.endswith('/skill-capabilities'):
            return httpx.Response(200, json=[{'skill_id': 'douyin.merchant_products', 'runtime': 'python',
                                             'classification': 'business'}])
        if request.url.path.endswith('/local-shops'):
            return httpx.Response(200, json={'available': True, 'shops': [
                {'local_shop_id': 'local-a', 'platform_shop_id': '123', 'shop_name': '测试店',
                 'platform': 'douyin', 'session_status': 'valid', 'compass_session_verified': False}]})
        if request.method == 'POST' and request.url.path == '/api/v1/tasks':
            body = json.loads(request.content)
            task_id = str(uuid4())
            tasks[task_id] = body
            return httpx.Response(200, json={'task_id': task_id, 'target_device_id': device_id,
                                             'skill_id': body['skill_id']})
        if request.url.path.endswith('/selection-delivery-context'):
            task_id = request.url.path.split('/')[-2]
            if request.headers.get('x-device-id') != device_id or task_id not in tasks:
                return httpx.Response(403)
            task = tasks[task_id]
            return httpx.Response(200, json={'task_id': task_id, 'device_id': device_id,
                'origin': 'https://ops.test', 'skill_id': task['skill_id'],
                'correlation_id': task['input']['correlation_id'], 'operation': task['input']['operation'],
                'local_shop_id': 'local-a', 'platform_shop_id': '123'})
        if request.method == 'GET' and request.url.path.startswith('/api/v1/tasks/'):
            task_id = request.url.path.split('/')[-1]
            task = tasks.get(task_id)
            return httpx.Response(200, json={'status': task.get('_status', 'pending'),
                'result': task.get('_result')}) if task else httpx.Response(404)
        return httpx.Response(404)

    with TestClient(app) as client:
        app.state.center_transport = httpx.MockTransport(center)
        yield client, app, {'Authorization': f'Bearer {admin}'}, device_id, tasks


def deliver(client, device_id, task_id, state, page, total, ids, *, page_size=20, include_data=False,
            description=''):
    payload = {'status': 'success', 'error_code': None, 'error_message': None,
        'result': {'kind': 'douyin.merchant_products', 'operation': 'list', 'platform_shop_id': '123',
            'data': {'summary': '商品读取完成', 'data': {'state': state, 'page': page, 'page_size': page_size,
                'total': total, 'items': [{'product_id': str(i), 'name': f'商品{i}',
                    'image_url': 'https://images.example.test/a.jpg',
                    'product_url': f'https://fxg.jinritemai.com/item?id={i}',
                    **({'platform_data': {'product_id': str(i), 'stock_num': 10,
                         'skus': [{'sku_id': str(1000000000000000000 + i), 'price': 29.5}],
                         'description': description}}
                       if include_data else {})} for i in ids]}}}}
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()
    url = f'/internal/worker/v1/store-product-results/{task_id}'
    headers = {'Authorization': 'Bearer synthetic-worker', 'X-Device-ID': device_id}
    response = client.post(url, content=body, headers=headers)
    return response, body, url, headers


def use_upgraded_center(app):
    previous_handler = app.state.center_transport.handler

    def upgraded_center(request):
        response = previous_handler(request)
        if request.url.path == '/api/v1/devices':
            payload = response.json()
            payload['items'][0]['worker_runtime']['worker_version'] = '0.5.21'
            return httpx.Response(200, json=payload)
        if request.url.path.endswith('/skill-capabilities'):
            payload = response.json()
            payload[0]['version'] = '1.1.0'
            return httpx.Response(200, json=payload)
        return response

    app.state.center_transport = httpx.MockTransport(upgraded_center)


@pytest.mark.parametrize(('worker_version', 'skill_version', 'supported'), [
    ('0.5.20', '1.1.0', False), ('0.5.21', '1.0.0', False),
    ('0.5.21', '1.1.0', True), ('0.6.0', '2.0.0', True),
    ('', '', False),
])
def test_full_data_requires_both_worker_and_skill_versions(worker_version, skill_version, supported):
    shop = MappedShop('device', 'local', '123', 'shop', True, None, '', worker_version, skill_version)
    assert shop.full_product_data is supported


def test_full_product_fields_use_100_per_page_and_persist_for_ai(context):
    client, app, auth, device_id, tasks = context
    use_upgraded_center(app)
    with app.state.database.sessions.begin() as db:
        db.add(StoreProduct(platform_shop_id='123', product_id='999', state='on_sale',
            name='旧快照', visible=True, fetched_at=1))
    created = client.post('/api/v1/store-product-syncs', headers=auth,
        json={'deviceId': device_id, 'localShopId': 'local-a', 'platformShopId': '123'})
    assert created.status_code == 202
    sync_id = created.json()['syncId']
    pages = [('on_sale', 0, 125, list(range(1, 101))), ('on_sale', 1, 125, list(range(101, 126))),
             ('offline', 0, 0, []), ('forbidden', 0, 0, []), ('draft', 0, 0, [])]
    for index, (state, page, total, ids) in enumerate(pages):
        asyncio.run(tick(app))
        task_id = list(tasks)[-1]
        assert tasks[task_id]['input']['page_size'] == 100
        assert tasks[task_id]['input']['include_raw'] is True
        result, *_ = deliver(client, device_id, task_id, state, page, total, ids,
                              page_size=100, include_data=True)
        assert result.status_code == 200
        if index == 0:
            assert client.get('/api/v1/store-products?platformShopId=123', headers=auth).json()['items'][0]['name'] == '旧快照'
    assert client.get(f'/api/v1/store-product-syncs/{sync_id}', headers=auth).json()['state'] == 'succeeded'
    page = client.get('/api/v1/store-products?platformShopId=123&limit=200', headers=auth).json()
    assert page['total'] == 125
    assert all(row['platformData']['stock_num'] == 10 for row in page['items'])
    assert all(row['platformDataFetchedAt'] for row in page['items'])
    assert page['items'][0]['platformData']['skus'][0]['sku_id'].isdigit()
    compact = client.get('/api/v1/store-products?platformShopId=123&includeData=false', headers=auth).json()
    assert 'platformData' not in compact['items'][0]
    with app.state.database.sessions() as db:
        assert db.get(StoreProduct, ('123', '1', 'on_sale')).platform_data['stock_num'] == 10


def test_rich_page_over_one_megabyte_is_delivered_and_rejects_nested_credentials(context):
    client, app, auth, device_id, tasks = context
    use_upgraded_center(app)
    created = client.post('/api/v1/store-product-syncs', headers=auth,
        json={'deviceId': device_id, 'localShopId': 'local-a', 'platformShopId': '123'})
    assert created.status_code == 202
    asyncio.run(tick(app))
    task_id = list(tasks)[-1]
    result, raw, url, headers = deliver(client, device_id, task_id, 'on_sale', 0, 100, range(1, 101),
        page_size=100, include_data=True, description='x' * 11000)
    assert len(raw) > 1024 * 1024 and result.status_code == 200
    payload = json.loads(raw)
    payload['result']['data']['data']['items'][0]['platform_data']['skus'][0]['cookie'] = 'synthetic'
    assert client.post(url, json=payload, headers=headers).status_code == 422
    payload['result']['data']['data']['items'][0]['platform_data']['skus'][0] = {
        'sku_id': '1', 'access_token': 'synthetic'}
    assert client.post(url, json=payload, headers=headers).status_code == 422
    payload['result']['data']['data']['items'][0]['platform_data']['skus'][0] = {'sku_id': '1'}
    payload['result']['data']['data']['items'][0]['platform_data']['image'] = '//example.test/item?msToken=synthetic'
    assert client.post(url, json=payload, headers=headers).status_code == 422


def test_legacy_worker_keeps_20_item_contract_and_preserves_previous_full_data(context):
    client, app, auth, device_id, tasks = context
    with app.state.database.sessions.begin() as db:
        db.add(StoreProduct(platform_shop_id='123', product_id='1', state='on_sale', name='旧名称',
            platform_data={'stock_num': 8}, platform_data_fetched_at=123, visible=True, fetched_at=123))
    sync = client.post('/api/v1/store-product-syncs', headers=auth,
        json={'deviceId': device_id, 'localShopId': 'local-a', 'platformShopId': '123'}).json()
    for state, total, ids in [('on_sale', 1, [1]), ('offline', 0, []), ('forbidden', 0, []), ('draft', 0, [])]:
        asyncio.run(tick(app))
        task_id = list(tasks)[-1]
        assert tasks[task_id]['input']['page_size'] == 20
        assert 'include_raw' not in tasks[task_id]['input']
        assert deliver(client, device_id, task_id, state, 0, total, ids)[0].status_code == 200
    assert client.get(f"/api/v1/store-product-syncs/{sync['syncId']}", headers=auth).json()['state'] == 'succeeded'
    row = client.get('/api/v1/store-products?platformShopId=123', headers=auth).json()['items'][0]
    assert row['name'] == '商品1' and row['platformData'] == {'stock_num': 8}
    assert row['platformDataFetchedAt'] == 123 and row['fetchedAt'] > 123


def test_sync_is_complete_before_publication_and_groups_survive_state_changes(context):
    client, app, auth, device_id, tasks = context
    shops = client.get('/api/v1/store-product-shops', headers=auth).json()['shops']
    assert len(shops) == 1 and shops[0]['available'] is True  # Compass verification is not required.
    created = client.post('/api/v1/store-product-groups', headers=auth, json={'name': '厨房'})
    group_id = created.json()['groupId']
    with app.state.database.sessions.begin() as db:
        db.add(StoreProduct(platform_shop_id='123', product_id='1', state='offline', name='旧快照', visible=True, fetched_at=1))
        db.add(StoreProduct(platform_shop_id='other-shop', product_id='1', state='on_sale', name='另一家', visible=True, fetched_at=1))
        db.add(StoreProductAssignment(platform_shop_id='123', product_id='1', group_id=group_id))
    body = {'deviceId': device_id, 'localShopId': 'local-a', 'platformShopId': '123', 'requestKey': str(uuid4())}
    response = client.post('/api/v1/store-product-syncs', headers=auth, json=body)
    assert response.status_code == 202
    sync_id = response.json()['syncId']
    assert client.post('/api/v1/store-product-syncs', headers=auth, json=body).json()['syncId'] == sync_id

    pages = [('on_sale', 0, 21, list(range(1, 21))), ('on_sale', 1, 21, [21]),
             ('offline', 0, 1, [2]), ('forbidden', 0, 1, [22]), ('draft', 0, 1, [1])]
    first_receipt = None
    for index, (state, page, total, ids) in enumerate(pages):
        asyncio.run(tick(app))
        task_id = list(tasks)[-1]
        data = tasks[task_id]['input']
        assert data['state'] == state and data['page'] == page
        received, raw, url, headers = deliver(client, device_id, task_id, state, page, total, ids)
        assert received.status_code == 200 and received.json()['payload_sha256'] == sha256(raw).hexdigest()
        if index == 0:
            first_receipt = raw, url, headers
            old = client.get('/api/v1/store-products?platformShopId=123', headers=auth).json()
            assert old['total'] == 1 and old['items'][0]['name'] == '旧快照'
    assert client.post(first_receipt[1], content=first_receipt[0], headers=first_receipt[2]).status_code == 200
    assert client.get(f'/api/v1/store-product-syncs/{sync_id}', headers=auth).json()['state'] == 'succeeded'
    all_rows = client.get('/api/v1/store-products?platformShopId=123&limit=100', headers=auth).json()
    assert all_rows['total'] == 24  # The same product may exist in sale and draft simultaneously.
    same = [row for row in all_rows['items'] if row['productId'] == '1']
    assert {row['state'] for row in same} == {'on_sale', 'draft'}
    assert all(row['groupId'] == group_id and row['groupName'] == '厨房' for row in same)
    assert all(row['productUrl'] for row in all_rows['items'])
    assert client.get('/api/v1/store-products?platformShopId=123&state=warehouse', headers=auth).json()['total'] == 2
    assert client.get('/api/v1/store-products?platformShopId=other-shop', headers=auth).json()['items'][0]['name'] == '另一家'
    assert client.delete(f'/api/v1/store-product-groups/{group_id}', headers=auth).status_code == 409
    assert client.patch('/api/v1/store-products/123/1/group', headers=auth, json={'groupId': None}).status_code == 204
    assert client.delete(f'/api/v1/store-product-groups/{group_id}', headers=auth).status_code == 204


def test_unstable_pages_fail_without_replacing_the_previous_snapshot(context):
    client, app, auth, device_id, tasks = context
    with app.state.database.sessions.begin() as db:
        db.add(StoreProduct(platform_shop_id='123', product_id='999', state='on_sale', name='旧商品', visible=True, fetched_at=1))
    body = {'deviceId': device_id, 'localShopId': 'local-a', 'platformShopId': '123'}
    sync_id = client.post('/api/v1/store-product-syncs', headers=auth, json=body).json()['syncId']
    asyncio.run(tick(app))
    assert deliver(client, device_id, list(tasks)[-1], 'on_sale', 0, 21, list(range(1, 21)))[0].status_code == 200
    asyncio.run(tick(app))
    assert deliver(client, device_id, list(tasks)[-1], 'on_sale', 1, 22, [21, 22])[0].status_code == 200
    run = client.get(f'/api/v1/store-product-syncs/{sync_id}', headers=auth).json()
    assert (run['state'], run['errorCode']) == ('failed', 'PLATFORM_PAGE_CHANGED')
    rows = client.get('/api/v1/store-products?platformShopId=123', headers=auth).json()['items']
    assert len(rows) == 1 and rows[0]['productId'] == '999'


def test_new_permissions_and_candidate_group_scope_do_not_leak_store_products(context):
    client, _app, admin, _device_id, _tasks = context
    candidate_group = client.get('/api/v1/groups', headers=admin).json()['groups'][0]['groupId']
    token = client.post('/api/v1/tokens', headers=admin, json={'name': '仅候选组',
        'permissions': ['store_product.read'], 'groupIds': [candidate_group]}).json()['token']
    scoped = {'Authorization': f'Bearer {token}'}
    assert client.get('/api/v1/store-products?platformShopId=123', headers=scoped).status_code == 403
    token = client.post('/api/v1/tokens', headers=admin, json={'name': '只读店铺',
        'permissions': ['store_product.read']}).json()['token']
    reader = {'Authorization': f'Bearer {token}'}
    assert client.get('/api/v1/store-products?platformShopId=123', headers=reader).status_code == 200
    assert client.post('/api/v1/store-product-groups', headers=reader, json={'name': '无权'}).status_code == 403
    assert client.patch('/api/v1/store-products/group', headers=reader,
        json={'platformShopId': '123', 'productIds': ['1'], 'groupId': None}).status_code == 403


def test_product_page_exposes_platform_publish_time_in_both_response_modes(context):
    client, app, auth, _device_id, _tasks = context
    with app.state.database.sessions.begin() as db:
        db.add_all([
            StoreProduct(platform_shop_id='123', product_id='1', state='on_sale', name='甲', visible=True,
                         fetched_at=1, platform_data={'quality_score': 92, 'publish_time': 1784101098}),
            StoreProduct(platform_shop_id='123', product_id='2', state='draft', name='乙', visible=True,
                         fetched_at=1, platform_data={'publish_time': 0}),
            StoreProduct(platform_shop_id='123', product_id='3', state='draft', name='丙', visible=True,
                         fetched_at=1, platform_data={'publish_time': 'invalid'}),
            StoreProduct(platform_shop_id='123', product_id='4', state='draft', name='丁', visible=True,
                         fetched_at=1),
        ])
    for suffix in ('', '&includeData=false'):
        items = client.get('/api/v1/store-products?platformShopId=123' + suffix, headers=auth).json()['items']
        assert [item['publishTime'] for item in items] == [1784101098, None, None, None]
        assert items[0]['qualityScore'] == 92
        assert ('platformData' in items[0]) is (not suffix)


def test_batch_group_is_atomic_and_quality_score_is_compact(context):
    client, app, auth, _device_id, _tasks = context
    group_id = client.post('/api/v1/store-product-groups', headers=auth, json={'name': '模拟分组'}).json()['groupId']
    with app.state.database.sessions.begin() as db:
        db.add_all([
            StoreProduct(platform_shop_id='123', product_id='1', state='on_sale', name='甲', visible=True,
                         fetched_at=1, platform_data={'quality_score': 92, 'extra': 'not in compact response'}),
            StoreProduct(platform_shop_id='123', product_id='1', state='draft', name='甲草稿', visible=True, fetched_at=1),
            StoreProduct(platform_shop_id='123', product_id='2', state='on_sale', name='乙', visible=True,
                         fetched_at=1, platform_data={'quality_score': '88'}),
            StoreProduct(platform_shop_id='other', product_id='1', state='on_sale', name='另一家', visible=True, fetched_at=1),
        ])
    url = '/api/v1/store-products/group'
    body = {'platformShopId': '123', 'productIds': ['1', '2', '1'], 'groupId': group_id}
    result = client.patch(url, headers=auth, json=body)
    assert result.status_code == 200 and result.json() == {'updated': 2}
    items = client.get('/api/v1/store-products?platformShopId=123&includeData=false', headers=auth).json()['items']
    assert len(items) == 3 and all(item['groupId'] == group_id for item in items)
    assert [item['qualityScore'] for item in items if item['qualityScore'] is not None] == [92, 88]
    assert all('platformData' not in item for item in items)
    assert client.get('/api/v1/store-products?platformShopId=other', headers=auth).json()['items'][0]['groupId'] is None
    assert client.patch(url, headers=auth, json={**body, 'productIds': ['1', '999'], 'groupId': None}).status_code == 404
    assert all(item['groupId'] == group_id for item in
        client.get('/api/v1/store-products?platformShopId=123', headers=auth).json()['items'])
    assert client.patch(url, headers=auth, json={**body, 'groupId': str(uuid4())}).status_code == 404
    assert client.patch(url, headers=auth, json={**body, 'productIds': []}).status_code == 422
    assert client.patch(url, headers=auth, json={**body, 'productIds': [1]}).status_code == 422
    assert client.patch(url, headers=auth, json={**body, 'productIds': ['1'] * 1001}).status_code == 422
    assert client.patch(url, headers=auth, json={**body, 'groupId': None}).json() == {'updated': 2}
    assert client.delete(f'/api/v1/store-product-groups/{group_id}', headers=auth).status_code == 204


def test_repeating_a_submission_key_does_not_require_the_device_to_still_be_online(context):
    client, app, auth, device_id, _tasks = context
    body = {'deviceId': device_id, 'localShopId': 'local-a', 'platformShopId': '123', 'requestKey': str(uuid4())}
    first = client.post('/api/v1/store-product-syncs', headers=auth, json=body)
    assert first.status_code == 202
    app.state.center_transport = httpx.MockTransport(lambda _request: httpx.Response(503))
    repeated = client.post('/api/v1/store-product-syncs', headers=auth, json=body)
    assert repeated.status_code == 202 and repeated.json()['syncId'] == first.json()['syncId']
    assert client.post('/api/v1/store-product-syncs', headers=auth,
        json={**body, 'platformShopId': 'other'}).status_code == 409


def test_duplicate_or_mismatched_receipts_are_rejected(context):
    client, app, auth, device_id, tasks = context
    response = client.post('/api/v1/store-product-syncs', headers=auth,
                           json={'deviceId': device_id, 'localShopId': 'local-a', 'platformShopId': '123'})
    assert response.status_code == 202
    asyncio.run(tick(app))
    task_id = list(tasks)[-1]
    wrong, *_ = deliver(client, device_id, task_id, 'draft', 0, 1, [1])
    assert wrong.status_code == 422
    valid, raw, url, headers = deliver(client, device_id, task_id, 'on_sale', 0, 1, [1])
    assert valid.status_code == 200
    changed = json.loads(raw)
    changed['result']['data']['data']['items'][0]['name'] = '不同内容'
    assert client.post(url, json=changed, headers=headers).status_code == 409
    changed['result']['data']['data']['items'][0]['cookie'] = 'synthetic-secret'
    assert client.post(url, json=changed, headers=headers).status_code == 422
    assert client.post(url, content=raw, headers={**headers, 'X-Device-ID': str(uuid4())}).status_code == 403


def test_transient_failure_retries_are_bounded_and_do_not_mark_session_expired(context):
    client, app, auth, device_id, tasks = context
    sync_id = client.post('/api/v1/store-product-syncs', headers=auth,
        json={'deviceId': device_id, 'localShopId': 'local-a', 'platformShopId': '123'}).json()['syncId']
    headers = {'Authorization': 'Bearer synthetic-worker', 'X-Device-ID': device_id}
    for attempt in range(1, 4):
        if attempt > 1:
            with app.state.database.sessions.begin() as session:
                row = session.scalar(select(StoreDispatch).where(StoreDispatch.sync_id == sync_id,
                    StoreDispatch.state == 'creating'))
                row.updated_at = 0
        asyncio.run(tick(app))
        task_id = list(tasks)[-1]
        response = client.post(f'/internal/worker/v1/store-product-results/{task_id}', headers=headers,
            json={'status': 'failed', 'result': None, 'error_code': 'PLATFORM_REQUEST_FAILED',
                  'error_message': '抖店商品读取未完成'})
        assert response.status_code == 200
        state = client.get(f'/api/v1/store-product-syncs/{sync_id}', headers=auth).json()
        assert state['state'] == ('failed' if attempt == 3 else 'running')
    assert state['errorCode'] == 'PLATFORM_REQUEST_FAILED'
    with app.state.database.sessions() as session:
        rows = session.scalars(select(StoreDispatch).where(StoreDispatch.sync_id == sync_id)).all()
        assert len(rows) == 3 and {row.attempt for row in rows} == {1, 2, 3}


def test_late_result_from_lost_attempt_cannot_override_retry(context):
    client, app, auth, device_id, tasks = context
    sync_id = client.post('/api/v1/store-product-syncs', headers=auth,
        json={'deviceId': device_id, 'localShopId': 'local-a', 'platformShopId': '123'}).json()['syncId']
    asyncio.run(tick(app))
    first_task = list(tasks)[-1]
    tasks[first_task]['_status'] = 'lost'
    with app.state.database.sessions.begin() as session:
        session.scalar(select(StoreDispatch).where(StoreDispatch.sync_id == sync_id)).updated_at = 0
    asyncio.run(tick(app))
    with app.state.database.sessions.begin() as session:
        retry = session.scalar(select(StoreDispatch).where(StoreDispatch.sync_id == sync_id,
            StoreDispatch.state == 'creating'))
        assert retry.attempt == 2
        retry.updated_at = 0
    asyncio.run(tick(app))
    second_task = list(tasks)[-1]
    assert second_task != first_task
    assert deliver(client, device_id, first_task, 'on_sale', 0, 1, [111])[0].status_code == 200
    assert deliver(client, device_id, second_task, 'on_sale', 0, 1, [222])[0].status_code == 200
    with app.state.database.sessions() as session:
        from app.store_products.models import StoreObservation
        rows = session.scalars(select(StoreObservation).where(StoreObservation.sync_id == sync_id)).all()
        assert [row.product_id for row in rows] == ['222']
