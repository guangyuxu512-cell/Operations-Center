"""Exercise queue leases and scheduler races on the isolated CI PostgreSQL."""
from concurrent.futures import ThreadPoolExecutor
import os
import re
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
from app.selection.models import Group, READY_GROUP_ID, SelectionRun, SelectionSchedule, SelectionScheduleRun, Strategy
from app.selection.schedules import trigger_once
from app.store_products import actions
from app.store_products.models import StoreProduct, StoreProductAction
from app.store_products.schemas import ActionInput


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
              SelectionScheduleRun.__table__, RpaTask.__table__, ReportingOutbox.__table__,
              StoreProduct.__table__, StoreProductAction.__table__]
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


def test_product_write_one_submission_and_one_claim(pg_sessions):
    body = ActionInput(device_id=uuid4(), local_shop_id='local', platform_shop_id='123', product_id='12',
                       operation='delete', confirm_delete_id='12', request_key=uuid4())
    with pg_sessions.begin() as session:
        session.add(StoreProduct(platform_shop_id='123', product_id='12', name='测试',
                                 state='offline', visible=True, fetched_at=1))
    barrier = Barrier(4)

    def submit(_):
        with pg_sessions() as session:
            barrier.wait(timeout=10)
            return actions.submit(session, body, 'test')['actionId']

    def take(_):
        with pg_sessions.begin() as session:
            barrier.wait(timeout=10)
            return claim(session, str(body.device_id), 'a' * 64, allow_product_actions=True)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(set(pool.map(submit, range(4)))) == 1
        assert sum(task is not None for task in pool.map(take, range(4))) == 1
    with pg_sessions() as session:
        assert session.scalars(select(RpaTask.attempt)).all() == [1]
        assert session.scalars(select(StoreProductAction.state)).all() == ['running']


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


def test_archive_and_due_schedule_serialize_on_postgresql(pg_sessions):
    from app.security.scoped_tokens import Principal
    from app.selection.service import SelectionService

    now, strategy_id = 1800000000, str(uuid4())
    with pg_sessions.begin() as session:
        session.add(Strategy(id=strategy_id, name='删除测试', name_key='archive-race', enabled=True, version=1,
            conditions={'platformShopId': '123', 'industryId': '7', 'categoryIds': ['101'],
                        'period': '7d', 'rankFrom': 1, 'rankTo': 2}, created_at=now, updated_at=now))
        session.flush()
        session.add(SelectionSchedule(id=str(uuid4()), strategy_id=strategy_id, enabled=True,
            kind='hourly', interval_hours=1, next_run_at=now, created_at=now, updated_at=now))
    settings = SimpleNamespace(selection_enabled=True, local_schedule_enabled=True, selection_auto_writeback_enabled=False)
    barrier = Barrier(2)

    def archive():
        with pg_sessions() as session:
            barrier.wait(timeout=10)
            SelectionService(session).delete_strategy(Principal('test', frozenset({'strategy.write'}), None), strategy_id)

    def trigger():
        with pg_sessions() as session:
            barrier.wait(timeout=10)
            return trigger_once(session, settings, now=now)

    with ThreadPoolExecutor(max_workers=2) as pool:
        delete_task = pool.submit(archive)
        run_task = pool.submit(trigger)
        delete_task.result(timeout=15)
        ran = run_task.result(timeout=15)
    with pg_sessions() as session:
        assert session.get(Strategy, strategy_id).deleted_at is not None
        assert not session.scalar(select(SelectionSchedule)).enabled
        assert len(session.scalars(select(SelectionRun)).all()) == int(ran)
        assert trigger_once(session, settings, now=now + 3600) is False
