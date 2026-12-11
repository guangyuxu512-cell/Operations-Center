import time
from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, text

from app.sourcing.models import SourcingAgentPresence
from test_sourcing import setup_app


def test_presence_migration_keeps_existing_candidates_and_protects_observations(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'operations.sqlite').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0012_sourcing_draft')
    engine = create_engine(url)
    with engine.begin() as connection:
        group_id = connection.scalar(text("SELECT id FROM ops_groups WHERE purpose='sourcing'"))
        connection.execute(text("INSERT INTO ops_candidates "
            "(id,platform,product_id,category_path,group_id,source_status,selected_at,updated_at) "
            "VALUES ('existing','douyin','12345','[]',:group_id,'pending',1,1)"), {'group_id': group_id})
    command.upgrade(config, 'head')
    with engine.begin() as connection:
        assert connection.scalar(text("SELECT product_id FROM ops_candidates WHERE id='existing'")) == '12345'
        connection.execute(text("INSERT INTO ops_sourcing_agent_presence "
            "(worker_token_id,installation_id,device_name,app_version,accounts,last_seen_at) "
            "VALUES ('worker','installation','device','0.1.5','[]',1)"))
    with pytest.raises(RuntimeError, match='状态记录不为空'):
        command.downgrade(config, '0012_sourcing_draft')
    with engine.begin() as connection:
        assert connection.scalar(text('SELECT COUNT(*) FROM ops_sourcing_agent_presence')) == 1
        connection.execute(text('DELETE FROM ops_sourcing_agent_presence'))
    command.downgrade(config, '0012_sourcing_draft')
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT product_id FROM ops_candidates WHERE id='existing'")) == '12345'
    engine.dispose()


def test_presence_is_scoped_to_worker_and_never_accepts_session_material(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        issue = lambda name: client.post('/api/v1/tokens', headers=admin,
            json={'name':name, 'permissions':['sourcing.worker']}).json()['token']
        first = {'Authorization':'Bearer ' + issue('1688 device one')}
        second = {'Authorization':'Bearer ' + issue('1688 device two')}
        installation, account = str(uuid4()), str(uuid4())
        data = {'installationId':installation, 'deviceName':'device-one', 'appVersion':'0.1.5',
                'accounts':[{'accountId':account, 'name':'account one', 'sessionStatus':'valid',
                             'sessionCheckedAt':int(time.time()), 'workStatus':'working'}]}
        url = '/api/v1/sourcing/worker/presence'
        assert client.put(url, json=data).status_code == 401
        assert client.put(url, headers=admin, json=data).status_code == 403
        assert client.put(url, headers=first, json={**data, 'session':'secret'}).status_code == 422
        assert client.put(url, headers=first, json={**data, 'accounts':[{**data['accounts'][0], 'cookie':'secret'}]}).status_code == 422
        assert client.put(url, headers=first, json=data).status_code == 204
        assert client.put(url, headers=second, json={**data, 'deviceName':'device-two', 'accounts':[]}).status_code == 204
        assert client.get('/api/v1/sourcing/worker/overview', headers=first).status_code == 403
        items = client.get('/api/v1/sourcing/worker/overview', headers=admin).json()['items']
        assert len(items) == 2
        assert items[0]['deviceName'] == 'device-one' and items[0]['online'] is True
        assert items[0]['accounts'][0]['sessionStatus'] == 'valid'
        assert items[0]['accounts'][0]['workStatus'] == 'working'
        assert items[1]['deviceName'] == 'device-two' and items[1]['accounts'] == []
        assert 'secret' not in str(items)
        with app.state.database.sessions.begin() as session:
            for row in session.query(SourcingAgentPresence):
                row.last_seen_at = int(time.time()) - 120
        stale = client.get('/api/v1/sourcing/worker/overview', headers=admin).json()['items']
        assert stale[0]['online'] is False
        assert stale[0]['accounts'][0]['sessionStatus'] == 'valid'  # last observation, not a new failure
        assert client.put(url, headers=first, json={**data, 'accounts':[]}).status_code == 204
        current = client.get('/api/v1/sourcing/worker/overview', headers=admin).json()['items']
        assert current[0]['online'] is True and current[0]['accounts'] == []
        assert current[1]['online'] is False
        scene = {**data, 'accounts':[{**data['accounts'][0], 'latestSceneId':'20261211T131200-19f0bf91-001',
                                      'latestSceneAt':int(time.time())}]}
        assert client.put(url, headers=first, json=scene).status_code == 204
        account = client.get('/api/v1/sourcing/worker/overview', headers=admin).json()['items'][0]['accounts'][0]
        assert account['latestSceneId'] == '20261211T131200-19f0bf91-001'
        assert isinstance(account['latestSceneAt'], int)
        bad_scene = {**data, 'accounts':[{**data['accounts'][0], 'latestSceneId':'bad\nscene'}]}
        assert client.put(url, headers=first, json=bad_scene).status_code == 422
        bad_scene_at = {**data, 'accounts':[{**data['accounts'][0], 'latestSceneAt':-1}]}
        assert client.put(url, headers=first, json=bad_scene_at).status_code == 422
        future = {**data, 'accounts':[{**data['accounts'][0], 'sessionCheckedAt':int(time.time()) + 10000}]}
        assert client.put(url, headers=first, json=future).status_code == 204
        account = client.get('/api/v1/sourcing/worker/overview', headers=admin).json()['items'][0]['accounts'][0]
        assert account['sessionStatus'] == 'unverified' and account['sessionCheckedAt'] is None
