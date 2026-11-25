import secrets
from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select, text

from app.config import Settings
from app.main import create_app
from app.selection.models import CollectionSubmission, NativeCollectionJob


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
        assert client.post('/api/v1/collection/worker/sync',headers=worker_b,json=b).json()['task'] is None
        report = {'taskId':task_id,'status':'saved','message':'已采集',
                  'capture':sample_capture('3839700432112975915')}
        wrong = {**b,'reports':[report]}
        assert client.post('/api/v1/collection/worker/sync',headers=worker_b,json=wrong).status_code == 404
        a['reports'] = [report]
        response = client.post('/api/v1/collection/worker/sync',headers=worker,json=a)
        assert response.status_code == 200 and response.json()['acknowledged'] == [task_id]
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
        assert client.delete(f'/api/v1/candidates/{candidate_id}',headers=admin).status_code == 204
        with app.state.database.sessions() as session:
            from app.selection.models import CapturedProduct, NativeCollectionReceipt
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
