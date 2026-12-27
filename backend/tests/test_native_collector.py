import secrets
import time
from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select, text

from app.config import Settings
from app.main import create_app
from app.selection.models import (CapturedProduct, CollectionSubmission, CollectionWorker, NativeCollectionJob,
                                  NativeCollectionReceipt, SelectionItem, SelectionRun)


def make_app(tmp_path):
    settings = Settings(database_url=f"sqlite+pysqlite:///{(tmp_path / 'ops.db').as_posix()}",
        state_dir=tmp_path, admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40),
        local_schema=True, collector_enabled=True, native_collector_enabled=True)
    return create_app(settings), {'Authorization':'Bearer ' + settings.admin_token}


def issue(client, admin, name, permissions, groups=None):
    response = client.post('/api/v1/tokens', headers=admin,
        json={'name':name, 'permissions':permissions, 'groupIds':groups})
    assert response.status_code == 201, response.text
    return {'Authorization':'Bearer ' + response.json()['token']}


def worker_payload(browser=None, instance=None, state='ready', group=None, reports=None):
    return {'browserId':browser or uuid4().hex, 'instanceId':instance or uuid4().hex,
        'name':'窗口 A', 'state':state, 'groupId':group, 'reports':reports or []}


def sample_capture(product_id):
    return {'productId':product_id, 'title':'测试商品', 'mainImages':['https://image.invalid/main.jpg'],
        'detailImages':['https://image.invalid/detail.jpg'],
        'skus':[{'skuId':'1234567890123456789', 'image':None,
                 'specs':[{'valueId':'01', 'name':'颜色', 'value':'蓝色', 'image':None}]}]}


def test_extension_observation_requires_fresh_idle_same_window(tmp_path):
    app, admin = make_app(tmp_path)
    with TestClient(app) as client:
        reader = issue(client, admin, '守护', ['collection.read'])
        worker = issue(client, admin, '窗口', ['collection.worker'])
        payload = worker_payload(state='paused')
        ticket = uuid4().hex
        headers = {**worker, 'X-Collector-Version': '0.4.6', 'X-Collector-Update': ticket}

        def post(values):
            response = client.post('/api/v1/collection/worker/sync', headers=values, json=payload)
            assert response.status_code == 200 and response.json()['task'] is None

        def read():
            return client.get('/api/v1/collection/windows', headers=reader).json()['items'][0]

        post(headers)
        assert read()['extensionVersion'] == '0.4.6' and read()['updateTicket'] == ticket
        assert 'instance' not in read()
        payload['state'] = 'ready'
        post(headers)
        assert 'updateTicket' not in read() and read()['extensionVersion'] == '0.4.6'
        post(worker)
        assert 'extensionVersion' not in read()
        post({**headers, 'X-Collector-Version': 'wrong'})
        assert 'extensionVersion' not in read()
        payload['state'] = 'paused'
        post(headers)
        with app.state.database.sessions.begin() as session:
            session.get(CollectionWorker, payload['browserId']).last_seen -= 100
        assert not read()['online'] and 'updateTicket' not in read() and 'extensionVersion' not in read()


def test_native_capture_writes_operations_and_preserves_legacy(tmp_path):
    app, admin = make_app(tmp_path)
    with TestClient(app) as client:
        ai = issue(client, admin, 'AI', ['candidate.read','candidate.write','group.read','collection.submit','collection.read'])
        worker = issue(client, admin, '窗口 A', ['collection.worker'])
        worker_b = issue(client, admin, '窗口 B', ['collection.worker'])
        group = client.get('/api/v1/groups', headers=ai).json()['groups'][0]['groupId']
        candidate = client.post('/api/v1/candidates', headers=ai,
            json={'productId':'3839700432112975915','groupId':group}).json()
        candidate_id = candidate['candidateId']
        with app.state.database.sessions.begin() as session:
            session.add(CollectionSubmission(id=str(uuid4()), candidate_id=candidate_id, collector_task_id=uuid4().hex,
                state='completed',item_status='saved',product_library_id='manual:12345678',relay_mode='legacy',
                created_at=1,updated_at=1))
        url = f'/api/v1/candidates/{candidate_id}/collection'
        submitted = client.post(url, headers=ai)
        assert submitted.status_code == 202 and submitted.json()['relayMode'] == 'native'
        task_id = submitted.json()['taskId']
        a, b = worker_payload(), worker_payload()
        claimed = client.post('/api/v1/collection/worker/sync',headers=worker,json=a)
        assert claimed.status_code == 200 and claimed.json()['task']['taskId'] == task_id
        assert client.get('/api/v1/collection/windows',headers=ai).json()['items'][0]['state'] == 'busy'
        assert client.get('/api/v1/collection/windows',headers=ai).json()['items'][0]['hasActiveTask'] is True
        with app.state.database.sessions.begin() as session:
            session.get(CollectionWorker, a['browserId']).last_seen = 1
        stale = client.get('/api/v1/collection/windows', headers=ai).json()['items'][0]
        assert stale['online'] is False and stale['hasActiveTask'] is True
        with app.state.database.sessions.begin() as session:
            session.get(CollectionWorker, a['browserId']).last_seen = int(time.time())
        assert client.post('/api/v1/collection/worker/sync',headers=worker_b,json=b).json()['task'] is None
        report = {'taskId':task_id,'status':'saved','message':'已采集',
                  'capture':sample_capture('3839700432112975915')}
        wrong = {**b,'reports':[report]}
        assert client.post('/api/v1/collection/worker/sync',headers=worker_b,json=wrong).status_code == 404
        a['reports'] = [report]
        response = client.post('/api/v1/collection/worker/sync',headers=worker,json=a)
        assert response.status_code == 200 and response.json()['acknowledged'] == [task_id]
        windows = client.get('/api/v1/collection/windows', headers=ai).json()['items']
        assert next(row for row in windows if row['browserId'] == a['browserId'])['hasActiveTask'] is False
        assert client.post('/api/v1/collection/worker/sync',headers=worker,json=a).status_code == 200
        tampered = {**report, 'capture':{**report['capture'],'title':'不同数据'}}
        assert client.post('/api/v1/collection/worker/sync',headers=worker,json={**a,'reports':[tampered]}).status_code == 409
        result = client.get(f'/api/v1/candidates/{candidate_id}/capture',headers=ai).json()['product']
        assert result['skus'][0]['image'] is None
        assert (result['skus'][0]['price'],result['skus'][0]['stock'],result['skus'][0]['priceSource']) == ('10.00',999,'preset')
        assert result['mainImages'] == ['https://image.invalid/main.jpg']
        shown = client.get(f'/api/v1/candidates/{candidate_id}',headers=ai).json()['collection']
        assert shown['itemStatus']=='saved' and shown['captureAvailable'] is True and shown['productLibraryId'] is None
        assert client.get(url,headers=ai).json()['itemStatus'] == 'saved'
        with app.state.database.sessions() as session:
            assert session.scalar(select(CollectionSubmission)).product_library_id == 'manual:12345678'
            assert session.scalar(select(NativeCollectionJob)).item_status == 'saved'
            legacy_digest = '9a5e0ad94692aad68d6fd82494d831c7df0d87a8a0d641bbecb5de2150e5adf3'
            assert session.get(NativeCollectionReceipt, task_id).payload_sha256 == legacy_digest
            assert session.get(CapturedProduct, candidate_id).payload_sha256 == legacy_digest
        assert 'attributes' not in result
        assert client.delete(f'/api/v1/candidates/{candidate_id}',headers=admin).status_code == 204
        with app.state.database.sessions() as session:
            assert session.scalar(select(CapturedProduct)) is None
            assert session.scalar(select(NativeCollectionReceipt)) is None


def test_worker_token_binding_group_scope_and_retry(tmp_path):
    app, admin = make_app(tmp_path)
    with TestClient(app) as client:
        groups = client.get('/api/v1/groups',headers=admin).json()['groups']
        first, second = groups[0]['groupId'], groups[1]['groupId']
        worker = issue(client, admin, '窗口 A', ['collection.worker'], [first])
        legacy_scopes = issue(client, admin, '窗口 C', ['collection.read','collection.submit'], [second])
        a = worker_payload()
        assert client.post('/api/v1/collection/worker/sync',headers=admin,json=a).status_code == 403
        assert client.post('/api/v1/collection/worker/sync',headers=worker,json=a).status_code == 200
        assert client.post('/api/v1/collection/worker/sync',headers=worker,json=worker_payload()).status_code == 409
        assert client.post('/api/v1/collection/worker/sync',headers=worker,json={**a,'instanceId':uuid4().hex}).status_code == 409
        candidate = client.post('/api/v1/candidates',headers=admin,json={'productId':'1234567890123456789','groupId':second}).json()
        url = f"/api/v1/candidates/{candidate['candidateId']}/collection"
        task = client.post(url,headers=admin).json()['taskId']
        assert client.post('/api/v1/collection/worker/sync',headers=worker,json=a).json()['task'] is None
        c = worker_payload()
        assert client.post('/api/v1/collection/worker/sync',headers=legacy_scopes,json=c).json()['task']['taskId'] == task
        failure = {'taskId':task,'status':'failed','message':'采集失败'}
        response = client.post('/api/v1/collection/worker/sync',headers=legacy_scopes,json={**c,'reports':[failure]})
        assert response.status_code == 200
        assert client.get(url,headers=admin).json()['errorCode'] == 'COLLECTION_FAILED'
        retry = client.post(url,headers=admin,json={'retry':True})
        assert retry.status_code == 202 and retry.json()['taskId'] != task
        replay = client.post('/api/v1/collection/worker/sync',headers=legacy_scopes,json={**c,'reports':[failure]})
        assert replay.status_code == 200 and replay.json()['acknowledged'] == [task]
        assert replay.json()['task']['taskId'] == retry.json()['taskId']


@pytest.mark.parametrize('attributes', [
    pytest.param([
        {'propertyId':'3127', 'name':'材质', 'values':['塑料','硅胶']},
        {'propertyId':None, 'name':'品牌', 'values':['示例品牌']},
        {'name':'风格', 'values':['简约']},
    ], id='present'),
    pytest.param([], id='confirmed-empty'),
    pytest.param([{'propertyId':'3127', 'name':'材质', 'values':[f'规格{i}' for i in range(51)]}], id='51-values'),
    pytest.param([{'propertyId':'3127', 'name':'材质', 'values':[f'规格{i}' for i in range(100)]}], id='100-values'),
])
def test_capture_saves_attributes_and_verified_source_category(tmp_path, attributes):
    app, admin = make_app(tmp_path)
    product_id = '3839700432112975915'
    run_id = str(uuid4())
    category = {'platform':'douyin', 'productId':product_id, 'leafCategoryId':'123',
                'path':['家居','收纳'], 'source':'douyin-selection'}
    with TestClient(app) as client:
        group_id = client.get('/api/v1/groups', headers=admin).json()['groups'][0]['groupId']
        with app.state.database.sessions.begin() as session:
            session.add(SelectionRun(id=run_id, submission_key=str(uuid4()), target_group_id=group_id,
                conditions={'platformShopId':'123','industryId':'7','categoryIds':['789']},
                state='succeeded', created_at=1, updated_at=1))
            session.flush()
            session.add(SelectionItem(id=str(uuid4()), run_id=run_id, product_id=product_id, rank=1,
                rank_data={'product_info':{'id':product_id,'leaf_category_id':'123'}},
                category_path=category['path'], basic_state='not_requested', created_at=1))
        candidate = client.post('/api/v1/candidates', headers=admin, json={
            'productId':product_id, 'groupId':group_id, 'selectionRunId':run_id,
            'categoryPath':['用户录入的类目'],
        })
        assert candidate.status_code == 201, candidate.text
        base = '/api/v1/candidates/' + candidate.json()['candidateId']
        worker = issue(client, admin, '采集窗口', ['collection.worker'], [group_id])
        w = worker_payload()
        sync_url = '/api/v1/collection/worker/sync'
        task_id = client.post(base + '/collection', headers=admin).json()['taskId']
        assert client.post(sync_url, headers=worker, json=w).json()['task']['taskId'] == task_id
        report = {'taskId':task_id, 'status':'saved', 'capture':{**sample_capture(product_id),'attributes':attributes}}
        reply = client.post(sync_url, headers=worker, json={**w,'reports':[report]})
        assert reply.status_code == 200 and reply.json()['acknowledged'] == [task_id]
        assert client.post(sync_url, headers=worker, json={**w,'reports':[report]}).status_code == 200
        legacy = {**report, 'capture':sample_capture(product_id)}
        assert client.post(sync_url, headers=worker, json={**w,'reports':[legacy]}).status_code == 409
        reader = issue(client, admin, '找货源', ['candidate.read','collection.read'], [group_id])
        for suffix in ['/capture', '/sourcing/product']:
            detail = client.get(base + suffix, headers=reader)
            assert detail.status_code == 200, detail.text
            assert detail.json()['product']['attributes'] == [{'propertyId':None, **attribute} for attribute in attributes]
            assert detail.json()['product']['sourceCategory'] == category
        assert client.get(base + '/collection', headers=admin).json()['productLibraryId'] is None


def test_recovered_local_identity_keeps_window_and_task_history(tmp_path):
    app, admin = make_app(tmp_path)
    with TestClient(app) as client:
        token = issue(client, admin, 'window', ['collection.worker'])
        other_token = issue(client, admin, 'other', ['collection.worker'])
        group = client.get('/api/v1/groups', headers=admin).json()['groups'][0]['groupId']
        old, other = worker_payload(), worker_payload()
        other['name'] = 'other'
        sync_url = '/api/v1/collection/worker/sync'
        assert client.post(sync_url, headers=token, json=old).status_code == 200
        assert client.post(sync_url, headers=other_token, json=other).status_code == 200
        candidate = client.post('/api/v1/candidates', headers=admin,
            json={'productId':'123456789','groupId':group}).json()['candidateId']
        url = f'/api/v1/candidates/{candidate}/collection'
        old_task = client.post(url, headers=admin, json={'browserId':old['browserId']}).json()['taskId']
        assert client.post(sync_url, headers=token, json=old).json()['task']['taskId'] == old_task
        report = {'taskId':old_task, 'status':'saved', 'capture':sample_capture('123456789')}
        assert client.post(sync_url, headers=token, json={**old,'reports':[report]}).json()['acknowledged'] == [old_task]
        with app.state.database.sessions.begin() as db:
            db.get(CollectionWorker,old['browserId']).last_seen = int(time.time())-100
        restored = worker_payload()
        restored['name'] = 'restored'
        response = client.post(sync_url,headers={**token, 'X-Collector-Version':'0.4.8'},json=restored)
        assert response.status_code == 200 and response.json()['browserId'] == restored['browserId']
        assert response.json()['canonicalBrowserId'] == old['browserId']
        windows = client.get('/api/v1/collection/windows',headers=admin).json()['items']
        assert {w['browserId'] for w in windows} == {old['browserId'],other['browserId']}
        assert next(w for w in windows if w['browserId']==old['browserId'])['name'] == 'restored'
        assert next(w for w in windows if w['browserId']==other['browserId'])['name'] == 'other'
        next_id = client.post('/api/v1/candidates',headers=admin,
            json={'productId':'123456790','groupId':group}).json()['candidateId']
        next_url = f'/api/v1/candidates/{next_id}/collection'
        next_task = client.post(next_url,headers=admin,json={'browserId':old['browserId']}).json()['taskId']
        assert client.post(sync_url,headers=other_token,json=other).json()['task'] is None
        assert client.post(sync_url,headers=token,json=restored).json()['task']['taskId'] == next_task
        next_report={'taskId':next_task,'status':'saved','capture':sample_capture('123456790')}
        assert client.post(sync_url,headers=token,json={**restored,'reports':[next_report]}).json()['acknowledged'] == [next_task]
        assert client.post(sync_url,headers=token,json={**restored,'reports':[next_report]}).json()['acknowledged'] == [next_task]
        assert client.get(url,headers=admin).json()['itemStatus'] == 'saved'
        with app.state.database.sessions() as db:
            receipts=db.scalars(select(NativeCollectionReceipt)).all()
            assert len(receipts)==2 and {r.browser_id for r in receipts}=={old['browserId']}
            assert {r.browser_id for r in db.scalars(select(NativeCollectionJob)).all()}=={old['browserId']}


def test_recovery_does_not_take_active_window_or_unconfirmed_task(tmp_path):
    app, admin = make_app(tmp_path)
    with TestClient(app) as client:
        token = issue(client,admin,'window',['collection.worker'])
        other_token = issue(client,admin,'other',['collection.worker'])
        group=client.get('/api/v1/groups',headers=admin).json()['groups'][0]['groupId']
        old, other, restored = worker_payload(), worker_payload(), worker_payload()
        url='/api/v1/collection/worker/sync'
        assert client.post(url,headers=token,json=old).status_code == 200
        assert client.post(url,headers=other_token,json=other).status_code == 200
        assert client.post(url,headers=token,json=restored).status_code == 409
        candidate=client.post('/api/v1/candidates',headers=admin,
            json={'productId':'123456789','groupId':group}).json()['candidateId']
        task=client.post(f'/api/v1/candidates/{candidate}/collection',headers=admin,
            json={'browserId':old['browserId']}).json()['taskId']
        assert client.post(url,headers=token,json=old).json()['task']['taskId'] == task
        with app.state.database.sessions.begin() as db:
            db.get(CollectionWorker,old['browserId']).last_seen=int(time.time())-100
        response=client.post(url,headers=token,json=restored)
        assert response.status_code==409 and '未确认' in response.json()['detail']
        with app.state.database.sessions() as db:
            assert db.scalar(select(NativeCollectionJob).where(NativeCollectionJob.task_id==task)).state=='running'
        assert client.post(url,headers=token,json={**restored,'browserId':other['browserId']}).status_code==409
        assert client.post(url,headers=other_token,json=other).status_code==200
        wrong={'taskId':uuid4().hex,'status':'collecting'}
        assert client.post(url,headers=token,json={**restored,'reports':[wrong]}).status_code==409
        progress={'taskId':task,'status':'collecting'}
        response=client.post(url,headers=token,json={**restored,'reports':[progress]})
        assert response.status_code==200 and response.json()['task']['taskId']==task
        assert response.json()['acknowledged']==[task]
        assert client.post(url,headers=token,json=old).status_code==409
        report={'taskId':task,'status':'saved','capture':sample_capture('123456789')}
        response=client.post(url,headers=token,json={**restored,'reports':[report]})
        assert response.status_code==200 and response.json()['acknowledged']==[task]
        assert client.post(url,headers=token,json=old).status_code==409


@pytest.mark.parametrize('window_count',[20,50])
def test_recovery_isolated_across_many_windows(tmp_path,window_count):
    app, admin = make_app(tmp_path)
    with TestClient(app) as client:
        group=client.get('/api/v1/groups',headers=admin).json()['groups'][0]['groupId']
        url='/api/v1/collection/worker/sync'
        windows=[]
        for index in range(window_count):
            token=issue(client,admin,f'worker-{index}',['collection.worker'])
            body=worker_payload();body['name']=f'window-{index}'
            assert client.post(url,headers=token,json=body).status_code==200
            windows.append((token,body))
        with app.state.database.sessions.begin() as db:
            db.get(CollectionWorker,windows[0][1]['browserId']).last_seen=int(time.time())-100
        expected={}
        for index in (0,1,window_count-1):
            candidate=client.post('/api/v1/candidates',headers=admin,
                json={'productId':str(100000000+index),'groupId':group}).json()['candidateId']
            expected[index]=client.post(f'/api/v1/candidates/{candidate}/collection',headers=admin,
                json={'browserId':windows[index][1]['browserId']}).json()['taskId']
        new_body=worker_payload();new_body['name']='restored-window'
        for index,body in ((0,new_body),(1,windows[1][1]),(window_count-1,windows[-1][1])):
            response=client.post(url,headers=windows[index][0],json=body)
            assert response.status_code==200 and response.json()['task']['taskId']==expected[index]
        assert len({*expected.values()})==3
        assert len(client.get('/api/v1/collection/windows',headers=admin).json()['items'])==window_count
        with app.state.database.sessions() as db:
            jobs=db.scalars(select(NativeCollectionJob)).all()
            assert {j.browser_id for j in jobs}=={windows[i][1]['browserId'] for i in expected}


def test_capture_rejects_extra_secrets_and_mismatched_product(tmp_path):
    app, admin = make_app(tmp_path)
    with TestClient(app) as client:
        group = client.get('/api/v1/groups',headers=admin).json()['groups'][0]['groupId']
        worker = issue(client,admin,'窗口',['collection.worker'])
        candidate = client.post('/api/v1/candidates',headers=admin,json={'productId':'123456789','groupId':group}).json()
        task = client.post(f"/api/v1/candidates/{candidate['candidateId']}/collection",headers=admin).json()['taskId']
        w = worker_payload()
        client.post('/api/v1/collection/worker/sync',headers=worker,json=w)
        report = {'taskId':task,'status':'saved','capture':{**sample_capture('123456789'),'cookie':'must-not-be-saved'}}
        assert client.post('/api/v1/collection/worker/sync',headers=worker,json={**w,'reports':[report]}).status_code == 422
        report['capture'] = sample_capture('999999999')
        assert client.post('/api/v1/collection/worker/sync',headers=worker,json={**w,'reports':[report]}).status_code == 409
        report['capture'] = {**sample_capture('123456789'), 'mainImages':['https://image.invalid/a?token=synthetic']}
        assert client.post('/api/v1/collection/worker/sync',headers=worker,json={**w,'reports':[report]}).status_code == 422
        report['capture'] = {**sample_capture('123456789'),
                             'attributes':[{'propertyId':3127,'name':'材质','values':['塑料']}]}
        assert client.post('/api/v1/collection/worker/sync',headers=worker,json={**w,'reports':[report]}).status_code == 422
        report['capture']['attributes'] = [
            {'propertyId':'3127','name':'材质','values':[f'规格{i}' for i in range(101)]},
        ]
        invalid = client.post('/api/v1/collection/worker/sync',headers=worker,json={**w,'reports':[report]})
        assert invalid.status_code == 422
        assert invalid.json()['detail'][0]['loc'] == ['body','reports',0,'capture','attributes',0,'values']
        assert client.get(f"/api/v1/candidates/{candidate['candidateId']}/capture",headers=admin).status_code == 404


def test_native_migration_preserves_existing_rows_and_refuses_to_delete_captures(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'migration.db').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL',url);monkeypatch.setenv('OPS_STATE_DIR',str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location',str(root / 'migrations'))
    command.upgrade(config,'0010_collection_dispatch')
    engine = create_engine(url)
    with engine.begin() as connection:
        group = connection.scalar(text("SELECT id FROM ops_groups WHERE purpose='sourcing'"))
        connection.execute(text("INSERT INTO ops_candidates "
            "(id,platform,product_id,category_path,group_id,source_status,selected_at,updated_at) "
            "VALUES ('candidate','douyin','12345','[]',:group_id,'pending',1,1)"), {'group_id':group})
        connection.execute(text("INSERT INTO ops_collection_submissions "
            "(id,candidate_id,collector_task_id,state,relay_mode,created_at,updated_at) "
            "VALUES ('legacy','candidate','12345678901234567890123456789012','completed','legacy',1,1)"))
    command.upgrade(config,'head')
    with engine.begin() as connection:
        assert connection.scalar(text("SELECT relay_mode FROM ops_collection_submissions WHERE id='legacy'")) == 'legacy'
        connection.execute(text("INSERT INTO ops_native_collection_jobs "
            "(id,candidate_id,task_id,state,item_status,created_at,updated_at) "
            "VALUES ('native','candidate','aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','completed','saved',1,1)"))
        connection.execute(text("INSERT INTO ops_captured_products "
            "(candidate_id,submission_id,payload,payload_sha256,captured_at) "
            "VALUES ('candidate','native','{}',:digest,1)"), {'digest':'a'*64})
    with pytest.raises(RuntimeError,match='must be preserved'):
        command.downgrade(config,'0010_collection_dispatch')
    with engine.connect() as connection:
        assert connection.scalar(text('SELECT count(*) FROM ops_captured_products')) == 1
        assert connection.scalar(text('SELECT count(*) FROM ops_collection_submissions')) == 1
    engine.dispose()


def test_plugin_observations_need_own_window_and_task_without_advancing_it(tmp_path):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    app, admin = make_app(tmp_path)
    with TestClient(app) as client:
        one = issue(client, admin, '采集 A', ['collection.worker'])
        two = issue(client, admin, '采集 B', ['collection.worker'])
        group = client.get('/api/v1/groups', headers=admin).json()['groups'][0]['groupId']
        candidate = client.post('/api/v1/candidates', headers=admin,
                                json={'productId':'3839700432112975915', 'groupId':group}).json()['candidateId']
        url = f'/api/v1/candidates/{candidate}/collection'
        task = client.post(url, headers=admin).json()['taskId']
        window, other = worker_payload(), worker_payload()
        sync = '/api/v1/collection/worker/sync'
        assert client.post(sync, headers=one, json=window).json()['task']['taskId'] == task
        assert client.post(sync, headers=two, json=other).json()['task'] is None
        entry = dict(eventId=str(uuid4()), browserId=window['browserId'], version='0.4.8', step='capture',
                     result='start', taskId=task, candidateId=candidate, occurredAt=datetime.now(timezone.utc).isoformat())
        def send(headers=one, **changes):
            return client.post('/api/v1/collection/worker/logs', headers=headers, json={**entry, **changes})
        before = client.get(url, headers=admin).json()
        assert send().status_code == 503
        logs = []
        app.state.log_agent = SimpleNamespace(collector=lambda **row: logs.append(row) or True)
        assert send(two).status_code == 403
        assert send(two, browserId=other['browserId']).status_code == 409
        assert send(taskId=uuid4().hex).status_code == 409
        assert send(candidateId=str(uuid4())).status_code == 409
        assert send(step='receipt', result='ack').status_code == 409
        assert send(ledgerTaskId=str(uuid4())).status_code == 422
        assert send(message='arbitrary').status_code == 422
        assert send().json() == send().json() == {'eventId': entry['eventId']}
        assert len(logs) == 2 and logs[0] == logs[1] and logs[0]['task_id'].hex == task
        assert client.get(url, headers=admin).json() == before
        report = dict(taskId=task,status='saved',message='ok',capture=sample_capture('3839700432112975915'))
        assert task in client.post(sync,headers=one,json={**window,'reports':[report]}).json()['acknowledged']
        assert send(eventId=str(uuid4()), step='receipt', result='ack').status_code == 200
        assert send(eventId=str(uuid4()), step='session', result='ok', taskId=None, candidateId=None).status_code == 200
        assert 'task_id' not in logs[-1] and logs[-2]['object_id'] == candidate
