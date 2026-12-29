"""The logging boundary observes committed sourcing identifiers, never drives work."""
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from app.ledger_rules import bindings
from app.selection.models import Candidate, READY_GROUP_ID, SOURCE_GROUP_ID, SelectionRun
from app.selection.writeback import process_writeback
from app.sourcing.ledger import observe, reconcile, sample
from app.sourcing.ledger_logs import install, link_job, result_context
from app.sourcing.models import SourcingJob
from app.sourcing.progress import GuestSnapshot
from app.task_ledger import Task
from test_selection_execution import state
from test_selection_writeback import _rank_rows
from test_sourcing import candidate, setup_app
from test_sourcing_multi import body, seed_capture
from test_sourcing_postgres import sourcing_database_url


class Recorder:
    def __init__(self):
        self.rows = []

    def record(self, category, action, **data):
        self.rows.append((category, action, data))
        return True


def configure(app, admin, client):
    sessions = app.state.database.sessions
    sessions.configure(info={**sessions.kw['info'], 'shared_ledger':True, 'sourcing_ledger_groups':()})
    response = client.put('/api/v1/groups/'+SOURCE_GROUP_ID+'/ledger-rule', headers=admin,
                          json={'ledgerRule':'sourcing', 'ledgerWindow':13})
    assert response.status_code == 200
    return sessions


@pytest.mark.parametrize('before_first_scan', [True, False])
def test_activation_never_links_an_existing_job_or_emits_baseline_registration(tmp_path, before_first_scan):
    app, admin, _ = setup_app(tmp_path)
    app.state.log_agent = agent = Recorder()
    with TestClient(app) as client:
        cid, _ = candidate(client, admin, legacy=False)
        seed_capture(client, cid)
        url = f'/api/v1/candidates/{cid}/sourcing/jobs'
        old = dict(operation='detail', offerId='111111111')
        previous = client.post(url, headers=admin, json=old).json()['jobId']
        sessions = configure(app, admin, client)
        if not before_first_scan:
            with sessions.begin() as session:
                reconcile(session, bindings(session), int(time.time()), baseline=True)
        assert client.post(url, headers=admin, json=old).json()['jobId'] == previous
        assert not agent.rows
        new = client.post(url, headers=admin, json={**old, 'offerId':'222222222'}).json()['jobId']
        with sessions.begin() as session:
            reconcile(session, bindings(session), int(time.time()), baseline=True)
        item, = client.get('/api/v1/task-ledger', headers=admin).json()['items']
        assert item['origin'] == 'baseline' and item['sourceJobIds'] == [new]
        (_, action, row), = agent.rows
        assert action == 'ledger.observe' and row['task_id'] == new
        assert row['ledger_task_id'] == item['taskId']


def test_link_savepoint_failure_does_not_lose_job_or_publish_a_phantom_link(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    app.state.log_agent = agent = Recorder()
    with TestClient(app) as client:
        configure(app, admin, client)
        cid, _ = candidate(client, admin, legacy=False)
        seed_capture(client, cid)
        agent.rows.clear()
        engine = app.state.database.engine
        @event.listens_for(engine, 'before_cursor_execute')
        def interrupt(conn, cursor, statement, *args):
            if statement.startswith('UPDATE ops_task_ledger'):
                raise OSError('ledger offline')
        url = f'/api/v1/candidates/{cid}/sourcing/jobs'
        response = client.post(url, headers=admin, json=dict(operation='detail', offerId='123456701'))
        assert response.status_code == 202
        event.remove(engine, 'before_cursor_execute', interrupt)
        with app.state.database.sessions() as session:
            job = session.get(SourcingJob, response.json()['jobId'])
            assert job.state == 'queued' and 'ledger_task_id' not in result_context(session, job)
        assert not agent.rows


def test_postgres_job_identity_survives_a_new_session(tmp_path, sourcing_database_url):
    from app.config import Settings
    from app.database import Database
    from app.selection.models import Group
    db = Database(Settings(database_url=sourcing_database_url, state_dir=tmp_path, admin_token=None,
                           recovery_key=None, sourcing_ledger_groups=(SOURCE_GROUP_ID,)))
    agent = Recorder()
    install(db.sessions, agent)
    with db.sessions.begin() as session:
        session.add(Group(id=SOURCE_GROUP_ID, name='pilot', name_key='pilot', purpose='sourcing', created_at=1))
        session.flush()
        row = Candidate(id=str(uuid4()), platform='douyin', product_id='1', category_path=[],
                        group_id=SOURCE_GROUP_ID, source_status='pending', selected_at=1, updated_at=1)
        session.add(row)
        ledger_id = observe(session, row)
    job = SourcingJob(id=str(uuid4()), candidate_id=row.id, operation='detail')
    with db.sessions.begin() as session:
        link_job(session, session.get(Candidate, row.id, with_for_update=True), job)
    with db.sessions.begin() as session:
        assert result_context(session, job)['ledger_task_id'] == ledger_id
        job.operation = 'search'
        assert 'ledger_task_id' not in result_context(session, job)
    assert [data['task_id'] for _, _, data in agent.rows] == [None, job.id]
    db.engine.dispose()


def test_multi_offer_links_use_the_creation_round_not_the_current_group(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    app.state.log_agent = agent = Recorder()
    with TestClient(app) as client:
        configure(app, admin, client)
        cid, group = candidate(client, admin, legacy=False)
        seed_capture(client, cid)
        path = '/api/v1/candidates/' + cid
        def job(offer):
            response = client.post(path+'/sourcing/jobs', headers=admin, json={'operation':'detail','offerId':offer})
            assert response.status_code == 202
            return response.json()['jobId']
        first, second = job('123456701'), job('123456702')
        assert job('123456701') == first
        assert len(agent.rows) == 3
        assert agent.rows[0][1] == 'ledger.register'
        draft = body()
        for sku in draft['skus']:
            sku['candidates'][0]['shipping'] = '0.00'
        assert client.put(path+'/sourcing/ai-draft', json=draft, headers=admin).json()['ready']
        original, = client.get('/api/v1/task-ledger', headers=admin).json()['items']
        assert original['state'] == 'completed' and agent.rows[-1][1] == 'ledger.observe'
        assert original['sourceJobIds'] == sorted([first, second])
        for gid in (READY_GROUP_ID, group):
            assert client.patch(path+'/group', headers=admin, json={'groupId':gid}).status_code == 200
        current, = client.get('/api/v1/task-ledger?openOnly=true', headers=admin).json()['items']
        assert current['taskId'] != original['taskId']
        assert job('123456701') == first
        third = job('123456703')
        links = [(v['task_id'], v['ledger_task_id']) for _,_,v in agent.rows if v['task_id']]
        assert links == [(first,original['taskId']), (second,original['taskId']), (third,current['taskId'])]
        assert all(v['object_id']==cid and v['group_id']==group for _,_,v in agent.rows)


def test_price_followup_keeps_entry_ledger_in_configured_and_ordinary_groups(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    app.state.log_agent = agent = Recorder()
    with TestClient(app) as client:
        configure(app, admin, client)
        downstream = client.post('/api/v1/groups', headers=admin,
            json={'name':uuid4().hex, 'ledgerRule':'sourcing.price'}).json()['groupId']
        cid, group = candidate(client, admin, legacy=False)
        seed_capture(client, cid)
        path = '/api/v1/candidates/' + cid
        def move_then_create(gid, offer):
            assert client.patch(path+'/group', headers=admin, json={'groupId':gid}).is_success
            return client.post(path+'/sourcing/jobs', headers=admin,
                json={'operation':'detail', 'offerId':offer}).json()['jobId']
        linked = move_then_create(downstream, '123456708')
        other = move_then_create(READY_GROUP_ID, '123456709')
        item, = client.get('/api/v1/task-ledger', headers=admin).json()['items']
        assert item['sourceJobIds'] == sorted([linked, other])
        assert [(v['group_id'], v['task_id']) for _, _, v in agent.rows if v['task_id']] == [
            (group, linked), (group, other)]


def test_delayed_result_uses_original_link_even_after_reentry_and_duplicate(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    app.state.log_agent = agent = Recorder()
    with TestClient(app) as client:
        configure(app, admin, client)
        cid, group = candidate(client, admin, legacy=False)
        seed_capture(client, cid)
        path = '/api/v1/candidates/' + cid
        job = client.post(path+'/sourcing/jobs', headers=admin,
            json={'operation':'detail','offerId':'123456709'}).json()['jobId']
        first, = client.get('/api/v1/task-ledger', headers=admin).json()['items']
        assert first['sourceJobIds'] == [job] and first['sequence']==1
        token = client.post('/api/v1/tokens', headers=admin, json={'name':'worker',
            'permissions':['sourcing.worker'], 'groupIds':[group]}).json()['token']
        worker = {'Authorization':'Bearer '+token}
        slot = str(uuid4())
        claim = client.post('/api/v1/sourcing/worker/claim',headers=worker,json={'slotId':slot}).json()['job']
        assert claim['jobId']==job
        for gid in (READY_GROUP_ID, group):
            assert client.patch(path+'/group', headers=admin, json={'groupId':gid}).is_success
        agent.rows.clear()
        url = '/api/v1/sourcing/worker/jobs/'+job+'/result'
        result = dict(slotId=slot, leaseId=claim['leaseId'], status='failed', errorCode='SESSION_EXPIRED')
        assert client.post(url,headers=worker,json={**result,'leaseId':str(uuid4())}).status_code==404
        assert not agent.rows
        for _ in range(2):
            assert client.post(url, headers=worker, json=result).json()=={'acknowledged':True}
        assert client.post(url,headers=worker,json={**result,'errorCode':'OTHER'}).status_code==409
        (_, action, link), = agent.rows
        assert action=='ledger.observe' and link['ledger_task_id']==first['taskId']
        assert link['task_id']==job and link['reason']=='expired' and link['level']=='warning'
        assert token not in str(link) and claim['leaseId'] not in str(link)
        current, = client.get('/api/v1/task-ledger?openOnly=true', headers=admin).json()['items']
        assert 'sourceJobIds' not in current and current['taskId']!=first['taskId']
        with client.app.state.database.sessions.begin() as session:
            sample(session, [group], None, int(time.time()), 0)
            assert session.get(Task, current['taskId']).state == 'pending'


def test_no_log_on_rollback_daily_ack_or_repeated_observation(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    app.state.log_agent = agent = Recorder()
    with TestClient(app) as client:
        sessions = configure(app, admin, client)
        cid, group = candidate(client, admin, legacy=False)
        agent.rows.clear()
        with sessions() as session:
            row = session.get(Candidate,cid)
            observe(session, row, decision='rejected')
            assert not agent.rows
            session.rollback()
            with session.begin_nested() as nested:
                observe(session, session.get(Candidate,cid), decision='rejected')
                nested.rollback()
            session.commit()
        assert not agent.rows
        now = int(time.time()) + 10
        guest = GuestSnapshot(version=1, observedAt=now, state='running',
            rows=[dict(candidateId=cid, kind='search', done=1, total=3, failed=0)])
        for _ in range(2):
            with sessions.begin() as session:
                sample(session, [group], guest, now, now-1)
        with sessions.begin() as session:
            task = session.scalar(select(Task))
            task.summary_event_id = str(uuid4())
        assert agent.rows == [('operation','ledger.observe',dict(area='sourcing', ledger_task_id=task.id,
            task_id=None, object_type='candidate', object_id=cid, group_id=group))]


def test_log_storage_outage_does_not_retry_or_rollback_business(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    class Down:
        def record(self, *args, **kwargs):
            raise OSError('offline')
    app.state.log_agent = Down()
    with TestClient(app) as client:
        configure(app, admin, client)
        cid, _ = candidate(client, admin, legacy=False)
        seed_capture(client, cid)
        assert client.post('/api/v1/candidates/'+cid+'/sourcing/jobs', headers=admin,
                           json=dict(operation='detail',offerId='123456701')).status_code == 202
        item, = client.get('/api/v1/task-ledger',headers=admin).json()['items']
        assert item['objectId'] == cid and item['sequence']==1


def test_selection_writeback_links_only_goods_really_added(state):
    db, _, _, run_id = state
    db.sessions.configure(info={'sourcing_ledger_groups': (READY_GROUP_ID,)})
    agent = Recorder()
    install(db.sessions, agent)
    with db.sessions.begin() as session:
        run = session.get(SelectionRun,run_id)
        run.state, run.writeback_state, run.target_group_id = 'succeeded', 'pending', READY_GROUP_ID
        _rank_rows(session,run_id,['1001','1002'])
    with db.sessions() as session:
        assert process_writeback(session,run_id)
        assert not process_writeback(session,run_id)
        expected = {t.id:t.object_id for t in session.scalars(select(Task))}
        assert len(expected) == 2
    actual = [(d['ledger_task_id'],d['object_id']) for _,_,d in agent.rows if d['task_id']==run_id]
    assert sorted(actual) == sorted(expected.items())



def test_selection_uses_only_each_items_actual_page(state):
    from app.selection.models import SelectionDispatch, SelectionItem
    from app.rpa_queue.service import enqueue
    db, _, shop, run_id = state
    db.sessions.configure(info={'sourcing_ledger_groups': (READY_GROUP_ID,)})
    agent = Recorder()
    install(db.sessions, agent)
    with db.sessions.begin() as session:
        run = session.get(SelectionRun,run_id)
        run.state, run.writeback_state, run.target_group_id = 'succeeded', 'pending', READY_GROUP_ID
        _rank_rows(session,run_id,['1001','1002','1003'])
        session.flush()
        pages = {}
        for pid in ['1001','1002']:
            record = session.scalar(select(SelectionItem).where(SelectionItem.product_id==pid))
            dispatch = str(uuid4())
            job=enqueue(session, kind='selection', dispatch_id=dispatch, device_id=shop.device_id,
                        local_shop_id=shop.local_shop_id,platform_shop_id=shop.platform_shop_id,
                        request={'operation':'rank'})
            session.add(SelectionDispatch(id=dispatch,run_id=run_id,device_id=shop.device_id,
                local_shop_id=shop.local_shop_id, platform_shop_id=shop.platform_shop_id, operation='rank',
                request={}, state='processed', center_task_id=job.id, execution_owner='direct',
                created_at=1,updated_at=1))
            record.rank_dispatch_id = dispatch
            pages[pid] = job.id
    with db.sessions() as session:
        assert process_writeback(session,run_id)
        candidates={i.id:i.product_id for i in session.scalars(select(Candidate))}
    linked = {candidates[d['object_id']]:d['task_id'] for _,name,d in agent.rows
              if d['area']=='selection' and name=='ledger.observe'}
    assert linked == pages
