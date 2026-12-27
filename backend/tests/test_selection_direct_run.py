"""Temporary runs reuse selection without accumulating saved strategies."""
import time
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import Settings
from app.database import Database
from app.main import create_app
from app.selection.center_client import EligibleShop
from app.selection.execution import create_direct_run, recent_runs, run_result
from app.selection.models import SelectionDispatch, SelectionItem, SelectionRun, Strategy
from app.selection.orchestrator import _advance
from app.selection.schemas import StrategyConditions


def test_direct_api_does_not_create_strategy_and_is_idempotent(tmp_path):
    settings = Settings(database_url=f"sqlite+pysqlite:///{(tmp_path / 'ops.db').as_posix()}",
        state_dir=tmp_path, admin_token='a' * 40, recovery_key='b' * 40, local_schema=True, selection_enabled=False)
    conditions = {'platformShopId':'123', 'industryId':'7', 'categoryIds':['101'], 'period':'7d', 'rankFrom':1, 'rankTo':10}
    with TestClient(create_app(settings)) as client:
        client.app.state.settings = replace(settings, selection_enabled=True)
        admin = {'Authorization':'Bearer '+settings.admin_token}
        assert client.post('/api/v1/selection-runs', json={'conditions':conditions}).status_code == 401
        read = client.post('/api/v1/tokens', headers=admin,
            json={'name':'read only','permissions':['selection.read']}).json()['token']
        assert client.post('/api/v1/selection-runs', headers={'Authorization':'Bearer '+read},
                           json={'conditions':conditions}).status_code == 403
        assert client.post('/api/v1/selection-runs', headers=admin,
            json={'conditions':{**conditions, 'platformShopId':None}}).status_code == 409
        key = str(uuid4())
        first = client.post('/api/v1/selection-runs', headers=admin,
                            json={'conditions':conditions,'submissionKey':key})
        assert first.status_code == 202
        result = first.json()
        assert result['strategyId'] is None and result['strategyVersion'] is None and result['submissionKey'] == key
        again = client.post('/api/v1/selection-runs', headers=admin,
                            json={'conditions':conditions,'submissionKey':key})
        assert again.status_code == 202 and again.json()['runId'] == result['runId']
        changed = client.post('/api/v1/selection-runs', headers=admin,
                              json={'conditions':{**conditions,'rankTo':20},'submissionKey':key})
        assert changed.status_code == 409
        generated = client.post('/api/v1/selection-runs', headers=admin, json={'conditions':conditions})
        assert generated.status_code == 202 and generated.json()['submissionKey'] != key
        assert client.get('/api/v1/strategies', headers=admin).json()['items'] == []
        history = client.get('/api/v1/selection-runs', headers=admin).json()['items']
        assert len(history) == 2 and all(row['strategyName'] == '临时选品' for row in history)
        assert client.get('/api/v1/selection-runs/'+result['runId'], headers=admin).json()['items'] == []


def test_run_result_pages_are_stable_and_unpaged_api_remains_compatible(tmp_path):
    settings = Settings(database_url=f"sqlite+pysqlite:///{(tmp_path / 'paging.db').as_posix()}",
        state_dir=tmp_path, admin_token='a' * 40, recovery_key='b' * 40, local_schema=True,
        selection_enabled=False)
    with TestClient(create_app(settings)) as client:
        admin = {'Authorization':'Bearer '+settings.admin_token}
        run_id = str(uuid4())
        with client.app.state.database.sessions.begin() as session:
            session.add(SelectionRun(id=run_id, submission_key=str(uuid4()), conditions={},
                state='succeeded', created_at=1, updated_at=1))
            session.flush()
            for i in range(57):
                product_id = str(10000 + i)
                session.add(SelectionItem(id=str(uuid4()), run_id=run_id, product_id=product_id,
                    rank=i % 5 if i < 50 else None, rank_data={'product_info': {'id': product_id}},
                    basic_state='not_requested', created_at=1))
            for begin, end in [('2026/11/17','2026/11/23'), ('2026/11/18','2026/11/24'),
                               ('2026/11/17','2026/11/23'), (123,'2026/11/24')]:
                session.add(SelectionDispatch(id=str(uuid4()), run_id=run_id, device_id=str(uuid4()),
                    local_shop_id='local', platform_shop_id='123', operation='rank', state='processed',
                    request={'begin_date':begin, 'end_date':end}, result={'data':{}}, created_at=1, updated_at=1))
        url = '/api/v1/selection-runs/' + run_id
        legacy = client.get(url, headers=admin).json()
        assert len(legacy['items']) == 57 and 'itemsTotal' not in legacy
        assert legacy['actualDateRange'] == {'beginDate':'2026/11/17','endDate':'2026/11/23'}
        pages = [client.get(url, headers=admin, params={'offset':offset, 'limit':20}).json()
                 for offset in (0,20,40,60)]
        assert [len(page['items']) for page in pages] == [20,20,17,0]
        assert [page['itemsHasMore'] for page in pages] == [True,True,False,False]
        assert all(page['itemsTotal'] == 57 and page['itemsLimit'] == 20 for page in pages)
        assert [item for page in pages for item in page['items']] == legacy['items']
        assert len({item['productId'] for page in pages for item in page['items']}) == 57
        assert client.get(url, headers=admin, params={'limit':201}).status_code == 422
        assert client.get(url, headers=admin, params={'offset':20}).status_code == 422
        assert client.get(url, params={'limit':20}).status_code == 401
        with client.app.state.database.sessions.begin() as session:
            session.add(SelectionDispatch(id=str(uuid4()), run_id=run_id, device_id=str(uuid4()),
                local_shop_id='local', platform_shop_id='123', operation='rank', state='processed',
                request={'begin_date':'2026/11/19', 'end_date':'2026/11/25'},
                result={'data':{}}, created_at=1, updated_at=1))
        assert client.get(url, headers=admin, params={'limit':20}).json()['actualDateRange'] is None


def test_direct_run_uses_existing_rank_flow_without_basic_dispatch(tmp_path):
    settings = Settings(database_url=f"sqlite+pysqlite:///{(tmp_path / 'ops.db').as_posix()}",
        state_dir=tmp_path, admin_token=None, recovery_key=None, local_schema=True,
        selection_enabled=True, shop_interval_seconds=1)
    db = Database(settings)
    db.initialize_local_schema()
    shop = EligibleShop(str(uuid4()), 'local-1', '123', '测试店')
    now = int(time.time())
    conditions = StrategyConditions.model_validate({'platformShopId':'123', 'industryId':'7',
        'categoryIds':['101'], 'period':'7d', 'rankFrom':1, 'rankTo':1})
    end_date = datetime.now(ZoneInfo('Asia/Shanghai')).date() - timedelta(days=2)
    tree = {'industry_id':'7','nodes':[{'category_id':'7','name':'行业','children':[
        {'category_id':'101','name':'类目','children':[]}]}]}
    with db.sessions() as session:
        run_id = create_direct_run(session, settings, conditions, str(uuid4()), end_date=end_date)['runId']
        session.add(SelectionDispatch(id=str(uuid4()),device_id=shop.device_id,local_shop_id=shop.local_shop_id,
            platform_shop_id=shop.platform_shop_id,operation='categories',request={'operation':'categories'},
            center_task_id=str(uuid4()), state='success',result={'data':tree},created_at=now-120,updated_at=now-120))
        session.commit()
        _advance(session,settings,run_id,[shop])
        attached = session.scalar(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
                                                                  SelectionDispatch.operation == 'categories'))
        attached.updated_at = now-5
        session.commit()
        _advance(session,settings,run_id,[shop])
        rank = session.scalar(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
                                                              SelectionDispatch.operation == 'rank'))
        assert rank is not None and rank.platform_shop_id == '123'
        assert rank.request['end_date'] == end_date.strftime('%Y/%m/%d 00:00:00')
        assert rank.request['begin_date'] == (end_date - timedelta(days=6)).strftime('%Y/%m/%d 00:00:00')
        rank.state='success'
        rank.result={'data':{'page_result':{'page_no':1,'page_size':10,'total':1},'data_result':[
            {'product_info':{'id':'123456789','rank':1,'leaf_category_id':'101','newly_on_ranking':True}}]}}
        session.commit()
        _advance(session,settings,run_id,[shop])
        result=run_result(session,run_id)
        assert result['state']=='succeeded' and result['items'][0]['basicState']=='not_requested'
        assert result['actualDateRange'] == {'beginDate':rank.request['begin_date'], 'endDate':rank.request['end_date']}
        assert result['items'][0]['basicData'] is None
        assert not session.scalars(select(SelectionDispatch).where(SelectionDispatch.operation == 'basic')).all()
        assert session.scalar(select(func.count()).select_from(Strategy)) == 0
        assert recent_runs(session)['items'][0]['strategyName'] == '临时选品'
        assert session.get(SelectionRun,run_id).strategy_id is None
    db.engine.dispose()


def test_explicit_date_is_per_run_and_idempotency_checks_it(tmp_path):
    settings = Settings(database_url=f"sqlite+pysqlite:///{(tmp_path / 'ops.db').as_posix()}",
        state_dir=tmp_path, admin_token='a' * 40, recovery_key='b' * 40, local_schema=True, selection_enabled=False)
    today = datetime.now(ZoneInfo('Asia/Shanghai')).date()
    end_date, other_date = (today - timedelta(days=2)).isoformat(), (today - timedelta(days=3)).isoformat()
    conditions = {'platformShopId':'123', 'industryId':'7', 'categoryIds':['101'], 'period':'7d'}
    with TestClient(create_app(settings)) as client:
        client.app.state.settings = replace(settings, selection_enabled=True)
        admin = {'Authorization':'Bearer '+settings.admin_token}
        key = str(uuid4())
        body = {'conditions':conditions, 'submissionKey':key, 'endDate':end_date}
        first = client.post('/api/v1/selection-runs', headers=admin, json=body)
        assert first.status_code == 202
        assert client.post('/api/v1/selection-runs', headers=admin, json=body).json()['runId'] == first.json()['runId']
        assert client.post('/api/v1/selection-runs', headers=admin, json={**body, 'endDate':other_date}).status_code == 409
        assert client.post('/api/v1/selection-runs', headers=admin,
                           json={'conditions':conditions, 'submissionKey':key}).status_code == 409
        assert client.post('/api/v1/selection-runs', headers=admin,
                           json={'conditions':conditions, 'endDate':'invalid'}).status_code == 422
        assert client.post('/api/v1/selection-runs', headers=admin,
                           json={'conditions':conditions, 'endDate':(today + timedelta(days=1)).isoformat()}).status_code == 422
        assert client.post('/api/v1/selection-runs', headers=admin,
                           json={'conditions':{**conditions, 'period':'realtime'}, 'endDate':end_date}).status_code == 422

        strategy = client.post('/api/v1/strategies', headers=admin,
                               json={'name':'日期测试', 'conditions':conditions}).json()
        path = '/api/v1/strategies/' + strategy['strategyId'] + '/runs'
        strategy_body = {'submissionKey':str(uuid4()), 'expectedVersion':1, 'endDate':end_date}
        run = client.post(path, headers=admin, json=strategy_body)
        assert run.status_code == 202
        assert client.post(path, headers=admin, json=strategy_body).json()['runId'] == run.json()['runId']
        assert client.post(path, headers=admin, json={**strategy_body, 'endDate':other_date}).status_code == 409
        assert 'endDate' not in client.get('/api/v1/strategies', headers=admin).json()['items'][0]['conditions']
