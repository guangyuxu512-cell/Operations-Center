"""Operations HTTP, permission, concurrency and single-attempt product writes."""
import asyncio
from dataclasses import replace
from pathlib import Path
import secrets
import time
from uuid import uuid4

from alembic import command
from alembic.config import Config
import httpx
import pytest
from sqlalchemy import create_engine, select, text

from app.rpa_queue.models import RpaTask
from app.rpa_queue.reconcile import tick
from app.selection.center_client import CenterClient, MappedShop
from app.store_products.models import StoreProduct
from test_foundation import context, groups


API = '/api/v1/store-product-actions'
DIRECT = '/internal/worker/v1/direct'
PRODUCT = '3857148253653041799'
HEADER = 'X-Store-Product-Capability-Version'


@pytest.fixture
def setup(context, monkeypatch):
    client, app, admin, settings = context
    device = str(uuid4())
    app.state.settings = replace(settings, direct_rpa_enabled=True, native_workstation_operations_enabled=True,
        center_origin='https://center.test', center_token='synthetic', public_origin='https://ops.test')
    shops = [MappedShop(device, 'shop-A', '123', '测试店', True, None,
                        skill_version='2.0.0', executor_kind='workstation', workstation_version='0.6.0-dev.120')]
    async def mapped(_self, **options):
        assert options['skill_id'] == 'douyin.merchant_products'
        return shops
    monkeypatch.setattr(CenterClient, 'mapped_shops', mapped)
    app.state.center_transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={'Cache-Control': 'no-store'}, json={'device_id': device, 'device_enabled': True}))
    with app.state.database.sessions.begin() as db:
        for product, state in [(PRODUCT, 'offline'), ('19', 'on_sale'), ('21', 'draft'), ('25', 'forbidden')]:
            db.add(StoreProduct(platform_shop_id='123', product_id=product, name='测试', state=state,
                                fetched_at=int(time.time()), visible=True))
    body = {'requestKey': str(uuid4()), 'deviceId': device, 'localShopId': 'shop-A',
            'platformShopId': '123', 'operation': 'relist', 'productId': PRODUCT}
    auth = {'Authorization': 'Bearer ' + secrets.token_urlsafe(40), 'X-Device-ID': device,
            'X-Executor-Kind': 'workstation', 'X-Workstation-Instance': str(uuid4()),
            'X-Workstation-Generation': '1', HEADER: '2'}
    return client, app, admin, body, auth, shops


def test_read_only_scopes_and_old_skills_cannot_write(setup):
    c, _, admin, body, _, shops = setup
    def issue(perms, **scope):
        response = c.post('/api/v1/tokens', headers=admin, json={'name': '测试', 'permissions': perms, **scope})
        assert response.status_code == 201
        return {'Authorization': 'Bearer ' + response.json()['token']}
    read = ['store_product.read']
    for actor in [issue(read + ['marketing.write', 'store_product.sync', 'store_product.group']),
                  issue(read + ['store_product.relist'], groupIds=[groups(c, admin)['sourcing']])]:
        assert c.post(API, headers=actor, json=body).status_code == 403
    allowed = issue(read + ['store_product.relist'])
    assert c.post(API, headers=allowed, json={**body, 'operation':'delete', 'confirmDeleteId': PRODUCT}).status_code == 403
    assert c.post(API, headers=allowed, json={**body, 'operation':'delist', 'productId':'19'}).status_code == 403
    for changes in [{'localShopId':'other'}, {'deviceId':str(uuid4())}, {'platformShopId':'456'}]:
        assert c.post(API, headers=allowed, json={**body, **changes}).status_code == 409
    current = shops[0]
    for changes in [{'executor_kind':'worker'}, {'skill_version':'1.1.0'}, {'skill_version':'3.0.0'},
                    {'workstation_version':'0.6.0-dev.119'}, {'available':False}]:
        shops[0] = replace(current, **changes)
        assert c.post(API, headers=allowed, json=body).status_code == 409
    shops[0] = current
    assert c.post(API, headers=allowed, json=body).status_code == 202


def test_only_explicit_offline_products_and_safe_deletion(setup):
    c, _, admin, body, _, _ = setup
    page = c.get('/api/v1/store-products?platformShopId=123&state=offline', headers=admin).json()
    assert page['total'] == 1 and page['items'][0]['productId'] == PRODUCT
    for product in ['19','21','25','99']:
        assert c.post(API, headers=admin, json={**body, 'productId':product}).status_code == 409
        assert c.post(API, headers=admin, json={**body, 'productId':product, 'operation':'delete',
                                                'confirmDeleteId':product}).status_code == 409
    for changes in [{'operation':'delete'}, {'operation':'delete', 'confirmDeleteId':'19'},
                    {'operation':'delete', 'confirmDeleteId':PRODUCT, 'deleteForever':True},
                    {'confirmDeleteId':PRODUCT}, {'productId':int(PRODUCT)}, {'productIds':[PRODUCT]}]:
        assert c.post(API, headers=admin, json={**body, **changes}).status_code == 422


@pytest.mark.parametrize('op,pid,old,new', [('relist', PRODUCT, 'offline', 'on_sale'),
    ('delist', '19', 'on_sale', 'offline'), ('delete', PRODUCT, 'offline', 'deleted')])
def test_action_http_and_readback(setup, op, pid, old, new):
    c, app, admin, body, auth, _ = setup
    body.update(operation=op, productId=pid)
    if op == 'delete':
        body['confirmDeleteId'] = pid
    first = c.post(API, headers=admin, json=body)
    assert first.status_code == 202
    item = API + '/' + first.json()['actionId']
    assert c.post(API, headers=admin, json=body).json() == first.json()
    assert c.post(API, headers=admin, json={**body, 'localShopId':'other'}).status_code == 409
    assert c.post(API, headers=admin, json={**body, 'requestKey':str(uuid4())}).status_code == 409
    legacy = {k:v for k,v in auth.items() if k != HEADER}
    assert c.post(DIRECT+'/claim', headers=legacy).status_code == 204
    assert c.post(DIRECT+'/claim', headers={**legacy, 'X-Operations-Capability':'douyin.marketing',
                                            'X-Operations-Capability-Version':'3'}).status_code == 204
    claimed = c.post(DIRECT+'/claim', headers=auth)
    assert claimed.headers[HEADER] == '2'
    task = claimed.json()
    assert task['skill_id'] == 'douyin.merchant_products' and task['input']['product_id'] == pid
    assert task['input'].get('confirm_delete_id') == (pid if op == 'delete' else None)
    assert c.post(DIRECT+'/claim', headers=auth).status_code == 204
    assert c.get(item, headers=admin).json()['state'] == 'running'
    url = DIRECT + '/' + task['task_id'] + '/result'
    auth['X-Operations-Attempt'] = '1'
    result = {'kind':task['skill_id'], 'platform_shop_id':'123', 'operation':op,
              'data':{'product_id':pid, 'before':old, 'after':new}}
    for mismatch in [{'platform_shop_id':'456'}, {'data':{**result['data'], 'product_id':'77'}},
                     {'data':{**result['data'], 'after':old}}]:
        assert c.post(url, headers=auth, json={'status':'success', 'result':{**result, **mismatch}}).status_code == 422
    for _ in range(2):
        assert c.post(url, headers=auth, json={'status':'success', 'result':result}).status_code == 200
    assert c.get(item, headers=admin).json()['state'] == 'succeeded'
    with app.state.database.sessions() as db:
        assert db.scalar(select(RpaTask)).attempt == 1
        assert len(db.scalars(select(StoreProduct)).all()) == 4


@pytest.mark.parametrize('outcome', ['timeout','unknown','signer','preflight'])
def test_missing_receipts_never_retry_and_keep_lock(setup, outcome):
    c, app, admin, body, auth, _ = setup
    item = API + '/' + c.post(API, headers=admin, json=body).json()['actionId']
    task = c.post(DIRECT+'/claim', headers=auth).json()
    url = DIRECT + '/' + task['task_id'] + '/result'
    auth['X-Operations-Attempt'] = '1'
    if outcome == 'timeout':
        assert asyncio.run(tick(app, now=int(time.time()) + 300)) == 1
    else:
        code = {'signer':'SIGNER_UNAVAILABLE', 'preflight':'PRODUCT_STATE_MISMATCH',
                'unknown':'PRODUCT_ACTION_UNKNOWN'}[outcome]
        assert c.post(url, headers=auth, json={'status':'failed', 'error_code':code,
                                                'error_message':'测试'}).status_code == 200
    state = c.get(item, headers=admin).json()['state']
    if outcome == 'preflight':
        assert state == 'failed'
        return
    assert state == 'unknown'
    assert c.post(DIRECT+'/claim', headers=auth).status_code == 204
    body['requestKey'] = str(uuid4())
    assert c.post(API, headers=admin, json=body).status_code == 409
    if outcome == 'timeout':
        result = {'kind':task['skill_id'], 'platform_shop_id':'123', 'operation':'relist',
                  'data':{'product_id':PRODUCT, 'before':'offline', 'after':'on_sale'}}
        assert c.post(url, headers=auth, json={'status':'success', 'result':result}).status_code == 200
        assert c.get(item, headers=admin).json()['state'] == 'succeeded'
    else:
        ack = {'executionStopped': True, 'observedState':'not_applied'}
        assert c.post(item+'/acknowledge', headers=admin, json=ack).json()['state'] == 'resolved'
        assert c.post(API, headers=admin, json=body).status_code == 202


def test_stale_unclaimed_write_never_fires_after_device_returns(setup):
    c, app, admin, body, auth, _ = setup
    item = c.post(API, headers=admin, json=body).json()['actionId']
    assert asyncio.run(tick(app, now=int(time.time()) + 1801)) == 1
    assert c.post(DIRECT+'/claim', headers=auth).status_code == 204
    view = c.get(API+'/'+item, headers=admin).json()
    assert (view['state'], view['errorCode']) == ('failed', 'PRODUCT_QUEUE_EXPIRED')


def test_batch_validates_the_whole_set_then_reports_items_individually(setup, monkeypatch):
    c, app, admin, body, auth, _ = setup
    second = '3857148253653041798'
    with app.state.database.sessions.begin() as db:
        db.add(StoreProduct(platform_shop_id='123', product_id=second, name='另一件', state='offline',
                            visible=True, fetched_at=int(time.time())))
    body.pop('productId')
    body['productIds'] = [PRODUCT, second]
    for wrong, status in [({'productIds':[PRODUCT, '25']}, 409), ({'productIds':[PRODUCT, PRODUCT]}, 422),
                          ({'operation':'delete'}, 422), ({'productIds':[PRODUCT]}, 422)]:
        assert c.post(API, headers=admin, json={**body, **wrong}).status_code == status
    assert c.post(DIRECT+'/claim', headers=auth).status_code == 204
    first = c.post(API, headers=admin, json=body)
    assert first.status_code == 202
    assert c.post(API, headers=admin, json=body).json() == first.json()
    assert c.post(API, headers=admin, json={**body, 'productIds':[second, PRODUCT]}).status_code == 409
    items = {row['productId']:row['actionId'] for row in first.json()['items']}
    assert list(items) == [PRODUCT, second]
    monkeypatch.setattr('app.rpa_queue.service._gap', lambda *_: 0)
    for _ in range(2):
        task = c.post(DIRECT+'/claim', headers=auth).json()
        pid = task['input']['product_id']
        assert items[pid] == task['input']['correlation_id']
        assert c.post(DIRECT+'/claim', headers=auth).status_code == 204
        result = {'kind':task['skill_id'], 'platform_shop_id':'123', 'operation':'relist',
                  'data':{'product_id':pid, 'before':'offline', 'after':'on_sale'}}
        terminal = ({'status':'success', 'result':result} if pid == PRODUCT else
                    {'status':'failed', 'error_code':'PRODUCT_ACTION_UNKNOWN', 'error_message':'核对'})
        assert c.post(DIRECT+'/'+task['task_id']+'/result', headers={**auth, 'X-Operations-Attempt':'1'},
                      json=terminal).status_code == 200
    assert c.post(DIRECT+'/claim', headers=auth).status_code == 204
    assert [r['state'] for r in c.post(API, headers=admin, json=body).json()['items']] == ['succeeded', 'unknown']


def test_upgrade_preserves_previous_queue_and_guards_history(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'products.sqlite').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    cfg = Config(str(root / 'alembic.ini'))
    cfg.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(cfg, '0033_single_discount')
    engine = create_engine(url)
    with engine.begin() as db:
        db.execute(text("INSERT INTO ops_rpa_tasks (id,kind,dispatch_id,device_id,local_shop_id,platform_shop_id,"
                        "skill_id,request,state,attempt,created_at,updated_at) VALUES "
                        "('old','store','a','b','c','d','douyin.merchant_products','{}','pending',0,1,1)"))
    command.upgrade(cfg, 'head')
    command.downgrade(cfg, '0033_single_discount')
    command.upgrade(cfg, 'head')
    with engine.begin() as db:
        assert db.scalar(text("SELECT state FROM ops_rpa_tasks WHERE id='old'")) == 'pending'
        db.execute(text("INSERT INTO ops_store_product_actions (id,request_key,device_id,local_shop_id,"
                        "platform_shop_id,product_id,operation,actor,state,created_at,updated_at) VALUES "
                        "('id','key','dev','a','123','1','delete','test','unknown',1,1)"))
    with pytest.raises(RuntimeError, match='history must be preserved'):
        command.downgrade(cfg, '0033_single_discount')
    engine.dispose()
