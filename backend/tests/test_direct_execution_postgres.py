"""Exercise queue leases and scheduler races on the isolated CI PostgreSQL."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import os
import re
import time
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.rpa_queue.models import RpaTask
from app.rpa_queue.service import claim, enqueue
from app.reporting.models import ReportingOutbox
from app.selection.center_client import EligibleShop
from app.selection.models import (Group, READY_GROUP_ID, SelectionBasicRequest, SelectionDispatch, SelectionItem,
                                  SelectionRun, SelectionSchedule, SelectionScheduleRun, Strategy)
from app.selection.orchestrator import _advance
from app.selection.request_mapping import prepare_selection
from app.selection.schemas import StrategyConditions
from app.selection.schedules import trigger_once


@pytest.fixture
def pg_sessions():
    url = os.environ.get('OPS_TEST_POSTGRES_URL')
    if not url:
        pytest.skip('需要显式的隔离 PostgreSQL 测试库')
    parsed = make_url(url)
    assert parsed.get_backend_name() == 'postgresql' and parsed.host in {'127.0.0.1', 'localhost'}
    assert parsed.database in {'operations_sourcing_test', 'ops_ci_selection'}
    schema = 'direct_execution_test_' + uuid4().hex
    assert re.fullmatch(r'direct_execution_test_[0-9a-f]{32}', schema)
    admin = create_engine(url)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(parsed.update_query_dict({'options': '-csearch_path=' + schema}))
    tables = [Group.__table__, Strategy.__table__, SelectionRun.__table__, SelectionSchedule.__table__,
              SelectionScheduleRun.__table__, SelectionBasicRequest.__table__, SelectionDispatch.__table__,
              SelectionItem.__table__, RpaTask.__table__, ReportingOutbox.__table__]
    try:
        for table in tables:
            table.create(engine)
        with engine.begin() as connection:
            connection.execute(Group.__table__.insert().values(id=READY_GROUP_ID, name='待采集',
                name_key='待采集', purpose='ready', created_at=1))
        yield sessionmaker(engine, expire_on_commit=False)
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def test_two_devices_cannot_claim_the_same_shop_concurrently(pg_sessions):
    devices = [str(uuid4()), str(uuid4())]
    with pg_sessions.begin() as session:
        for device in devices:
            enqueue(session, kind='selection', dispatch_id=str(uuid4()), device_id=device,
                    local_shop_id='local', platform_shop_id='same-shop', request={'operation': 'basic'})
    barrier = Barrier(8)

    def compete(index):
        with pg_sessions() as session:
            barrier.wait(timeout=10)
            result = claim(session, devices[index % 2], 'a' * 64)
            session.commit()
            return result

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(compete, range(8)))
    assert sum(result is not None for result in results) == 1
    with pg_sessions() as session:
        assert len(session.scalars(select(RpaTask).where(RpaTask.state == 'running')).all()) == 1


def test_due_schedule_is_enqueued_once_across_concurrent_schedulers(pg_sessions):
    now, strategy_id, schedule_id = 1800000000, str(uuid4()), str(uuid4())
    with pg_sessions.begin() as session:
        session.add(Strategy(id=strategy_id, name='模拟', name_key='test', enabled=True, version=1,
            conditions={'platformShopId': '123', 'industryId': '7', 'categoryIds': ['101'],
                        'period': '7d', 'rankFrom': 1, 'rankTo': 2}, created_at=now, updated_at=now))
        session.flush()
        session.add(SelectionSchedule(id=schedule_id, strategy_id=strategy_id, enabled=True, kind='hourly',
            interval_hours=2, next_run_at=now, created_at=now, updated_at=now))
    settings = SimpleNamespace(selection_enabled=True, local_schedule_enabled=True, selection_auto_writeback_enabled=False)
    barrier = Barrier(8)

    def compete(_index):
        with pg_sessions() as session:
            barrier.wait(timeout=10)
            return trigger_once(session, settings, now=now)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(compete, range(8)))
    assert sum(results) == 1
    with pg_sessions() as session:
        runs = session.scalars(select(SelectionRun)).all()
        receipts = session.scalars(select(SelectionScheduleRun)).all()
        assert len(runs) == len(receipts) == 1
        assert receipts[0].operations_run_id == runs[0].id


def test_621_retry_is_dispatched_once_across_concurrent_schedulers(pg_sessions):
    now, run_id, failed_id = int(time.time()), str(uuid4()), str(uuid4())
    shop = EligibleShop(str(uuid4()), 'local', '123', '测试店')
    conditions = {'platformShopId': '123', 'industryId': '7', 'categoryIds': ['101'],
                  'period': '7d', 'brand': 'known', 'rankFrom': 1, 'rankTo': 10}
    scope = prepare_selection(StrategyConditions.model_validate(conditions),
                              datetime.fromtimestamp(now - 300, UTC)).primary
    fields = {key: scope[key] for key in ('industry_id', 'category_id', 'brand_type', 'price_bin',
                                           'begin_date', 'end_date', 'date_type')}
    request = {**fields, 'page_no': 1, 'operation': 'rank', 'correlation_id': failed_id}
    tree = {'industry_id': '7', 'nodes': [{'category_id': '7', 'name': '行业', 'children': [
        {'category_id': '101', 'name': '类目', 'children': []}]}]}
    with pg_sessions.begin() as session:
        session.add(SelectionRun(id=run_id, submission_key=str(uuid4()), conditions=conditions,
                                 state='running', created_at=now-300, updated_at=now-121))
        session.flush()
        session.add_all([
            SelectionDispatch(id=str(uuid4()), run_id=run_id, device_id=shop.device_id,
                local_shop_id=shop.local_shop_id, platform_shop_id=shop.platform_shop_id,
                operation='categories', request={'operation': 'categories'}, state='success',
                result={'data': tree}, created_at=now-200, updated_at=now-200),
            SelectionDispatch(id=failed_id, run_id=run_id, center_task_id=str(uuid4()), device_id=shop.device_id,
                local_shop_id=shop.local_shop_id, platform_shop_id=shop.platform_shop_id,
                operation='rank', request=request, state='failed', error_code='PLATFORM_BUSINESS_REJECTED',
                result={'platform_code': 621000704}, created_at=now-121, updated_at=now-121),
        ])
    settings = SimpleNamespace(shop_interval_seconds=1, shop_interval_max_seconds=1,
                               compass_basic_device_limit=5, direct_rpa_enabled=True)
    barrier = Barrier(4)

    def compete(_index):
        with pg_sessions() as session:
            barrier.wait(timeout=10)
            _advance(session, settings, run_id, [shop])

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(compete, range(4)))
    with pg_sessions() as session:
        retries = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
            SelectionDispatch.operation == 'rank', SelectionDispatch.state == 'creating')).all()
        assert len(retries) == 1 and retries[0].execution_owner == 'direct'
        assert {key: value for key, value in retries[0].request.items() if key != 'correlation_id'} == {
            key: value for key, value in request.items() if key != 'correlation_id'}
