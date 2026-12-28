"""No platform or real credentials. Verify the actual token gate, polling data and shop routes."""
import time
from dataclasses import replace
from datetime import datetime
from uuid import uuid4

from sqlalchemy import event, select

from app.reporting.models import ReportingOutbox
from app.rpa_queue.models import JiancentPoolSnapshot
from app.selection.models import SOURCE_GROUP_ID, SelectionDispatch, SelectionRun, SelectionSchedule
from app.selection.schedules import SHANGHAI, trigger_once
from app.task_ledger import Task, registration
from test_foundation import context
from test_jiancent import site
from test_jiancent_auto_pool import SHOPS, report, setup
from test_ledger_scopes import issue
from test_selection_schedules import _strategy
from test_sourcing_postgres import sourcing_database_url

URL = '/api/v1/reporting/inspection'
BOOK = URL + '/ledger'


def today():
    return datetime.now(SHANGHAI).date().isoformat()


def test_explicit_global_read_only_grant_and_revocation(context):
    c, _, admin, _ = context
    scoped = issue(c, admin, ['inspection.read'], [SOURCE_GROUP_ID])[1]
    other = issue(c, admin, ['ledger.read', 'collection.read'])[1]
    key, grant = issue(c, admin, ['inspection.read'])
    for path in (URL, BOOK):
        for headers, expected in (({}, 401), (scoped, 403), (other, 403), (grant, 200)):
            res = c.get(path, headers=headers, params={'day':today()})
            assert res.status_code == expected
            if expected == 200:
                assert res.headers['cache-control'] == 'no-store'
        assert c.post(path, headers=grant).status_code == 405
    assert c.post('/api/v1/groups', headers=grant, json={'name':'not allowed'}).status_code == 403
    assert c.get('/api/v1/sourcing/jiancent/pool', headers=grant).status_code == 403
    assert c.delete('/api/v1/tokens/' + key, headers=admin).status_code == 204
    assert c.get(BOOK, headers=grant).status_code == 401


def test_ledger_every_state_cursor_parent_expired_lease_and_no_mutations(context):
    c, app, admin, settings = context
    app.state.settings = replace(settings, ledger_batches=True)
    _, grant = issue(c, admin, ['inspection.read'])
    sessions = app.state.database.sessions
    now = int(time.time())
    tasks = []
    with sessions.begin() as s:
        for state in ('pending','running','retry','review','completed','failed','running','pending'):
            t = registration(kind='listing', window=None, object_type='product', object_id=str(uuid4()),
                group=SOURCE_GROUP_ID, origin='batch', now=now, step='listing', event=str(uuid4()))
            t.state = state
            t.shop_id = '101'
            t.detail = {'private':'not-in-api', 'trail':[dict(state=state, at=now, secret='not-in-api')]}
            tasks.append(t)
        tasks[-1].object_type = 'batch'
        tasks[-2].lease_until = now - 1
        tasks[0].batch_id = tasks[-1].id
        s.add_all(tasks)
        s.add(ReportingOutbox(event_id=str(uuid4()), state='ledger_retry', payload={}, created_at=now, available_at=now))
    queries = []
    event.listen(app.state.database.engine, 'before_cursor_execute',
                 lambda conn, cursor, stmt, *args: queries.append(stmt.split()[0].upper()))
    snapshot = c.get(URL, headers=grant, params={'day':today()}).json()
    assert snapshot['ledger']['openCount'] == 5
    assert {v['state']:v['count'] for v in snapshot['ledger']['groups']} == dict(pending=2,running=1,retry=1,review=1)
    assert snapshot['queues'] == [dict(kind='reporting',state='ledger_retry',count=1,oldestAt=now)]
    ids, params = [], {'limit':2}
    for _ in range(4):
        page = c.get(BOOK, headers=grant, params=params).json()
        ids.extend(item['ledgerTaskId'] for item in page['items'])
        params['cursor'] = page['nextCursor']
    assert not params['cursor'] and sorted(ids) == sorted(t.id for t in tasks)
    for params in ({'cursor':'bad'}, {'start':now,'end':now}):
        assert c.get(BOOK, headers=grant, params=params).status_code == 422
    assert not c.get(BOOK, headers=grant, params={'start':now+1}).json()['items']
    assert not c.get(BOOK, headers=grant, params={'shopId':'102'}).json()['items']
    focus = c.get(BOOK, headers=grant, params={'ledgerTaskId':tasks[-2].id})
    assert 'not-in-api' not in focus.text
    row, = focus.json()['items']
    assert row['state'] == 'pending' and row['history'][0]['state'] == 'running'
    assert set(queries) == {'SELECT'}
    with sessions() as s:
        assert s.get(Task, tasks[-2].id).state == 'running'


def test_shop_change_is_one_success_not_two_jobs_and_due_plan_does_not_fire(context):
    c, app, admin, settings = context
    app.state.settings = replace(settings, local_schedule_enabled=True, selection_enabled=True)
    _, grant = issue(c, admin, ['inspection.read'])
    sid = _strategy(c, admin)['strategyId']
    assert c.put(f'/api/v1/strategies/{sid}/schedule', headers=admin,
                 json={'enabled':True,'kind':'hourly','interval_hours':1}).status_code == 200
    now = int(time.time())
    sessions = app.state.database.sessions
    with sessions.begin() as s:
        s.scalar(select(SelectionSchedule)).next_run_at = now
    with sessions() as s:
        assert trigger_once(s,app.state.settings,now=now)
    with sessions.begin() as s:
        r = s.scalar(select(SelectionRun))
        r.state = 'succeeded'
        s.scalar(select(SelectionSchedule)).next_run_at = now - 1
        s.add(SelectionDispatch(id=str(uuid4()),run_id=r.id,device_id=str(uuid4()),local_shop_id='hidden',
            platform_shop_id='202',operation='categories',state='processed',created_at=now,updated_at=now,
            request={'routedFromShopId':'101','routeReason':'SHOP_REQUEST_REJECTED','platformCode':'1000011',
                     'refusedQueryId':str(uuid4()),'sensitive':'not-in-api'}))
    for _ in range(2):
        result = c.get(URL, params={'day': today()}, headers=grant)
        assert 'not-in-api' not in result.text and 'hidden' not in result.text
        data = result.json()['selection']
        assert data['enabledCount'] == data['dueCount'] == 1
        assert data['counts'] == {'succeeded':1}
        change, = data['runs'][0]['shopChanges']
        assert (change['fromShopId'], change['toShopId'], change['platformCode']) == ('101','202','1000011')


def test_empty_catalog_not_login_failure_and_stale_pool_not_zero(site):
    c, _, admin, w, _, sessions = setup(site)
    def pool():
        return c.get(URL, headers=admin, params={'day':today()}).json()['imageSearch']
    assert pool()['status'] == 'unknown'
    assert report(c, w, 1, [dict(SHOPS[0],searchable=False), *SHOPS[1:]]).status_code == 200
    assert [slot['state'] for slot in pool()['slots']] == ['no_product'] + ['ready']*4
    assert report(c, w, 2, SHOPS).status_code == 200
    assert all(slot['state'] == 'ready' for slot in pool()['slots'])
    with sessions.begin() as s:
        s.get(JiancentPoolSnapshot, w['X-Device-ID']).updated_at -= 100
    assert pool()['status'] == 'stale' and pool()['slots'] is None
    assert report(c, w, 3, []).status_code == 200
    assert pool()['status'] == 'live' and pool()['slots'] == []


def test_postgres_read_only_snapshots_and_paging(sourcing_database_url, tmp_path):
    import secrets
    from fastapi.testclient import TestClient
    from sqlalchemy import text
    from app.config import Settings
    from app.main import create_app

    settings = Settings(database_url=sourcing_database_url, state_dir=tmp_path,
                        admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40))
    app = create_app(settings)
    with TestClient(app) as c:
        admin = {'Authorization': 'Bearer ' + settings.admin_token}
        _, grant = issue(c, admin, ['inspection.read'])
        with app.state.database.sessions.begin() as db:
            for _ in range(3):
                db.add(registration(kind='collection', window=None, object_type='candidate', object_id=str(uuid4()),
                    group=SOURCE_GROUP_ID, origin='entry', now=1, step='capture', event=str(uuid4())))
        flags = []
        def read_flag(conn, cursor, statement, *args):
            if statement.lstrip().upper().startswith('SELECT'):
                with conn.connection.cursor() as check:
                    check.execute('SHOW transaction_read_only')
                    flags.append(check.fetchone()[0])
        event.listen(app.state.database.engine, 'before_cursor_execute', read_flag)
        try:
            assert c.get(URL, headers=grant, params={'day':today()}).json()['ledger']['openCount'] == 3
            page = c.get(BOOK, headers=grant, params={'limit':2}).json()
            last = c.get(BOOK, headers=grant, params={'cursor':page['nextCursor']}).json()
            assert len(last['items']) == 1 and last['nextCursor'] is None
        finally:
            event.remove(app.state.database.engine, 'before_cursor_execute', read_flag)
        assert flags and set(flags) == {'on'}
        with app.state.database.sessions() as db:
            assert db.scalar(text('SHOW transaction_read_only')) == 'off'
