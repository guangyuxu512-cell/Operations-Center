"""Sourcing shadow checks using the real request and transaction boundaries."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import time
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.selection.models import Candidate, CapturedProduct, NativeCollectionJob, READY_GROUP_ID, SOURCE_GROUP_ID
from app.sourcing.ledger import tick, observe
from app.sourcing.models import SourcingJob
from app.task_ledger import DAY, Task, advance, expire
from test_sourcing import candidate, setup_app
from test_sourcing_postgres import sourcing_database_url

LIST = '/api/v1/task-ledger?window=13'
SUMMARY = '/api/v1/sourcing/worker/overview'


def enable(app, group=SOURCE_GROUP_ID):
    app.state.database.sessions.configure(info={'sourcing_ledger_groups': (group,)})
    app.state.settings = replace(app.state.settings, sourcing_ledger_groups=(group,),
                                 guest_progress_file=app.state.settings.state_dir / 'progress.json')
    app.state.ledger_checked_at = int(time.time())


def summary(client, headers, group=SOURCE_GROUP_ID):
    return client.get(SUMMARY, headers=headers).json()['progress']['groups'][group]['ledger']


def test_moves_same_second_rollback_and_permissions(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        enable(app)
        cid, group = candidate(client, admin, legacy=False)
        assert client.post('/api/v1/candidates', headers=admin,
            json={'productId':'123456789', 'groupId':group}).status_code == 409
        path = '/api/v1/candidates/' + cid
        move = lambda target: client.patch(path + '/group', headers=admin, json={'groupId': target})
        items = lambda: client.get(LIST + '&objectId=' + cid, headers=admin).json()['items']
        assert move(group).status_code == 200
        assert len(items()) == 1 and items()[0]['origin'] == 'entry'
        assert summary(client, admin)['enteredToday'] == 1
        assert move(READY_GROUP_ID).status_code == 200
        assert items()[0]['reason'] == 'no_decision'
        assert move(group).status_code == 200
        first = client.patch(path+'/source', headers=admin, json={'status':'approved', 'reference':'public'})
        assert first.status_code == 200
        client.patch(path+'/source', headers=admin, json={'status':'approved', 'reference':'public'})
        assert move(READY_GROUP_ID).status_code == 200
        rows = items()
        assert len(rows) == 2 and len({r['eventId'] for r in rows}) == 2
        done = next(r for r in rows if r['state'] == 'completed')
        assert done['step'] == 'approved' and done['sequence'] == 2 and done['leftAt']
        assert summary(client, admin)['completed'] == 1 and summary(client, admin)['review'] == 1
        assert move(group).status_code == 200
        assert len(items()) == 3 and sum(r['state'] == 'pending' for r in items()) == 1
        assert client.get(LIST+'&limit=1', headers=admin).json()['hasMore']
        limited = client.post('/api/v1/tokens', headers=admin, json={'name':'scope',
            'permissions':['candidate.read'], 'groupIds':[group]}).json()['token']
        assert client.get(LIST, headers={'Authorization':'Bearer '+limited}).status_code == 403
        with app.state.database.session() as db:
            observe(db, db.get(Candidate, cid), decision='rejected')
            db.rollback()
        assert summary(client, admin)['pending'] == 1
        with app.state.database.sessions.begin() as db:
            expire(db, int(time.time()) + 92*DAY)
        assert {r['state'] for r in items()} == {'pending', 'review'}
        # The transition history, including a previous review, must survive every read and write.
        cutoff = int(time.time()) - 100 * DAY
        with app.state.database.sessions.begin() as db:
            for task in db.scalars(select(Task)):
                task.created_at = cutoff
                task.detail = {**task.detail, 'trail': [dict(at=cutoff, seq=1, state='pending',
                    step=task.step, reason=None)]}
            db.flush()
            expire(db, int(time.time()))
            for task in db.scalars(select(Task)):
                advance(task, int(time.time()) + 1, task.state, task.step, task.reason, force=True)
        assert len(items()) == 2
        assert all(r['history'][0]['at'] == cutoff for r in items())


def test_off_by_default_baseline_outages_and_recovery(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        cid, group = candidate(client, admin, legacy=False)
        assert not client.get(LIST, headers=admin).json()['items']
        enable(app)
        db = app.state.database
        now = int(time.time())
        for i in range(2):
            tick(db, app.state.settings, now+i, 0, True, True)
        stat = summary(client, admin)
        assert stat['pending'] == stat['baseline'] == 1
        assert not stat['enteredToday'] and not stat['lastProgressAt']
        with db.engine.begin() as conn:
            conn.execute(text('ALTER TABLE ops_task_ledger RENAME TO offline_tasks'))
        assert not summary(client, admin)['available']
        moved = client.patch('/api/v1/candidates/'+cid+'/group', headers=admin, json={'groupId':READY_GROUP_ID})
        assert moved.status_code == 200
        with db.engine.begin() as conn:
            conn.execute(text('ALTER TABLE offline_tasks RENAME TO ops_task_ledger'))
        tick(db, app.state.settings, now+10, now, True)
        assert summary(client, admin)['reasons'] == {'no_decision':1}
        app.state.ledger_checked_at = now-60
        assert not summary(client, admin)['available']


def test_guest_silence_and_account_progress_are_not_results(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        enable(app)
        cid, group = candidate(client, admin, legacy=False)
        cfg, db = app.state.settings, app.state.database
        now = int(time.time())
        for t in [now+1, now+10]:
            cfg.guest_progress_file.write_text(json.dumps(dict(version=1, observedAt=t, state='running',
                rows=[dict(candidateId=cid, kind='search', done=1, total=2, failed=0)])))
            tick(db, cfg, t, now, False)
        stat = summary(client, admin)
        assert stat['running'] == 1 and stat['lastProgressAt'] == now+1
        tick(db, cfg, now+60, now, False)
        assert summary(client, admin)['reasons'] == {'unconfirmed':1}
        assert summary(client, admin)['lastProgressAt'] == now+1
        submission = str(uuid4())
        with db.sessions.begin() as session:
            session.add(NativeCollectionJob(id=submission, candidate_id=cid, task_id=uuid4().hex,
                state='completed', item_status='saved', created_at=now, updated_at=now))
            session.flush()
            session.add(CapturedProduct(candidate_id=cid, submission_id=submission, payload_sha256='a'*64,
                payload={}, captured_at=now))
            session.add(SourcingJob(id=str(uuid4()), candidate_id=cid, capture_sha256='a'*64, operation='detail',
                state='waiting', worker_token_id='w', error_code='SESSION_EXPIRED', attempts=1,
                created_at=now+61, updated_at=now+61))
        tick(db, cfg, now+62, now, False)
        assert summary(client, admin)['reasons'] == {'expired':1}
        with db.sessions.begin() as session:
            job = session.scalar(select(SourcingJob))
            job.offer_id = '12345678'
            other = str(uuid4())
            session.add(SourcingJob(id=other, candidate_id=cid, capture_sha256='a'*64, operation='detail',
                state='queued', offer_id=job.offer_id, created_at=now+62, updated_at=now+62))
        tick(db, cfg, now+62, now, False)
        assert summary(client, admin)['reasons'] == {'duplicate':1}
        with db.sessions.begin() as session:
            session.delete(session.get(SourcingJob, other))
        for t, status, expected in [(63, 'running','running'), (64, 'failed','review'), (65,'success','pending')]:
            with db.sessions.begin() as session:
                job = session.scalar(select(SourcingJob))
                job.state, job.updated_at, job.attempts, job.lease_until = status, now+t, 2, now+600
            tick(db, cfg, now+t, now, False)
            stat = summary(client, admin)
            assert stat[expected] == 1 and not stat['completed'] and stat['retried'] == 1
        assert stat['steps'] == {'judgment':1}
        with db.sessions.begin() as session:
            observe(session, session.get(Candidate, cid), decision='ready')
        assert summary(client, admin)['pending'] == 1  # Earlier than the observed change.


def test_real_multi_offer_draft_is_the_completion_not_a_detail_fetch(tmp_path):
    from test_sourcing_multi import seed_capture, body
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        enable(app)
        cid, _ = candidate(client, admin, legacy=False)
        seed_capture(client, cid)
        assert not summary(client, admin)['completed']
        path = f'/api/v1/candidates/{cid}/sourcing/ai-draft'
        payload = body()
        partial = client.put(path, json=payload, headers=admin)
        assert partial.status_code == 200 and not partial.json()['ready']
        assert not summary(client, admin)['completed']
        for sku in payload['skus']:
            sku.pop('salePrice')
            next(row for row in sku['candidates'] if row.get('selected'))['shipping'] = '2.80'
        response = client.put(path, json=payload, headers=admin)
        assert response.status_code == 200 and response.json()['ready']
        assert all(sku['shipping'] == '2.80' and 'salePrice' not in sku for sku in response.json()['skus'])
        assert summary(client, admin)['completed'] == 1
        entry = client.get(LIST, headers=admin).json()['items'][0]
        assert entry['step'] == 'ready'
        assert client.get(path, headers=admin).json()['ready']
        assert client.get(LIST, headers=admin).json()['items'] == [entry]


def test_postgres_concurrent_entry_and_savepoint(tmp_path, sourcing_database_url):
    from app.database import Database
    from app.selection.models import Group
    from app.config import Settings
    group, cid = str(uuid4()), str(uuid4())
    db = Database(Settings(database_url=sourcing_database_url, state_dir=tmp_path, admin_token=None,
        recovery_key=None, sourcing_ledger_groups=(group,)))
    with db.sessions.begin() as session:
        session.add(Group(id=group, name='pilot', name_key='pilot', purpose='sourcing', created_at=1))
        session.flush()
        session.add(Candidate(id=cid, platform='douyin', product_id='1', category_path=[], group_id=group,
                              source_status='pending', selected_at=1, updated_at=1))
    def register(_):
        with db.sessions.begin() as session:
            observe(session, session.get(Candidate, cid, with_for_update=True))
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(register, range(8)))
    with db.sessions.begin() as session:
        assert len(session.scalars(select(Task)).all()) == 1
        expire(session, int(time.time())+40*DAY)
        assert len(session.scalars(select(Task)).all()) == 1
        session.execute(text('ALTER TABLE ops_task_ledger RENAME TO offline_tasks'))
        original = session.get(Candidate, cid)
        original.source_status = 'rejected'
        observe(session, original, decision='rejected')
    with db.session() as session:
        assert session.get(Candidate, cid).source_status == 'rejected'
    db.engine.dispose()


def test_move_exposes_only_committed_ledger_reference_to_local_log(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    observed = []

    @app.middleware("http")
    async def inspect(request, next_handler):
        response = await next_handler(request)
        if request.url.path.endswith("/group"):
            observed.append((getattr(request.state, "log_actor", None),
                             getattr(request.state, "log_context", {})))
        return response

    with TestClient(app) as client:
        enable(app)
        cid, group = candidate(client, admin, legacy=False)
        url = f"/api/v1/candidates/{cid}/group"
        assert client.patch(url, headers=admin, json={"groupId": group}).status_code == 200
        row, = client.get(LIST + "&objectId=" + cid, headers=admin).json()["items"]
        assert client.patch(url, headers=admin, json={"groupId": READY_GROUP_ID}).status_code == 200
        actor, context = observed[-1]
        assert actor == "master"
        assert context == dict(previous_group_id=group, group_id=READY_GROUP_ID, ledger_task_id=row["taskId"])
        assert client.patch(url, json={"groupId": group}).status_code == 401
        assert observed[-1] == (None, {})
