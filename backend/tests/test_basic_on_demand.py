import time
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.database import Database
from app.main import create_app
from app.selection.basic import create_basic_request, read_basic_request
from app.selection.center_client import EligibleShop
from app.selection.execution import create_run, run_result
from app.selection.models import SelectionBasicItem, SelectionDispatch, SelectionItem, SelectionRun, Strategy
from app.selection.orchestrator import _advance, _advance_basic
from app.selection.request_mapping import prepare_selection
from app.selection.schemas import BasicSubmission, StrategyConditions


def setup_state(tmp_path, count=3):
    settings = Settings(database_url=f"sqlite+pysqlite:///{(tmp_path / 'ops.db').as_posix()}",
        state_dir=tmp_path, admin_token='a' * 40, recovery_key='b' * 40,
        local_schema=True, selection_enabled=True, compass_basic_shop_interval_seconds=1)
    db = Database(settings)
    db.initialize_local_schema()
    shop = EligibleShop(str(uuid4()), 'local-1', '123', '店铺')
    now, strategy_id = int(time.time()), str(uuid4())
    conditions = {'platformShopId':'123','industryId':'7','categoryIds':['101'],'period':'7d',
                  'brand':'all','rankFrom':1,'rankTo':count}
    with db.sessions.begin() as session:
        session.add(Strategy(id=strategy_id, name='测试', name_key='测试', conditions=conditions,
                             enabled=True, version=1, created_at=now, updated_at=now))
    with db.sessions() as session:
        run_id = create_run(session, settings, strategy_id, str(uuid4()), 1)['runId']
        run = session.get(SelectionRun, run_id)
        prepared = prepare_selection(StrategyConditions.model_validate(run.conditions), datetime.fromtimestamp(run.created_at, UTC))
        tree = {'industry_id':'7','nodes':[{'category_id':'7','name':'行业','children':[
            {'category_id':'101','name':'类目','children':[]}]}]}
        session.add(SelectionDispatch(id=str(uuid4()), run_id=run_id, device_id=shop.device_id,
            local_shop_id=shop.local_shop_id, platform_shop_id=shop.platform_shop_id, operation='categories',
            request={'operation':'categories'}, state='success', result={'data':tree}, created_at=now-60, updated_at=now-60))
        for page in prepared.page_numbers:
            rows = [{'product_info':{'id':str(1000000000000000000+i),'rank':i+1,
                                    'leaf_category_id':'101','newly_on_ranking':i % 2 == 0}}
                    for i in range((page-1)*10, min(page*10,count))]
            session.add(SelectionDispatch(id=str(uuid4()),run_id=run_id,device_id=shop.device_id,
                local_shop_id=shop.local_shop_id,platform_shop_id=shop.platform_shop_id,operation='rank',
                request={**prepared.primary,'page_no':page},state='success',
                result={'data':{'page_result':{'page_no':page,'page_size':10,'total':count},'data_result':rows}},
                created_at=now-60,updated_at=now-60))
        session.commit()
    return db, settings, shop, run_id


def test_two_hundred_rank_results_do_not_create_basic_tasks(tmp_path):
    db, settings, shop, run_id = setup_state(tmp_path, 200)
    with db.sessions() as session:
        _advance(session, settings, run_id, [shop])
        result = run_result(session, run_id)
        assert result['state'] == 'succeeded' and len(result['items']) == 200
        assert all(item['basicState'] == 'not_requested' and item['basicData'] is None for item in result['items'])
        assert all('rankData' in item for item in result['items'])
        assert not session.scalars(select(SelectionDispatch).where(SelectionDispatch.operation == 'basic')).all()
    db.engine.dispose()


def test_first_listed_filter_only_filters_rank_results(tmp_path):
    db, settings, shop, run_id = setup_state(tmp_path, 10)
    with db.sessions.begin() as session:
        run = session.get(SelectionRun, run_id)
        run.conditions = {**run.conditions, 'firstListedOnly':True}
    with db.sessions() as session:
        _advance(session, settings, run_id, [shop])
        result = run_result(session, run_id)
        assert result['state'] == 'succeeded' and len(result['items']) == 5
        assert all(item['rankData']['product_info']['newly_on_ranking'] is True for item in result['items'])
        assert all(item['basicState'] == 'not_requested' for item in result['items'])
    db.engine.dispose()


def test_requested_items_dispatch_across_shops_backfill_and_cache(tmp_path):
    db, settings, main, run_id = setup_state(tmp_path)
    with db.sessions() as session:
        _advance(session, settings, run_id, [main])
        ids = [item['productId'] for item in run_result(session, run_id)['items']]
        key = str(uuid4())
        body = BasicSubmission(productIds=ids, runId=run_id, requestKey=key)
        batch = create_basic_request(session, settings, body)
        assert create_basic_request(session, settings, body)['basicRequestId'] == batch['basicRequestId']
        assert all(item['basicState'] == 'pending' for item in batch['items'])
    shops = [EligibleShop(main.device_id, f'local-{i}', f'shop-{i}', f'店{i}') for i in range(3)]
    with db.sessions() as session:
        _advance_basic(session, settings, batch['basicRequestId'], shops)
        steps = session.scalars(select(SelectionDispatch).where(SelectionDispatch.basic_request_id == batch['basicRequestId'])).all()
        assert len(steps) == 3 and len({step.platform_shop_id for step in steps}) == 3
        for step in steps:
            step.state = 'success'
            step.result = {'data': {'product_id':step.request['product_id'], 'first_on_shelf_time':'2026-01-01',
                         'bad_comment_rate':{'value':{'value':0.001,'unit':4}}}}
            step.updated_at = int(time.time()) - 5
        session.commit()
        _advance_basic(session, settings, batch['basicRequestId'], shops)
        result = read_basic_request(session, batch['basicRequestId'])
        assert result['state'] == 'succeeded'
        assert all(i['basicData']['bad_comment_rate']['value'] == {'value':0.001,'unit':4} for i in result['items'])
        assert all(i['basicState'] == 'success' for i in run_result(session, run_id)['items'])
        cached = create_basic_request(session, settings, BasicSubmission(productIds=ids, runId=run_id))
        assert cached['state'] == 'succeeded' and all(i['cached'] for i in cached['items'])
        assert not session.scalars(select(SelectionDispatch).where(SelectionDispatch.basic_request_id == cached['basicRequestId'])).all()
    db.engine.dispose()


def test_basic_endpoints_require_existing_permissions_and_reject_duplicates(tmp_path):
    settings = Settings(database_url=f"sqlite+pysqlite:///{(tmp_path / 'api.db').as_posix()}",
        state_dir=tmp_path, admin_token='a'*40, recovery_key='b'*40, local_schema=True, selection_enabled=False)
    with TestClient(create_app(settings)) as client:
        client.app.state.settings = replace(settings, selection_enabled=True)
        url='/api/v1/selection-basic'
        assert client.post(url, json={'productIds':['123']}).status_code == 401
        headers={'Authorization':'Bearer '+settings.admin_token}
        assert client.post(url, headers=headers, json={'productIds':['123','123']}).status_code == 422
        first=client.post(url, headers=headers, json={'productIds':['123']})
        assert first.status_code == 202 and first.json()['items'][0]['basicState'] == 'pending'
        assert client.get(url+'/'+first.json()['basicRequestId'], headers=headers).status_code == 200
        assert client.post(url, headers=headers, json={'productIds':['123']}).status_code == 409
        read_token=client.post('/api/v1/tokens', headers=headers,
            json={'name':'read','permissions':['selection.read']}).json()['token']
        run_token=client.post('/api/v1/tokens', headers=headers,
            json={'name':'run','permissions':['selection.run']}).json()['token']
        assert client.post(url, headers={'Authorization':'Bearer '+read_token}, json={'productIds':['456']}).status_code == 403
        assert client.get(url+'/'+first.json()['basicRequestId'], headers={'Authorization':'Bearer '+run_token}).status_code == 403


def test_permission_observation_applies_to_other_batches_of_same_rank_run(tmp_path):
    db, settings, main, run_id = setup_state(tmp_path, 2)
    shops = [EligibleShop(main.device_id, f'local-{i}', f'shop-{i}', f'店{i}') for i in range(2)]
    with db.sessions() as session:
        _advance(session, settings, run_id, [main])
        ids = [item['productId'] for item in run_result(session, run_id)['items']]
        first = create_basic_request(session, settings, BasicSubmission(productIds=[ids[0]], runId=run_id))
        second = create_basic_request(session, settings, BasicSubmission(productIds=[ids[1]], runId=run_id))
        _advance_basic(session, settings, first['basicRequestId'], shops)
        step = session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.basic_request_id == first['basicRequestId'])).one()
        refused_shop = step.platform_shop_id
        step.state, step.error_code, step.error_message = 'failed', 'PLATFORM_BUSINESS_REJECTED', '平台返回无权限'
        step.result = {'kind':'douyin.compass_selection', 'platform_code':600002}
        step.updated_at = int(time.time()) - 5
        session.commit()
        _advance_basic(session, settings, second['basicRequestId'], shops)
        next_step = session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.basic_request_id == second['basicRequestId'])).one()
        assert next_step.platform_shop_id != refused_shop
    db.engine.dispose()
