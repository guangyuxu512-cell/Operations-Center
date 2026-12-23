from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.marketing.models import MarketingRun
from app.rpa_queue.models import RpaTask
from app.rpa_queue.service import claim, enqueue
from test_foundation import context


def add_run(session, *, device, shop='123', activity='456', operation='add'):
    identifier = str(uuid4())
    request = {'correlation_id': identifier, 'operation': operation}
    run = MarketingRun(id=identifier, request_key=str(uuid4()), device_id=device,
        local_shop_id='local-a', platform_shop_id=shop, operation=operation,
        activity_id=activity if operation in ('add', 'remove') else None, request=request,
        state='queued', created_at=1, updated_at=1)
    session.add(run)
    session.flush()
    task = enqueue(session, kind='marketing', dispatch_id=identifier, device_id=device,
                   local_shop_id='local-a', platform_shop_id=shop, request=request)
    task.created_at = 1
    return run.id, task.id


def test_only_workstation_claims_marketing_and_expired_write_is_not_replayed(context):
    _client, app, _admin, _settings = context
    device = str(uuid4())
    with app.state.database.sessions.begin() as session:
        run_id, task_id = add_run(session, device=device)
    with app.state.database.sessions.begin() as session:
        assert claim(session, device, 'a' * 64, now=100) is None
        first = claim(session, device, 'a' * 64, now=100, allow_marketing=True)
        assert first['task_id'] == task_id and first['direct_attempt'] == 1
        assert session.get(MarketingRun, run_id).state == 'running'
    with app.state.database.sessions.begin() as session:
        assert claim(session, device, 'a' * 64, now=281, allow_marketing=True) is None
        assert session.get(RpaTask, task_id).state == 'done'
        run = session.get(MarketingRun, run_id)
        assert (run.state, run.error_code) == ('unknown', 'MARKETING_RESULT_UNKNOWN')
    with app.state.database.sessions.begin() as session:
        assert claim(session, device, 'a' * 64, now=500, allow_marketing=True) is None


def test_expired_marketing_read_can_be_reclaimed(context):
    _client, app, _admin, _settings = context
    device = str(uuid4())
    with app.state.database.sessions.begin() as session:
        _run_id, task_id = add_run(session, device=device, operation='list')
    with app.state.database.sessions.begin() as session:
        assert claim(session, device, 'a' * 64, now=100, allow_marketing=True)['task_id'] == task_id
    with app.state.database.sessions.begin() as session:
        again = claim(session, device, 'a' * 64, now=281, allow_marketing=True)
        assert again['task_id'] == task_id and again['direct_attempt'] == 2


def test_unknown_write_blocks_only_another_write_for_the_same_activity(context):
    _client, app, _admin, _settings = context
    device = str(uuid4())
    with app.state.database.sessions.begin() as session:
        run_id, _ = add_run(session, device=device)
        session.get(MarketingRun, run_id).state = 'unknown'
    with pytest.raises(IntegrityError):
        with app.state.database.sessions.begin() as session:
            add_run(session, device=device)
    with app.state.database.sessions.begin() as session:
        add_run(session, device=device, activity='789')
        add_run(session, device=device, operation='list')


def test_legacy_reader_is_not_blocked_by_an_earlier_marketing_task(context):
    _client, app, _admin, _settings = context
    device = str(uuid4())
    with app.state.database.sessions.begin() as session:
        add_run(session, device=device)
        reader = enqueue(session, kind='store', dispatch_id=str(uuid4()), device_id=device,
            local_shop_id='local-a', platform_shop_id='123', request={'operation': 'list'})
        reader.created_at = 2
        reader_id = reader.id
    with app.state.database.sessions.begin() as session:
        assert claim(session, device, 'a' * 64, now=100)['task_id'] == reader_id
