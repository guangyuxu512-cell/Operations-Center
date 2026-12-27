"""Device-scoped category refresh and read-only AI coverage. No live shop calls."""
import asyncio
from dataclasses import replace
import time
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.selection.category_catalog import CATEGORY_CACHE_SECONDS, latest_response
from app.selection.center_client import CenterClient, MappedShop
from app.selection.execution import create_categories, create_run
from app.selection.models import Candidate, SelectionDispatch, SelectionRun, SelectionWriteback
from app.selection.orchestrator import _advance
from test_foundation import context
from test_selection_execution import state, category_tree
from test_selection_schedules import _strategy


def station(name, shop='123', *, local=None):
    return MappedShop(name, local or name, shop, name, True, None)


def mock_shops(monkeypatch, shops):
    async def inventory(self, **kwargs):
        return [s for s in shops if s.available or kwargs.get('include_unavailable', True)]
    monkeypatch.setattr(CenterClient, 'mapped_shops', inventory)


def response(shop, *, age=120, tree=None, copy=False, failed=False):
    stamp = int(time.time()) - age
    return SelectionDispatch(id=str(uuid4()), device_id=shop.device_id, local_shop_id=shop.local_shop_id,
        platform_shop_id=shop.platform_shop_id, operation='categories', request={'operation':'categories'},
        state='failed' if failed else 'success', center_task_id=None if copy else str(uuid4()),
        result={'platform_code': 1000011} if failed else {'data': tree or category_tree()},
        error_code='PLATFORM_BUSINESS_REJECTED' if failed else None, created_at=stamp, updated_at=stamp)


def test_refresh_on_new_device_coalesces_with_scheduled_runs(state, monkeypatch):
    db, settings, old, run = state
    mac = station('00000000-0000-4000-8000-000000000001')
    mock_shops(monkeypatch, [station(old.device_id, local=old.local_shop_id), mac])
    settings = replace(settings, direct_rpa_enabled=True)
    with db.sessions() as session:
        def ask():
            return asyncio.run(create_categories(session, settings, platform_shop_id='123'))
        request = ask()
        row = session.get(SelectionDispatch, request['queryId'])
        assert row.device_id == mac.device_id and row.execution_owner == 'direct'
        assert request['state'] == 'creating' and request['data'] is None
        assert ask()['queryId'] == row.id
        _advance(session, settings, run, [old, mac])
        assert not session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run)).all()
        row.state, row.result = 'success', {'data':category_tree()}
        row.center_task_id, row.updated_at = str(uuid4()), int(time.time()) - 5
        session.commit()
        assert ask()['queryId'] == row.id
        _advance(session, settings, run, [old, mac])
        snapshot = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run)).one()
        assert snapshot.request['sourceQueryId'] == row.id and snapshot.center_task_id is None
        assert ask()['fetchedAt'] == row.updated_at
        _advance(session, settings, run, [old, mac])
        rank = session.scalars(select(SelectionDispatch).where(SelectionDispatch.operation == 'rank')).one()
        assert (rank.device_id,rank.local_shop_id) == (mac.device_id, mac.local_shop_id)
        assert session.scalar(select(func.count()).select_from(Candidate)) == 0


@pytest.mark.parametrize('failed', [False, True])
def test_expiry_concurrent_schedules_share_one_refresh_even_on_refusal(state, monkeypatch, failed):
    db, settings, shop, run = state
    now = int(time.time()) + 1
    monkeypatch.setattr(time, 'time', lambda: now)
    with db.sessions() as session:
        first = session.get(SelectionRun, run)
        source = session.scalars(select(SelectionDispatch)).one()
        source.updated_at = now - CATEGORY_CACHE_SECONDS
        session.add_all([response(shop, age=0, copy=True), response(station(shop.device_id, local='other'))])
        session.commit()
        assert latest_response(session, shop, now) is None
        second = create_run(session, settings, first.strategy_id, str(uuid4()), 1)['runId']
        _advance(session, settings, run, [shop])
        _advance(session, settings, second, [shop])
        pending = session.scalars(select(SelectionDispatch).where(SelectionDispatch.state=='creating')).one()
        assert pending.operation == 'categories' and pending.run_id == run
        pending.state = 'failed' if failed else 'success'
        pending.center_task_id = str(uuid4())
        pending.result = {'platform_code':1000011} if failed else {'data':category_tree()}
        pending.error_code = 'PLATFORM_BUSINESS_REJECTED' if failed else None
        session.commit()
        now += 10
        _advance(session, settings, second, [shop])
        _advance(session, settings, run, [shop])
        rows = session.scalars(select(SelectionDispatch).where(SelectionDispatch.state=='creating')).all()
        if failed:
            assert not rows
            assert {s.error_code for s in session.scalars(select(SelectionRun))} == {'PLATFORM_BUSINESS_REJECTED'}
            new = create_run(session, settings, first.strategy_id, str(uuid4()), 1)['runId']
            _advance(session, settings, new, [shop])
            assert session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id==new)).one().operation == 'categories'
        else:
            assert len(rows)==1 and rows[0].operation=='rank'
        assert not session.scalars(select(SelectionWriteback)).all()


def test_catalog_authorization_scope_path_and_real_timestamps(context, monkeypatch):
    client, app, admin, settings = context
    app.state.settings = replace(settings, selection_enabled=True, local_schedule_enabled=True)
    sid = _strategy(client, admin)['strategyId']
    assert client.put(f'/api/v1/strategies/{sid}/schedule', headers=admin,
        json={'enabled':True,'kind':'daily','local_time':'10:30'}).status_code == 200
    win,mac,alt,bad,offline = (station('windows'), station('mac'), station('other','234'),
        station('refused','345'), replace(station('offline','456'),available=False,reason='WORKER_OFFLINE'))
    mock_shops(monkeypatch,[win,mac,alt,bad,offline,station('none','567')])
    new = category_tree()
    new['nodes'][0]['children'][0]['category_id']='102'
    source = response(mac,tree=new)
    with app.state.database.sessions.begin() as s:
        s.add_all([response(win), source, response(mac,age=1,copy=True), response(alt),
                   response(bad), response(bad,age=4,failed=True), response(offline)])
    url='/api/v1/selection-categories'
    plans=url+'?includePlans=true'
    assert client.get(url).status_code==401
    def auth(name,permissions,**extra):
        r=client.post('/api/v1/tokens',headers=admin,json={'name':name,'permissions':permissions,**extra})
        assert r.status_code==201
        return {'Authorization':'Bearer '+r.json()['token']}
    pair=['selection.read','selection.run']
    assert client.get(url,headers=auth('dispatch',pair[1:])).status_code==403
    assert client.get(plans,headers=auth('no-plans',pair)).status_code==403
    scope=client.post('/api/v1/groups',headers=admin,json={'name':'仅此组'}).json()['groupId']
    scoped=auth('scoped',pair+['strategy.read','strategy.schedule'],groupIds=[scope])
    assert client.get(plans,headers=scoped).json()['plans']==[]
    summary=client.get(plans,headers=admin).json()
    stores={item['platformShopId']:item for item in summary['shops']}
    assert len(stores)==5 and stores['123']['queryId']==source.id
    assert stores['123']['expiresAt']==source.updated_at+CATEGORY_CACHE_SECONDS
    assert stores['345']['state']=='failed' and stores['345']['platformCode']==1000011
    assert stores['456']['state']=='unavailable' and stores['567']['state']=='missing'
    result,=summary['plans']
    assert result['state']=='not_visible' and result['matchingShopIds']==['234'] and result['strategyId']==sid
    assert client.get(url+'/'+source.id,headers=admin).json()['data']==new
    with app.state.database.sessions() as s:
        assert not s.scalars(select(SelectionRun)).all()
        assert s.scalar(select(func.count()).select_from(SelectionDispatch))==7


def test_mac_inventory_96_plans_two_reads_no_rank_no_pool(context, monkeypatch):
    from collections import Counter
    from app.selection.models import SelectionSchedule, Strategy

    client, app, admin, settings = context
    app.state.settings = replace(settings, selection_enabled=True, local_schedule_enabled=True, direct_rpa_enabled=True)
    macs = [station('mac', str(i), local='m'+str(i)) for i in range(1, 12)]
    wins = [station('win', str(i), local='w'+str(i)) for i in range(1, 12)]
    mock_shops(monkeypatch, wins+macs)
    now = int(time.time())
    plans = []
    with app.state.database.sessions.begin() as s:
        for shop in wins:
            s.add(response(shop))
        for i, shop in enumerate(macs):
            if i in (2,3,4):
                s.add(response(shop,age=0,copy=True))
                continue
            s.add(response(shop,failed=i>=8))
        for i,(total,hidden) in enumerate([(39,2),(11,7),(8,0),(27,0),(11,0)]):
            for n in range(total):
                name=str(uuid4())
                plans.append(Strategy(id=name,name=name,name_key=name,version=1,enabled=True,
                    auto_writeback=True,conditions=dict(platformShopId=str(i+1),industryId='7',
                    categoryIds=['999' if n<hidden else '101'],period='7d'),created_at=now,updated_at=now))
        s.add_all(plans)
        s.flush()
        for p in plans:
            s.add(SelectionSchedule(id=str(uuid4()),strategy_id=p.id,enabled=True,kind='daily',
                local_time='09:00',next_run_at=now+86400,created_at=now,updated_at=now))
    base='/api/v1/selection-categories'
    def check():
        result=client.get(base+'?includePlans=true',headers=admin)
        assert result.status_code==200
        assert len(result.json()['shops'])==11
        return Counter(item['state'] for item in result.json()['plans'])
    assert check()==dict(missing=46,matched=41,not_visible=9)
    def refresh():
        result=client.post(base+'/refresh',headers=admin)
        assert result.status_code==202
        return {v['platformShopId']:v['queryId'] for v in result.json()['shops'] if v['state']=='creating'}
    first=refresh()
    assert set(first)=={'3','4','5'} and refresh()==first
    assert check()==dict(creating=46,matched=41,not_visible=9)
    with app.state.database.sessions.begin() as s:
        for qid in first.values():
            row=s.get(SelectionDispatch,qid)
            assert row.device_id=='mac' and row.operation=='categories' and row.run_id is None
            row.center_task_id=str(uuid4())
            row.state='success'
            row.result={'data':category_tree()}
    assert check()==dict(matched=87,not_visible=9)
    assert refresh()=={}
    with app.state.database.sessions() as s:
        assert s.scalar(select(func.count()).select_from(SelectionSchedule).where(
            SelectionSchedule.next_run_at==now+86400))==96
        for model in (SelectionRun, SelectionWriteback, Candidate):
            assert not s.scalar(select(func.count()).select_from(model))


def test_bulk_refresh_preserves_busy_shop_and_retries_invalid_tree(context, monkeypatch):
    client, app, admin, settings = context
    app.state.settings=replace(settings, selection_enabled=True)
    busy, available=station('one'),station('two','999')
    mock_shops(monkeypatch,[busy,available])
    with app.state.database.sessions.begin() as s:
        job=response(busy)
        job.operation,job.state,job.result='rank','running',None
        s.add_all([job, response(available,tree={'nodes':'bad','industry_id':'7'})])
    url='/api/v1/selection-categories/refresh'
    assert client.post(url).status_code==401
    r=client.post(url,headers=admin)
    assert r.status_code==202
    assert {v['platformShopId']:v['state'] for v in r.json()['shops']}=={'123':'busy','999':'creating'}
    with app.state.database.sessions() as s:
        assert s.get(SelectionDispatch,job.id).state=='running'
        assert s.scalars(select(SelectionDispatch).where(SelectionDispatch.state=='creating')).one().device_id=='two'
