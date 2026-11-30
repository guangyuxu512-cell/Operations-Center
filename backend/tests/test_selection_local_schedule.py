from dataclasses import replace
import asyncio
from contextlib import suppress
import time
from uuid import uuid4

from sqlalchemy import select

from app.selection.models import SelectionRun, SelectionSchedule, SelectionScheduleRun
from app.selection.schedules import run_forever, trigger_once
from test_foundation import context
from test_selection_schedules import _strategy


def test_local_schedule_fires_once_and_keeps_existing_api_contract(context):
    client, app, admin, settings = context
    app.state.settings = replace(settings, local_schedule_enabled=True, selection_enabled=True)
    strategy = _strategy(client, admin)
    sid = strategy['strategyId']
    assert client.get('/api/v1/capabilities', headers=admin).json()['centralSchedule'] is True
    assert client.get(f'/api/v1/strategies/{sid}/schedule', headers=admin).json() == {'schedule': None}
    saved = client.put(f'/api/v1/strategies/{sid}/schedule', headers=admin,
                       json={'enabled': True, 'kind': 'hourly', 'interval_hours': 2}).json()['schedule']
    assert saved['enabled'] and saved['kind'] == 'hourly'
    now = int(time.time())
    with app.state.database.sessions.begin() as session:
        schedule = session.scalar(select(SelectionSchedule))
        schedule.next_run_at = now - 14400
    with app.state.database.sessions() as session:
        assert trigger_once(session, app.state.settings, now=now)
    with app.state.database.sessions() as session:
        assert not trigger_once(session, app.state.settings, now=now)
        run = session.scalar(select(SelectionRun))
        assert run.strategy_id == sid and run.state == 'queued'
        receipt = session.scalar(select(SelectionScheduleRun))
        assert receipt.operations_run_id == run.id and receipt.state == 'sent'
    runs = client.get(f'/api/v1/strategies/{sid}/schedule/runs', headers=admin).json()['items']
    assert len(runs) == 1 and runs[0]['operations_run_id'] == run.id


def test_disabled_strategy_is_not_run_and_schedule_can_be_stopped(context):
    client, app, admin, settings = context
    app.state.settings = replace(settings, local_schedule_enabled=True, selection_enabled=True)
    strategy = _strategy(client, admin)
    sid = strategy['strategyId']
    body = {'enabled': True, 'kind': 'daily', 'local_time': '10:30'}
    assert client.put(f'/api/v1/strategies/{sid}/schedule', headers=admin, json=body).status_code == 200
    update = {'name': '测试策略', 'conditions': strategy['conditions'], 'enabled': False, 'expectedVersion': 1}
    assert client.put(f'/api/v1/strategies/{sid}', headers=admin, json=update).status_code == 200
    now = int(time.time())
    with app.state.database.sessions.begin() as session:
        session.scalar(select(SelectionSchedule)).next_run_at = now
    with app.state.database.sessions() as session:
        assert trigger_once(session, app.state.settings, now=now)
    with app.state.database.sessions() as session:
        assert session.scalar(select(SelectionRun)) is None
        assert session.scalar(select(SelectionScheduleRun)).error_code == 'STRATEGY_UNAVAILABLE'
    stopped = client.put(f'/api/v1/strategies/{sid}/schedule', headers=admin,
                         json={**body, 'enabled': False}).json()['schedule']
    assert stopped['enabled'] is False and stopped['next_run_at'] is None


def test_scheduler_loop_creates_due_run_without_a_center_request(context):
    client, app, admin, settings = context
    app.state.settings = replace(settings, local_schedule_enabled=True, selection_enabled=True)
    strategy = _strategy(client, admin)
    sid = strategy['strategyId']
    assert client.put(f'/api/v1/strategies/{sid}/schedule', headers=admin,
        json={'enabled': True, 'kind': 'daily', 'local_time': '10:30'}).status_code == 200
    with app.state.database.sessions.begin() as session:
        session.scalar(select(SelectionSchedule)).next_run_at = int(time.time()) - 1

    async def scenario():
        loop = asyncio.create_task(run_forever(app))
        try:
            for _ in range(50):
                with app.state.database.sessions() as session:
                    if session.scalar(select(SelectionRun)) is not None:
                        return
                await asyncio.sleep(0.02)
            raise AssertionError('scheduler did not trigger the due selection')
        finally:
            loop.cancel()
            with suppress(asyncio.CancelledError):
                await loop
    asyncio.run(scenario())


def test_local_schedule_rejects_new_legacy_triggers_but_acknowledges_old_ones(context):
    client, app, admin, settings = context
    app.state.settings = replace(settings, selection_enabled=True)
    strategy = _strategy(client, admin)
    old = {'strategyId': strategy['strategyId'], 'submissionKey': str(uuid4())}
    accepted = client.post('/api/v1/internal/scheduled-selection', headers=admin, json=old)
    assert accepted.status_code == 202
    app.state.settings = replace(settings, selection_enabled=True, local_schedule_enabled=True)
    replay = client.post('/api/v1/internal/scheduled-selection', headers=admin, json=old)
    assert replay.status_code == 202 and replay.json()['runId'] == accepted.json()['runId']
    fresh = client.post('/api/v1/internal/scheduled-selection', headers=admin,
                        json={**old, 'submissionKey': str(uuid4())})
    assert fresh.status_code == 409
