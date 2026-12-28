"""Exercise tomorrow's scheduled shop selection without sending platform requests."""
import asyncio
from dataclasses import replace
from datetime import UTC, datetime
import time
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from app.config import settings_from_environment
from app.selection.center_client import CenterClient
from app.selection.execution import create_run, new_dispatch, run_result
from app.selection.models import SelectionDispatch, SelectionRun, SelectionSchedule, SelectionScheduleRun, Strategy
from app.selection.schedules import trigger_once
from test_selection_category_catalog import response
from test_selection_execution import advance, category_tree, state


def test_device_scope_only_affects_compass(monkeypatch, state):
    db, settings, mac, _ = state
    windows = str(uuid4())
    monkeypatch.setenv('OPS_COMPASS_DEVICE_ID', 'wrong')
    with pytest.raises(ValueError):
        settings_from_environment()
    monkeypatch.setenv('OPS_COMPASS_DEVICE_ID', mac.device_id.upper())
    settings = replace(settings, center_origin='https://center.test', center_token='test',
                       native_workstation_operations_enabled=True, direct_rpa_enabled=True,
                       compass_device_id=settings_from_environment().compass_device_id)
    online = True

    def center(request):
        if request.url.path.endswith('/devices'):
            now = datetime.now(UTC).isoformat()
            return httpx.Response(200, json={'items': [
                dict(device_id=device, enabled=True,
                     workstation_runtime=dict(app_version='0.6.0', last_seen_at=now,
                         connection_status='online' if online or device == windows else 'offline'),
                     worker_runtime=dict(worker_version='0.5.31', last_seen_at=now, connection_status='online'))
                for device in (windows, mac.device_id)]})
        if request.url.path.endswith('/skill-capabilities'):
            kind = 'rpa' if request.url.params.get('executor_kind') == 'workstation' else 'python'
            return httpx.Response(200, json=[dict(skill_id=skill, version='1.1.0', classification='business',
                runtime=kind) for skill in ('douyin.compass_selection', 'douyin.merchant_products')])
        return httpx.Response(200, json=dict(available=True, shops=[dict(local_shop_id='a', platform_shop_id='123',
            platform='douyin', session_status='valid', compass_session_verified=True)]))

    client = CenterClient(settings, transport=httpx.MockTransport(center))
    assert [s.device_id for s in asyncio.run(client.available_shops())] == [mac.device_id]
    online = False
    assert asyncio.run(client.available_shops()) == []
    assert {s.device_id for s in asyncio.run(client.mapped_shops(skill_id='douyin.merchant_products',
                                                                 require_compass=False))} == {mac.device_id, windows}


def scheduled(state, *, visible=False):
    db, settings, original, manual = state
    settings = replace(settings, local_schedule_enabled=True, direct_rpa_enabled=True)
    now = int(time.time())
    with db.sessions.begin() as session:
        if not visible:
            tree = category_tree()
            tree['nodes'][0]['children'][0]['category_id'] = '999'
            session.scalar(select(SelectionDispatch)).result = {'data': tree}
        strategy = session.get(SelectionRun, manual).strategy_id
        session.add(SelectionSchedule(id=str(uuid4()), strategy_id=strategy, enabled=True,
                    kind='daily', local_time='09:00', next_run_at=now, created_at=now, updated_at=now))
    with db.sessions() as session:
        assert trigger_once(session, settings, now=now)
        assert not trigger_once(session, settings, now=now)
        run_id = session.scalar(select(SelectionScheduleRun.operations_run_id))
    return db, settings, original, run_id


def test_mismatch_follows_current_occurrence_and_avoids_loaded_shop(state):
    job = scheduled(state)
    db, settings, original, run_id = job
    heavy = replace(original, local_shop_id='a', platform_shop_id='456')
    free = replace(original, local_shop_id='b', platform_shop_id='789')
    shops = [original, heavy, free]
    with db.sessions.begin() as session:
        other = session.get(SelectionRun, state[3])
        other.conditions = {**other.conditions, 'platformShopId': heavy.platform_shop_id}
        session.add_all([response(heavy, age=300), response(free, age=100)])
    for _ in range(5):
        advance(job, shops)
    with db.sessions() as session:
        run = session.get(SelectionRun, run_id)
        assert run.conditions['platformShopId'] == '789'
        assert session.get(Strategy, run.strategy_id).conditions['platformShopId'] == '123'
        assert create_run(session, settings, run.strategy_id, run.submission_key, 1)['runId'] == run_id
        ranks = session.scalars(select(SelectionDispatch).filter_by(operation='rank')).all()
        assert len(ranks) == 1 and ranks[0].platform_shop_id == '789' and ranks[0].execution_owner == 'direct'
        copy = session.scalar(select(SelectionDispatch).filter_by(run_id=run_id, platform_shop_id='789',
                                                                 operation='categories'))
        assert copy.request['routedFromShopId'] == '123'
        assert copy.request['routeReason'] == 'CATEGORY_NOT_VISIBLE'


def test_refresh_missing_alternate_once_and_wait_for_real_result(state):
    job = scheduled(state)
    db, settings, original, run_id = job
    alt = replace(original, local_shop_id='a', platform_shop_id='456')
    with db.sessions.begin() as session:
        session.add_all([response(alt, age=86401), response(alt, copy=True)])
    for _ in range(4):
        advance(job, [original, alt])
    with db.sessions.begin() as session:
        queries = session.scalars(select(SelectionDispatch).filter_by(state='creating')).all()
        assert len(queries) == 1 and queries[0].operation == 'categories' and queries[0].run_id is None
        assert queries[0].platform_shop_id == '456'
        queries[0].state, queries[0].center_task_id = 'success', str(uuid4())
        queries[0].result = {'data': category_tree()}
        queries[0].updated_at = int(time.time()) - 4
    advance(job, [original, alt])
    with db.sessions() as session:
        assert session.get(SelectionRun, run_id).conditions['platformShopId'] == '456'


@pytest.mark.parametrize('mode', ['matched', 'manual', 'denied', 'wrong_path', 'already_ranked', 'busy'])
def test_no_spurious_rerouting(state, mode):
    job = scheduled(state, visible=mode == 'matched')
    if mode == 'manual':
        job = state
    db, settings, original, run_id = job
    alt = replace(original, local_shop_id='a', platform_shop_id='456')
    with db.sessions.begin() as session:
        tree = category_tree()
        if mode == 'wrong_path':
            tree['nodes'][0]['children'][0]['category_id'] = '998'
        session.add(response(alt, failed=mode == 'denied', tree=tree))
    advance(job, [original, alt])
    with db.sessions() as session:
        if mode == 'already_ranked':
            row = new_dispatch(session, original, 'rank', {'page_no': 1}, run_id)
            row.state = 'failed'
            session.commit()
        if mode == 'busy':
            new_dispatch(session, alt, 'basic', {})
    advance(job, [original, alt])
    with db.sessions() as session:
        run = session.get(SelectionRun, run_id)
        assert run.conditions['platformShopId'] == '123'
        if mode in ('matched', 'busy'):
            assert run.state == 'running'
        else:
            assert run.state == 'failed' and run.error_code == 'CATEGORY_PATH_UNCONFIRMED'


def test_offline_waits_and_reconnect_pins_the_next_page(state):
    job = scheduled(state)
    db, settings, original, run_id = job
    alt = replace(original, local_shop_id='b', platform_shop_id='456')
    with db.sessions.begin() as session:
        session.add(response(alt))
        row = session.get(SelectionRun, run_id)
        row.conditions = {**row.conditions, 'rankTo': 20}
    advance(job, [original, alt])
    advance(job, [])
    advance(job, [original, alt])
    advance(job, [original, alt])
    with db.sessions.begin() as session:
        rank = session.execute(select(SelectionDispatch).filter_by(operation='rank')).scalar_one()
        assert rank.platform_shop_id == '456'
        rank.center_task_id, rank.state, rank.updated_at = str(uuid4()), 'success', int(time.time()) - 10
        rank.result = {'data': {'page_result': {'page_no': 1, 'total': 15},
                               'data_result': [{'product_info': {'id': '9999', 'rank': 1}}]}}
        session.add(response(original, age=1))
    advance(job, [alt, original])
    advance(job, [original, alt])
    with db.sessions() as session:
        assert sorted((r.request['page_no'], r.platform_shop_id) for r in session.scalars(
            select(SelectionDispatch).filter_by(operation='rank'))) == [(1, '456'), (2, '456')]


def refuse(row, code, error='PLATFORM_BUSINESS_REJECTED', status=200):
    row.state, row.error_code = 'failed', error
    row.result = dict(platform_code=code, http_status=status)
    row.center_task_id = str(uuid4())
    row.updated_at = int(time.time())


@pytest.mark.parametrize('mode', ['direct', 'shared', 'rank', 'mismatch_then_rank'])
def test_refusal_keeps_one_occurrence_and_links_source(state, mode):
    job = scheduled(state, visible=mode != 'mismatch_then_rank')
    db, settings, original, run_id = job
    alt = replace(original, local_shop_id='a', platform_shop_id='456')
    third = replace(original, local_shop_id='b', platform_shop_id='789')
    shops = [original, alt]
    with db.sessions.begin() as s:
        s.add(response(alt, age=90))
        if mode in ('direct', 'shared'):
            row = s.scalar(select(SelectionDispatch))
            refuse(row, 1000011)
            if mode == 'direct':
                row.run_id = run_id
            source = row.id
    if mode in ('rank', 'mismatch_then_rank'):
        for _ in range(3):
            advance(job, shops)
        with db.sessions.begin() as s:
            row = s.execute(select(SelectionDispatch).filter_by(operation='rank')).scalar_one()
            refuse(row, '100704')
            source = row.id
            if mode == 'mismatch_then_rank':
                s.add(response(third, age=90))
                shops.append(third)
    for _ in range(6):
        advance(job, shops)
    with db.sessions() as s:
        run = s.get(SelectionRun, run_id)
        target = shops[-1].platform_shop_id
        assert run.conditions['platformShopId'] == target
        assert s.get(Strategy, run.strategy_id).conditions['platformShopId'] == '123'
        current = s.execute(select(SelectionDispatch).filter_by(
            run_id=run_id, operation='categories', platform_shop_id=target)).scalar_one()
        assert current.request['refusedQueryId'] == source
        assert current.request['routeReason'] == 'SHOP_REQUEST_REJECTED'
        assert current.request['platformCode'] in ('1000011', '100704')
        active = s.execute(select(SelectionDispatch).filter_by(
            run_id=run_id, operation='rank', platform_shop_id=target)).scalar_one()
        assert active.request['page_no'] == 1
        assert s.execute(select(SelectionScheduleRun)).scalar_one().operations_run_id == run_id
        assert not run.writeback_written
        history = run_result(s, run_id)['shopChanges']
        assert len(history) == (2 if mode == 'mismatch_then_rank' else 1)
        assert [r['sourceQueryId'] for r in history if r['reason'] == 'SHOP_REQUEST_REJECTED'] == [source]


@pytest.mark.parametrize('mode', ['manual', 'unknown', 'verify', 'throttle', 'second_page', 'all_rejected'])
def test_no_replay_or_cycling_on_refusal(state, mode):
    job = state if mode == 'manual' else scheduled(state, visible=True)
    db, settings, original, run_id = job
    alt = replace(original, local_shop_id='a', platform_shop_id='456')
    shops = [original, alt]
    with db.sessions.begin() as s:
        s.add(response(alt))
    advance(job, shops)
    advance(job, shops)
    with db.sessions.begin() as s:
        row = s.execute(select(SelectionDispatch).filter_by(operation='rank')).scalar_one()
        refuse(row, 9999 if mode == 'unknown' else 100704,
               'CHALLENGE_REQUIRED' if mode == 'verify' else 'PLATFORM_BUSINESS_REJECTED',
               429 if mode == 'throttle' else 200)
        if mode == 'second_page':
            row.request = {**row.request, 'page_no': 2}
            run = s.get(SelectionRun, run_id)
            run.conditions = {**run.conditions, 'rankTo': 20}
            s.add(SelectionDispatch(id=str(uuid4()), run_id=run_id, device_id=original.device_id,
                local_shop_id=original.local_shop_id, platform_shop_id='123', operation='rank',
                request={**row.request, 'page_no': 1}, state='processed',
                result={'data': {'page_result': {'total': 20}}}, created_at=row.created_at, updated_at=row.updated_at))
    if mode == 'all_rejected':
        advance(job, shops)
        advance(job, shops)
        with db.sessions.begin() as s:
            row = s.execute(select(SelectionDispatch).filter_by(operation='rank', platform_shop_id='456')).scalar_one()
            refuse(row, 100704)
    for _ in range(4):
        advance(job, shops)
    with db.sessions() as s:
        assert s.get(SelectionRun, run_id).state == 'failed'
        rows = s.scalars(select(SelectionDispatch).filter_by(run_id=run_id, operation='rank')).all()
        assert len(rows) == (2 if mode in ('second_page', 'all_rejected') else 1)


def test_newly_authorized_shop_with_current_identity_preferred_over_old_saved_login(state):
    job = scheduled(state)
    db, _, original, run_id = job
    saved = replace(original, platform_shop_id='222', local_shop_id='a')
    fresh = replace(original, platform_shop_id='999', local_shop_id='z', compass_current=True)
    with db.sessions.begin() as s:
        s.add_all([response(saved, age=900), response(fresh, age=300)])
    for _ in range(4):
        advance(job, [original, saved, fresh])
    with db.sessions() as s:
        assert s.get(SelectionRun, run_id).conditions['platformShopId'] == '999'
