"""Exercise the persisted strategy state machine without a platform request."""
import asyncio
import time
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.config import Settings
from app.database import Database
from app.selection.basic import create_basic_request
from app.selection.center_client import EligibleShop
from app.selection.execution import choose_shop, create_run, new_dispatch, run_result
from app.selection.models import SelectionBasicItem, SelectionDispatch, SelectionItem, SelectionRun, Strategy
from app.selection.orchestrator import _advance, _advance_basic, _next_active_batch, tick
from app.selection.schemas import BasicSubmission
from app.selection.service import DomainError


_basic_requests = {}


@pytest.fixture
def state(tmp_path):
    settings = Settings(database_url=f"sqlite+pysqlite:///{(tmp_path / 'ops.db').as_posix()}",
                        state_dir=tmp_path, admin_token=None, recovery_key=None,
                        local_schema=True, selection_enabled=True, shop_interval_seconds=1, shop_interval_max_seconds=1,
                        compass_basic_shop_interval_seconds=1)
    database = Database(settings)
    database.initialize_local_schema()
    shop = EligibleShop(str(uuid4()), 'local-1', '123', '测试店')
    now, strategy_id = int(time.time()), str(uuid4())
    conditions = {'platformShopId': shop.platform_shop_id, 'industryId': '7', 'categoryIds': ['101'], 'period': '7d',
                  'brand': 'known', 'rankFrom': 1, 'rankTo': 10}
    with database.sessions.begin() as session:
        session.add(Strategy(id=strategy_id, name='测试', name_key='测试', conditions=conditions,
                             enabled=True, version=1, created_at=now, updated_at=now))
        session.add(SelectionDispatch(id=str(uuid4()), device_id=shop.device_id, local_shop_id=shop.local_shop_id,
            platform_shop_id=shop.platform_shop_id, operation='categories', request={'operation':'categories'},
            state='success', result={'data':category_tree()}, created_at=now-5, updated_at=now-5))
    with database.sessions() as session:
        run_id = create_run(session, settings, strategy_id, str(uuid4()), 1)['runId']
    yield database, settings, shop, run_id
    _basic_requests.pop(run_id, None)
    database.engine.dispose()


def legacy_inflight_run(state):
    database, _settings, _shop, run_id = state
    with database.sessions.begin() as session:
        run = session.get(SelectionRun, run_id)
        run.conditions = {key: value for key, value in run.conditions.items() if key != 'platformShopId'}


def advance(state, shops=None):
    database, settings, shop, run_id = state
    with database.sessions() as session:
        callback, ident = (_advance_basic, _basic_requests[run_id]) if run_id in _basic_requests else (_advance, run_id)
        callback(session, settings, ident, [shop] if shops is None else shops)


def finish(state, operation, data=None, *, code=None):
    database, _settings, _shop, run_id = state
    with database.sessions.begin() as session:
        query = select(SelectionDispatch).where(SelectionDispatch.run_id == run_id, SelectionDispatch.operation == operation,
            SelectionDispatch.state == ('success' if operation == 'categories' else 'creating'))
        step = session.scalars(query.order_by(SelectionDispatch.created_at.desc(), SelectionDispatch.id.desc())).first()
        assert step is not None
        step.state = 'failed' if code else 'success'
        if step.operation != 'categories':
            step.center_task_id = step.center_task_id or str(uuid4())
        step.error_code = code
        step.result = {'data': data} if data is not None else {'kind': 'douyin.compass_selection'}
        step.updated_at = int(time.time()) - 5
        return dict(step.request)


def category_tree():
    return {'industry_id': '7', 'nodes': [{'category_id': '7', 'name': '行业', 'children': [
        {'category_id': '101', 'name': '类目', 'children': []}]}]}


def test_rank_run_requires_existing_shop_category_tree_without_creating_category_task(state):
    database, _settings, shop, run_id = state
    with database.sessions.begin() as session:
        for row in session.scalars(select(SelectionDispatch).where(SelectionDispatch.operation == 'categories')).all():
            session.delete(row)
    advance(state, [shop])
    with database.sessions() as session:
        run = session.get(SelectionRun, run_id)
        assert (run.state, run.error_code) == ('failed', 'CATEGORY_CACHE_MISSING')
        assert not session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id)).all()


def test_strategy_fetches_rank_only_without_adding_candidates(state):
    database, _settings, _shop, run_id = state
    advance(state)
    finish(state, 'categories', category_tree())
    advance(state)
    rank_request = finish(state, 'rank', {'page_result': {'page_no': 1, 'page_size': 10, 'total': 1},
        'data_result': [{'product_info': {'id': '1000000000000000001', 'rank': 1, 'leaf_category_id': '101'}}]})
    assert rank_request['industry_id'] == '7' and rank_request['category_id'] == '101'
    assert rank_request['brand_type'] == '1' and rank_request['date_type'] == '21'
    advance(state)
    with database.sessions() as session:
        result = run_result(session, run_id)
        assert result['state'] == 'succeeded'
        assert result['actualDateRange'] == {'beginDate': rank_request['begin_date'], 'endDate': rank_request['end_date']}
        assert result['items'][0]['basicState'] == 'not_requested' and result['items'][0]['basicData'] is None
        assert not session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic')).all()
        from app.selection.models import Candidate
        assert session.scalars(select(Candidate)).all() == []


def test_empty_seven_day_rank_uses_existing_previous_day_fallback_once(state):
    database, _settings, _shop, run_id = state
    advance(state)
    finish(state, 'categories', category_tree())
    advance(state)
    primary = finish(state, 'rank', {'page_result': {'page_no': 1, 'page_size': 10, 'total': 0}, 'data_result': []})
    advance(state)
    backup = finish(state, 'rank', {'page_result': {'page_no': 1, 'page_size': 10, 'total': 0}, 'data_result': []})
    assert backup['begin_date'] != primary['begin_date']
    advance(state)
    with database.sessions() as session:
        assert session.get(SelectionRun, run_id).state == 'succeeded'
        assert run_result(session, run_id)['actualDateRange'] == {
            'beginDate': backup['begin_date'], 'endDate': backup['end_date']}
        assert len(session.scalars(select(SelectionDispatch).where(SelectionDispatch.operation == 'rank')).all()) == 2


def test_successful_fallback_reports_its_real_dates_and_keeps_failed_attempt_for_audit(state):
    database, _settings, _shop, run_id = state
    with database.sessions.begin() as session:
        run = session.get(SelectionRun, run_id)
        run.conditions = {**run.conditions, 'brand': 'all'}
    advance(state)
    finish(state, 'categories', category_tree())
    advance(state)
    primary = finish(state, 'rank', code='PLATFORM_BUSINESS_REJECTED')
    with database.sessions.begin() as session:
        failure = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'rank', SelectionDispatch.state == 'failed')).one()
        failure.result = {'platform_code': 621000704}
    advance(state)
    backup = finish(state, 'rank', {'page_result': {'page_no': 1, 'page_size': 10, 'total': 0}, 'data_result': []})
    advance(state)
    with database.sessions() as session:
        result = run_result(session, run_id)
        assert result['state'] == 'succeeded'
        assert result['actualDateRange'] == {'beginDate': backup['begin_date'], 'endDate': backup['end_date']}
        assert backup['begin_date'] != primary['begin_date']
        assert result['errorDetails'][0]['platformCode'] == 621000704


@pytest.mark.parametrize('direct', [False, True])
def test_621_waits_then_retries_once_on_the_same_shop_and_exact_scope(state, direct):
    database, settings, shop, run_id = state
    state = (database, replace(settings, direct_rpa_enabled=direct), shop, run_id)
    advance(state)
    finish(state, 'categories', category_tree())
    advance(state)
    original = finish(state, 'rank', code='PLATFORM_BUSINESS_REJECTED')
    with database.sessions.begin() as session:
        failure = session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.run_id == run_id, SelectionDispatch.operation == 'rank')).one()
        failure.result, failure.updated_at = {'platform_code': 621000704}, int(time.time())

    advance(state)
    with database.sessions() as session:
        assert (session.get(SelectionRun, run_id).state, session.get(SelectionRun, run_id).error_code) == (
            'running', 'PLATFORM_RETRY_PENDING')
        assert len(session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.run_id == run_id, SelectionDispatch.operation == 'rank')).all()) == 1

    with database.sessions.begin() as session:
        failure = session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.run_id == run_id, SelectionDispatch.operation == 'rank')).one()
        failure.updated_at = int(time.time()) - 121
    advance(state)
    advance(state)  # A second scanner pass cannot issue another active request.
    with database.sessions() as session:
        steps = session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.run_id == run_id, SelectionDispatch.operation == 'rank')).all()
        assert len(steps) == 2
        retry = next(step for step in steps if step.state == 'creating')
        assert retry.execution_owner == ('direct' if direct else 'legacy')
        assert (retry.device_id, retry.local_shop_id, retry.platform_shop_id) == (
            shop.device_id, shop.local_shop_id, shop.platform_shop_id)
        assert {k: v for k, v in retry.request.items() if k != 'correlation_id'} == {
            k: v for k, v in original.items() if k != 'correlation_id'}

    finish(state, 'rank', {'page_result': {'page_no': 1, 'page_size': 10, 'total': 1},
        'data_result': [{'product_info': {'id': '123456789', 'rank': 1}}]})
    advance(state)
    with database.sessions() as session:
        result = run_result(session, run_id)
        assert result['state'] == 'succeeded'
        assert result['actualDateRange'] == {'beginDate': original['begin_date'], 'endDate': original['end_date']}


def test_repeated_621_is_reported_without_a_third_attempt(state):
    database, _settings, _shop, run_id = state
    advance(state)
    finish(state, 'categories', category_tree())
    advance(state)
    finish(state, 'rank', code='PLATFORM_BUSINESS_REJECTED')
    with database.sessions.begin() as session:
        failure = session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.run_id == run_id, SelectionDispatch.operation == 'rank')).one()
        failure.result, failure.updated_at = {'platform_code': '621000704'}, int(time.time()) - 121
    advance(state)
    finish(state, 'rank', code='PLATFORM_BUSINESS_REJECTED')
    with database.sessions.begin() as session:
        failures = session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.run_id == run_id, SelectionDispatch.operation == 'rank')).all()
        next(step for step in failures if step.result.get('platform_code') is None).result = {'platform_code': 621000704}
    advance(state)
    with database.sessions() as session:
        assert (session.get(SelectionRun, run_id).state, session.get(SelectionRun, run_id).error_code) == (
            'failed', 'PLATFORM_BUSINESS_REJECTED')
        assert len(session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.run_id == run_id, SelectionDispatch.operation == 'rank')).all()) == 2


def test_621_wait_has_a_deadline_even_when_the_shop_is_unavailable(state):
    database, _settings, _shop, run_id = state
    advance(state)
    finish(state, 'categories', category_tree())
    advance(state)
    finish(state, 'rank', code='PLATFORM_BUSINESS_REJECTED')
    with database.sessions.begin() as session:
        failure = session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.run_id == run_id, SelectionDispatch.operation == 'rank')).one()
        failure.result, failure.updated_at = {'platform_code': 621000704}, int(time.time()) - 901
    advance(state, [])
    with database.sessions() as session:
        run = session.get(SelectionRun, run_id)
        assert (run.state, run.error_code) == ('failed', 'PLATFORM_BUSINESS_REJECTED')
        assert len(session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.run_id == run_id, SelectionDispatch.operation == 'rank')).all()) == 1


def test_621_wait_deadline_survives_unselected_shop_going_offline(state):
    legacy_inflight_run(state)
    database, _settings, shop, run_id = state
    advance(state, [shop])
    finish(state, 'categories', category_tree())
    advance(state, [shop])
    finish(state, 'rank', code='PLATFORM_BUSINESS_REJECTED')
    with database.sessions.begin() as session:
        failure = session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.run_id == run_id, SelectionDispatch.operation == 'rank')).one()
        failure.result, failure.updated_at = {'platform_code': 621000704}, int(time.time())
    advance(state, [shop])
    with database.sessions.begin() as session:
        assert session.get(SelectionRun, run_id).error_code == 'PLATFORM_RETRY_PENDING'
        failure = session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.run_id == run_id, SelectionDispatch.operation == 'rank')).one()
        failure.updated_at = int(time.time()) - 901
    advance(state, [])
    with database.sessions() as session:
        assert (session.get(SelectionRun, run_id).state, session.get(SelectionRun, run_id).error_code) == (
            'failed', 'PLATFORM_BUSINESS_REJECTED')


def test_other_platform_rejections_do_not_use_621_retry(state):
    database, _settings, _shop, run_id = state
    advance(state)
    finish(state, 'categories', category_tree())
    advance(state)
    finish(state, 'rank', code='PLATFORM_BUSINESS_REJECTED')
    with database.sessions.begin() as session:
        failure = session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.run_id == run_id, SelectionDispatch.operation == 'rank')).one()
        failure.result = {'platform_code': 600002}
    advance(state)
    with database.sessions() as session:
        run = session.get(SelectionRun, run_id)
        assert (run.state, run.error_code) == ('failed', 'PLATFORM_BUSINESS_REJECTED')
        assert len(session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.run_id == run_id, SelectionDispatch.operation == 'rank')).all()) == 1


def test_621_keeps_existing_other_shop_failover_when_no_shop_is_selected(state):
    legacy_inflight_run(state)
    database, _settings, shop, run_id = state
    other = EligibleShop(str(uuid4()), 'local-2', '456', '另一家店')
    with database.sessions.begin() as session:
        now = int(time.time())
        session.add(SelectionDispatch(id=str(uuid4()), device_id=other.device_id, local_shop_id=other.local_shop_id,
            platform_shop_id=other.platform_shop_id, operation='categories', request={'operation': 'categories'},
            state='success', result={'data': category_tree()}, created_at=now-5, updated_at=now-5))
    advance(state, [shop])
    finish(state, 'categories', category_tree())
    advance(state, [shop])
    finish(state, 'rank', code='PLATFORM_BUSINESS_REJECTED')
    with database.sessions.begin() as session:
        failure = session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.run_id == run_id, SelectionDispatch.operation == 'rank')).one()
        failure.result = {'platform_code': 621000704}
    advance(state, [shop, other])
    with database.sessions() as session:
        cached = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'categories', SelectionDispatch.platform_shop_id == other.platform_shop_id)).one()
        assert cached.state == 'success'
        cached.created_at, cached.updated_at = int(time.time()) + 1, int(time.time()) - 5
        session.commit()
    advance(state, [shop, other])
    with database.sessions() as session:
        retry = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'rank', SelectionDispatch.state == 'creating')).one()
        assert retry.platform_shop_id == other.platform_shop_id


@pytest.mark.parametrize('outcome', ['success', 'empty', 'rejected'])
def test_explicit_date_reaches_rank_and_never_silently_uses_another_window(state, outcome):
    database, settings, shop, existing_run = state
    end_date = datetime.now(ZoneInfo('Asia/Shanghai')).date() - timedelta(days=2)
    with database.sessions() as session:
        original = session.get(SelectionRun, existing_run)
        run_id = create_run(session, settings, original.strategy_id, str(uuid4()), original.strategy_version,
                            end_date=end_date)['runId']
    dated_state = (database, settings, shop, run_id)
    advance(dated_state)
    finish(dated_state, 'categories', category_tree())
    advance(dated_state)
    data = {'page_result': {'page_no':1, 'page_size':10, 'total':1 if outcome == 'success' else 0},
            'data_result': [{'product_info': {'id':'123456789', 'rank':1}}] if outcome == 'success' else []}
    request = finish(dated_state, 'rank', data if outcome != 'rejected' else None,
                     code='PLATFORM_BUSINESS_REJECTED' if outcome == 'rejected' else None)
    assert request['begin_date'] == (end_date - timedelta(days=6)).strftime('%Y/%m/%d 00:00:00')
    assert request['end_date'] == end_date.strftime('%Y/%m/%d 00:00:00')
    if outcome == 'rejected':
        with database.sessions.begin() as session:
            failure = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
                SelectionDispatch.operation == 'rank')).one()
            failure.result, failure.updated_at = {'platform_code':621000704}, int(time.time()) - 121
    advance(dated_state)
    if outcome == 'rejected':
        retry = finish(dated_state, 'rank', code='PLATFORM_BUSINESS_REJECTED')
        assert (retry['begin_date'], retry['end_date']) == (request['begin_date'], request['end_date'])
        with database.sessions.begin() as session:
            failures = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
                SelectionDispatch.operation == 'rank', SelectionDispatch.state == 'failed')).all()
            next(step for step in failures if step.result.get('platform_code') is None).result = {'platform_code':621000704}
        advance(dated_state)
    with database.sessions() as session:
        result = run_result(session, run_id)
        assert result['state'] == ('failed' if outcome == 'rejected' else 'succeeded')
        assert len(session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
                                                                  SelectionDispatch.operation == 'rank')).all()) == (2 if outcome == 'rejected' else 1)
        if outcome != 'rejected':
            assert result['actualDateRange'] == {'beginDate':request['begin_date'], 'endDate':request['end_date']}


def test_different_shops_on_a_device_can_dispatch_but_same_shop_cannot(state):
    database, _settings, shop, _run_id = state
    with database.sessions() as session:
        new_dispatch(session, shop, 'categories', {})
    with database.sessions() as session:
        new_dispatch(session, EligibleShop(shop.device_id, 'other', 'different', ''), 'rank', {})
    with database.sessions() as session:
        with pytest.raises(DomainError) as duplicate_shop:
            new_dispatch(session, EligibleShop(str(uuid4()), 'other', shop.platform_shop_id, ''), 'categories', {})
        assert duplicate_shop.value.status == 409


def test_five_different_shops_per_device_and_other_devices_remain_eligible(state):
    database, _settings, shop, _run_id = state
    shops = [EligibleShop(shop.device_id, f'local-{i}', f'platform-{i}', '') for i in range(6)]
    other_device = EligibleShop(str(uuid4()), 'other', 'other-platform', '')
    with database.sessions() as session:
        for current in shops[:5]:
            assert choose_shop(session, [current], interval=30, interval_max=60) == current
            new_dispatch(session, current, 'rank', {})
        assert choose_shop(session, [shops[5]], interval=30, interval_max=60) is None
        assert choose_shop(session, [other_device], interval=30, interval_max=60) == other_device


def test_one_hundred_waiting_runs_are_rotated_without_starvation(state):
    database, _settings, _shop, _run_id = state
    ids = set()
    with database.sessions.begin() as session:
        for index in range(100):
            identifier = str(uuid4())
            ids.add(identifier)
            session.add(SelectionRun(id=identifier, submission_key=str(uuid4()), strategy_id=None,
                strategy_version=None, conditions={}, state='queued', created_at=1000 + index, updated_at=1000 + index))
    scheduler = SimpleNamespace()
    visited = []
    with database.sessions() as session:
        for _ in range(5):
            visited.extend(_next_active_batch(session, SelectionRun, scheduler, 'run_cursor'))
    assert set(visited) == ids and len(visited) == 100


def test_new_rank_dispatch_is_submitted_in_the_same_scheduler_tick(state, monkeypatch):
    database, settings, shop, run_id = state
    calls = []
    class Center:
        def __init__(self, *args, **kwargs): pass
        async def available_shops(self): return [shop]
        async def submit(self, target, params):
            calls.append((target.platform_shop_id, params['operation']))
            return {'task_id':str(uuid4()), 'target_device_id':target.device_id,
                    'skill_id':'douyin.compass_selection'}
    monkeypatch.setattr('app.selection.orchestrator.CenterClient', Center)
    app = SimpleNamespace(state=SimpleNamespace(settings=settings, database=database))
    asyncio.run(tick(app))  # attach the existing category tree
    asyncio.run(tick(app))  # create and submit the first rank page
    with database.sessions() as session:
        row = session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.run_id == run_id, SelectionDispatch.operation == 'rank')).one()
        assert row.state == 'pending' and row.center_task_id is not None
    assert calls == [(shop.platform_shop_id, 'rank')]


def test_same_run_pagination_uses_short_interval_other_tasks_long_interval(state, monkeypatch):
    database, _settings, shop, run_id = state
    now = 1000
    monkeypatch.setattr('app.selection.execution.time.time', lambda: now)
    with database.sessions.begin() as session:
        session.add(SelectionDispatch(id=str(uuid4()), run_id=run_id, center_task_id=str(uuid4()),
            device_id=shop.device_id, local_shop_id=shop.local_shop_id, platform_shop_id=shop.platform_shop_id,
            operation='rank', request={'operation':'rank','page_no':1}, state='processed',
            created_at=now, updated_at=now))
    def available_at(current, *, page, run):
        monkeypatch.setattr('app.selection.execution.time.time', lambda: current)
        with database.sessions() as session:
            return choose_shop(session, [shop], interval=30, interval_max=60,
                               run_id=run, page_no=page) is not None
    assert not available_at(now + 3, page=2, run=run_id)
    assert available_at(now + 6, page=2, run=run_id)
    assert not available_at(now + 30, page=2, run=str(uuid4()))
    assert available_at(now + 60, page=2, run=str(uuid4()))


def test_category_mismatch_fails_without_rank_request(state):
    database, _settings, _shop, run_id = state
    advance(state)
    finish(state, 'categories', {'industry_id': '7', 'nodes': []})
    advance(state)
    with database.sessions() as session:
        run = session.get(SelectionRun, run_id)
        assert (run.state, run.error_code) == ('failed', 'CATEGORY_PATH_UNCONFIRMED')
        assert not session.scalars(select(SelectionDispatch).where(SelectionDispatch.operation == 'rank')).all()


def test_offline_category_worker_uses_other_shops_cached_tree_without_category_task(state):
    legacy_inflight_run(state)
    database, _settings, shop, run_id = state
    other = EligibleShop(str(uuid4()), 'local-2', '456', '另一家店')
    with database.sessions.begin() as session:
        now = int(time.time())
        session.add(SelectionDispatch(id=str(uuid4()), device_id=other.device_id, local_shop_id=other.local_shop_id,
            platform_shop_id=other.platform_shop_id, operation='categories', request={'operation':'categories'},
            state='success', result={'data':category_tree()}, created_at=now-5, updated_at=now-5))
    advance(state)
    finish(state, 'categories', category_tree())
    advance(state, [other])
    with database.sessions() as session:
        cached = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'categories', SelectionDispatch.platform_shop_id == other.platform_shop_id)).one()
        assert cached.state == 'success'
        assert not session.scalars(select(SelectionDispatch).where(SelectionDispatch.operation == 'rank')).all()
        cached.created_at = int(time.time()) + 1
        cached.updated_at = int(time.time()) - 5
        session.commit()
    advance(state, [other])
    with database.sessions() as session:
        pending = session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.run_id == run_id, SelectionDispatch.state == 'creating')).one()
        assert (pending.operation, pending.platform_shop_id) == ('rank', other.platform_shop_id)


def test_selected_shop_scopes_categories_and_rank_but_basic_can_use_another_shop(state):
    database, _settings, shop, run_id = state
    other = EligibleShop(str(uuid4()), 'local-other', '456', '另一家店')
    with database.sessions.begin() as session:
        run = session.get(SelectionRun, run_id)
        run.conditions = {**run.conditions, 'platformShopId': shop.platform_shop_id}
    advance(state, [other])
    with database.sessions() as session:
        run = session.get(SelectionRun, run_id)
        assert run.error_code == 'SELECTED_SHOP_UNAVAILABLE'
        assert not session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id)).all()
    advance(state, [other, shop])
    with database.sessions() as session:
        step = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'categories')).one()
        assert step.platform_shop_id == shop.platform_shop_id
    finish(state, 'categories', category_tree())
    advance(state, [other, shop])
    with database.sessions() as session:
        step = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'rank')).one()
        assert step.platform_shop_id == shop.platform_shop_id
    finish(state, 'rank', {'page_result': {'page_no': 1, 'page_size': 10, 'total': 1},
        'data_result': [{'product_info': {'id': '1000000000000000001', 'rank': 1, 'leaf_category_id': '101'}}]})
    advance(state, [other, shop])
    request_basics(state)
    advance(state, [other, shop])
    with database.sessions() as session:
        basic = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic')).one()
        assert basic.platform_shop_id == other.platform_shop_id


def request_basics(state):
    database, settings, _shop, run_id = state
    with database.sessions() as session:
        ids = list(session.scalars(select(SelectionItem.product_id).where(SelectionItem.run_id == run_id)))
        result = create_basic_request(session, settings, BasicSubmission(productIds=ids, runId=run_id))
        _basic_requests[run_id] = result['basicRequestId']


def ready_basic_items(state, count):
    advance(state)
    finish(state, 'categories', category_tree())
    advance(state)
    finish(state, 'rank', {'page_result': {'page_no': 1, 'page_size': 10, 'total': count},
        'data_result': [{'product_info': {'id': str(1000000000000000000 + i), 'rank': i + 1,
                                         'leaf_category_id': '101'}} for i in range(count)]})
    advance(state)
    request_basics(state)


def test_basic_uses_five_shops_on_one_device_without_duplicate_products(state):
    database, _settings, main, run_id = state
    shops = [EligibleShop(main.device_id, f'local-{i}', f'shop-{i}', f'shop {i}') for i in range(5)]
    ready_basic_items(state, 10)
    # One dispatcher pass must fill the device slots; waiting for several
    # ticks can prevent short real platform requests from overlapping.
    advance(state, shops)
    with database.sessions() as session:
        active = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic', SelectionDispatch.state == 'creating')).all()
        assert len(active) == 5
        assert len({step.platform_shop_id for step in active}) == 5
        assert len({step.request['product_id'] for step in active}) == 5
        assert {step.device_id for step in active} == {main.device_id}
        for step in active:
            step.state = 'success'
            step.result = {'data': {'product_id': step.request['product_id']}}
            step.updated_at = int(time.time()) - 5
        session.commit()
    advance(state, shops)
    with database.sessions() as session:
        steps = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic')).all()
        assert len(steps) == 10
        assert len({step.request['product_id'] for step in steps}) == 10
        assert sum(step.state == 'processed' for step in steps) == 5


def test_basic_session_failure_reassigns_and_excludes_store_for_the_run(state):
    database, settings, main, run_id = state
    shops = [EligibleShop(main.device_id, f'local-{i}', f'shop-{i}', f'shop {i}') for i in range(3)]
    ready_basic_items(state, 2)
    # Keep one slot for the first pass so another item is still waiting when
    # the expired session is observed.
    with database.sessions() as session:
        _advance_basic(session, replace(settings, compass_basic_device_limit=1), _basic_requests[run_id], shops)
    with database.sessions.begin() as session:
        first = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic')).one()
        failed_shop, product = first.platform_shop_id, first.request['product_id']
        first.state, first.error_code, first.updated_at = 'failed', 'SHOP_SESSION_EXPIRED', int(time.time()) - 5
    advance(state, shops)
    with database.sessions() as session:
        active = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic', SelectionDispatch.state == 'creating')).all()
        assert len(active) == 2
        assert all(step.platform_shop_id != failed_shop for step in active)
        assert product in {step.request['product_id'] for step in active}


def test_basic_platform_rejection_is_not_guessed_to_be_a_permission_failure(state):
    database, _settings, main, run_id = state
    shops = [EligibleShop(main.device_id, f'local-{i}', f'shop-{i}', f'shop {i}') for i in range(2)]
    ready_basic_items(state, 1)
    advance(state, shops)
    finish(state, 'basic', code='PLATFORM_BUSINESS_REJECTED')
    advance(state, shops)
    with database.sessions() as session:
        assert session.scalars(select(SelectionItem).where(SelectionItem.run_id == run_id)).one().basic_state == 'failed'
        assert len(session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic')).all()) == 1


def test_unexplained_600002_tries_another_shop_without_blacklisting_category(state):
    database, settings, main, run_id = state
    shops = [EligibleShop(main.device_id, f'local-{i}', f'shop-{i}', f'shop {i}') for i in range(2)]
    ready_basic_items(state, 2)
    with database.sessions() as session:
        _advance_basic(session, replace(settings, compass_basic_device_limit=1), _basic_requests[run_id], shops)
    with database.sessions.begin() as session:
        first = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic')).one()
        failed_shop, product = first.platform_shop_id, first.request['product_id']
        first.state, first.error_code, first.error_message = 'failed', 'PLATFORM_BUSINESS_REJECTED', '设备选品未完成'
        first.result = {'kind': 'douyin.compass_selection', 'platform_code': 600002}
        first.updated_at = int(time.time()) - 5
    advance(state, shops)
    with database.sessions.begin() as session:
        active = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic', SelectionDispatch.state == 'creating')).all()
        assert len(active) == 2
        retry = next(step for step in active if step.request['product_id'] == product)
        other = next(step for step in active if step.request['product_id'] != product)
        assert retry.platform_shop_id != failed_shop
        assert other.platform_shop_id == failed_shop
        retry.state = 'success'
        retry.result = {'data': {'product_id': product, 'first_on_shelf_time': '2026-01-01'}}
        retry.updated_at = int(time.time()) - 5
    advance(state, shops)
    with database.sessions() as session:
        item = session.scalars(select(SelectionBasicItem).where(
            SelectionBasicItem.request_id == _basic_requests[run_id], SelectionBasicItem.product_id == product)).one()
        assert item.state == 'success' and item.data['first_on_shelf_time'] == '2026-01-01'


def test_unexplained_600002_redispatch_is_bounded(state):
    database, _settings, main, run_id = state
    shops = [EligibleShop(main.device_id, f'local-{i}', f'shop-{i}', f'shop {i}') for i in range(6)]
    ready_basic_items(state, 1)
    for _ in range(4):
        advance(state, shops)
        with database.sessions.begin() as session:
            current = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
                SelectionDispatch.operation == 'basic', SelectionDispatch.state == 'creating')).one()
            current.state, current.error_code, current.error_message = 'failed', 'PLATFORM_BUSINESS_REJECTED', '设备选品未完成'
            current.result = {'kind': 'douyin.compass_selection', 'platform_code': '600002'}
            current.updated_at = int(time.time()) - 5
    advance(state, shops)
    with database.sessions() as session:
        attempts = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic')).all()
        assert len(attempts) == 4
        assert len({step.platform_shop_id for step in attempts}) == 4
        item = session.scalars(select(SelectionBasicItem).where(SelectionBasicItem.request_id == _basic_requests[run_id])).one()
        assert item.state == 'failed' and item.error_code == 'PLATFORM_BUSINESS_REJECTED'


def test_explicit_permission_denial_does_not_block_other_categories(state):
    database, settings, main, run_id = state
    shops = [EligibleShop(main.device_id, f'local-{i}', f'shop-{i}', f'shop {i}') for i in range(2)]
    ready_basic_items(state, 2)
    with database.sessions() as session:
        _advance_basic(session, replace(settings, compass_basic_device_limit=1), _basic_requests[run_id], shops)
    with database.sessions.begin() as session:
        first = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic')).one()
        failed_shop, failed_product = first.platform_shop_id, first.request['product_id']
        first.state, first.error_code = 'failed', 'PLATFORM_BUSINESS_REJECTED'
        first.error_message = '平台返回无权限'
        first.result = {'kind': 'douyin.compass_selection', 'platform_code': 600002}
        first.updated_at = int(time.time()) - 5
        other = session.scalars(select(SelectionItem).where(SelectionItem.run_id == run_id,
            SelectionItem.product_id != failed_product)).one()
        other.rank_data = {**other.rank_data, 'product_info': {**other.rank_data['product_info'], 'leaf_category_id': '102'}}
        session.scalars(select(SelectionBasicItem).where(SelectionBasicItem.request_id == _basic_requests[run_id],
            SelectionBasicItem.product_id == other.product_id)).one().category_id = '102'
    advance(state, shops)
    with database.sessions() as session:
        active = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic', SelectionDispatch.state == 'creating')).all()
        assert len(active) == 2
        retry = next(step for step in active if step.request['product_id'] == failed_product)
        other = next(step for step in active if step.request['product_id'] != failed_product)
        assert retry.platform_shop_id != failed_shop
        assert other.platform_shop_id == failed_shop


def test_permission_denial_skips_same_category_only_for_current_run(state):
    database, settings, main, run_id = state
    shops = [EligibleShop(main.device_id, f'local-{i}', f'shop-{i}', f'shop {i}') for i in range(2)]
    ready_basic_items(state, 2)
    with database.sessions() as session:
        _advance_basic(session, replace(settings, compass_basic_device_limit=1), _basic_requests[run_id], shops)
    with database.sessions.begin() as session:
        first = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic')).one()
        failed_shop = first.platform_shop_id
        first.state, first.error_code = 'failed', 'PLATFORM_BUSINESS_REJECTED'
        first.error_message, first.result = '平台返回无权限', {'kind': 'douyin.compass_selection', 'platform_code': 600002}
        first.updated_at = int(time.time()) - 5
    advance(state, shops)
    with database.sessions.begin() as session:
        active = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic', SelectionDispatch.state == 'creating')).all()
        assert len(active) == 1 and active[0].platform_shop_id != failed_shop
        active[0].state = 'success'
        active[0].result = {'data': {'product_id': active[0].request['product_id']}}
        active[0].updated_at = int(time.time()) - 5
    advance(state, shops)
    with database.sessions.begin() as session:
        active = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic', SelectionDispatch.state == 'creating')).all()
        assert len(active) == 1 and active[0].platform_shop_id != failed_shop
        active[0].state = 'success'
        active[0].result = {'data': {'product_id': active[0].request['product_id']}}
        active[0].updated_at = int(time.time()) - 5
    advance(state, shops)
    with database.sessions.begin() as session:
        prior = session.get(SelectionRun, run_id)
        for step in session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
                SelectionDispatch.operation == 'categories', SelectionDispatch.state == 'success')).all():
            step.updated_at = int(time.time()) - 90000
        next_id = create_run(session, settings, prior.strategy_id, str(uuid4()), prior.strategy_version)['runId']
    next_state = (database, replace(settings, compass_basic_cache_seconds=0), main, next_id)
    ready_basic_items(next_state, 1)
    advance(next_state, [next(shop for shop in shops if shop.platform_shop_id == failed_shop)])
    with database.sessions() as session:
        next_step = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == next_id,
            SelectionDispatch.operation == 'basic', SelectionDispatch.state == 'creating')).one()
        assert next_step.platform_shop_id == failed_shop


def test_verified_permission_code_reassigns_without_changing_original_error(state):
    database, settings, main, run_id = state
    shops = [EligibleShop(main.device_id, f'local-{i}', f'shop-{i}', f'shop {i}') for i in range(2)]
    ready_basic_items(state, 1)
    advance(state, shops)
    with database.sessions.begin() as session:
        first = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic')).one()
        first_shop = first.platform_shop_id
        first.state, first.error_code = 'failed', 'PLATFORM_BUSINESS_REJECTED'
        first.result = {'kind': 'douyin.compass_selection', 'platform_code': 'fixture-permission'}
        first.updated_at = int(time.time()) - 5
    configured = replace(settings, compass_basic_permission_codes=('fixture-permission',))
    with database.sessions() as session:
        _advance_basic(session, configured, _basic_requests[run_id], shops)
        steps = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic')).all()
        failed = next(step for step in steps if step.state == 'failed')
        retry = next(step for step in steps if step.state == 'creating')
        assert retry.platform_shop_id != first_shop
        assert failed.error_code == 'PLATFORM_BUSINESS_REJECTED'
        assert failed.result['platform_code'] == 'fixture-permission'


def test_basic_redispatch_is_bounded_to_three_after_initial_attempt(state):
    database, _settings, main, run_id = state
    shops = [EligibleShop(main.device_id, f'local-{i}', f'shop-{i}', f'shop {i}') for i in range(6)]
    ready_basic_items(state, 1)
    for _ in range(4):
        advance(state, shops)
        finish(state, 'basic', code='RPA_SESSION_UNAVAILABLE')
    advance(state, shops)
    with database.sessions() as session:
        attempts = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'basic')).all()
        assert len(attempts) == 4
        assert len({step.platform_shop_id for step in attempts}) == 4
        assert session.scalars(select(SelectionItem).where(SelectionItem.run_id == run_id)).one().basic_state == 'failed'


def test_basic_shop_cooldown_starts_from_last_completion(state):
    database, _settings, shop, _run_id = state
    now = int(time.time())
    with database.sessions.begin() as session:
        for step in session.scalars(select(SelectionDispatch).where(SelectionDispatch.operation == 'categories')).all():
            step.updated_at = now - 60
        session.add(SelectionDispatch(id=str(uuid4()), device_id=shop.device_id, local_shop_id=shop.local_shop_id,
            platform_shop_id=shop.platform_shop_id, operation='basic', request={'operation': 'basic'},
            center_task_id=str(uuid4()), state='success', created_at=now - 60, updated_at=now))
    with database.sessions() as session:
        assert choose_shop(session, [shop], interval=30, basic=True) is None
        step = session.scalars(select(SelectionDispatch).where(SelectionDispatch.operation == 'basic')).one()
        step.updated_at = now - 31
        session.commit()
        assert choose_shop(session, [shop], interval=30, basic=True) == shop


def test_disabled_strategy_rejects_new_manual_runs_but_preserves_idempotency(state):
    database, settings, _shop, run_id = state
    with database.sessions.begin() as session:
        run = session.get(SelectionRun, run_id)
        strategy = session.get(Strategy, run.strategy_id)
        strategy.enabled = False
        strategy_id, original_key = strategy.id, run.submission_key
    with database.sessions() as session:
        assert create_run(session, settings, strategy_id, original_key, 1)['runId'] == run_id
        with pytest.raises(DomainError) as error:
            create_run(session, settings, strategy_id, str(uuid4()), 1)
        assert error.value.status == 409


def test_category_query_targets_only_selected_shop_and_exposes_safe_failure(state, monkeypatch):
    import asyncio
    from app.selection import execution
    database, settings, shop, _run_id = state
    other = EligibleShop(str(uuid4()), 'local-2', '456', '另一家店')
    class FakeCenter:
        def __init__(self, *_args, **_kwargs): pass
        async def available_shops(self): return [other, shop]
    monkeypatch.setattr(execution, 'CenterClient', FakeCenter)
    with database.sessions() as session:
        with pytest.raises(DomainError) as error:
            asyncio.run(execution.create_categories(session, settings, platform_shop_id='not-mapped'))
        assert error.value.status == 409
        result = asyncio.run(execution.create_categories(session, settings, platform_shop_id=shop.platform_shop_id))
        dispatch = session.get(SelectionDispatch, result['queryId'])
        assert dispatch.platform_shop_id == shop.platform_shop_id
        dispatch.state, dispatch.error_code = 'failed', 'PLATFORM_BUSINESS_REJECTED'
        dispatch.result = {'kind': 'douyin.compass_selection', 'platform_code': 100704}
        session.commit()
        assert execution.categories_result(session, dispatch.id)['platformCode'] == 100704


def test_legacy_strategy_must_choose_shop_before_a_new_run(state):
    database, settings, _shop, run_id = state
    with database.sessions.begin() as session:
        run = session.get(SelectionRun, run_id)
        strategy = session.get(Strategy, run.strategy_id)
        strategy.conditions = {key: value for key, value in strategy.conditions.items() if key != 'platformShopId'}
        strategy_id = strategy.id
    with database.sessions() as session:
        with pytest.raises(DomainError) as error:
            create_run(session, settings, strategy_id, str(uuid4()), 1)
        assert error.value.status == 409
        assert error.value.message == '请先为策略选择店铺'
