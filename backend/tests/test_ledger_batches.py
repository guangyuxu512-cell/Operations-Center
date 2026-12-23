"""No worker, platform or business queue is run by these tests."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
import secrets
from threading import Barrier
import time
from uuid import uuid4

from alembic import command
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select, text

from app.config import Settings
from app.ledger_daily import rollup
from app.ledger_rules import CANDIDATE_TASKS
from app.main import create_app
from app.reporting.models import ReportingOutbox
from app.selection.models import Candidate, Group
from app.sourcing.ledger import tick
from app.sourcing.models import SourcingJob
from app.task_ledger import DAY, Task, expire
from test_automatic_candidate_ledger import flow, start, sync
from test_ledger_options import URL, access, group, report
from test_poll_indexes import _config
from test_sourcing import candidate, setup_app
from test_sourcing_ledger_logs import Recorder
from test_sourcing_postgres import sourcing_database_url


BATCHES = URL + '/batches'


def enable(app):
    # Turn on only the API after startup. No schedules or observers are needed.
    app.state.settings = replace(app.state.settings, shared_ledger=True, ledger_batches=True)
    sessions = app.state.database.sessions
    sessions.configure(info={**sessions.kw['info'], 'shared_ledger': True})
    return sessions


def make_batch(gid, size=1, kind='sourcing', **opts):
    return dict(eventId=uuid4().hex, groupId=gid, kind=kind, size=size, **opts)


def ok(response):
    assert response.status_code in (200, 201), response.text[:180]
    return response.json()


def claim(client, headers, parent, key=None):
    return ok(client.post(f'{BATCHES}/{parent}/claim', headers=headers, json={'eventId': key or uuid4().hex}))


def done(item, outcome='approved', **changes):
    payload = dict(eventId=uuid4().hex, taskId=item['taskId'], attemptId=item['attemptId'],
                   sequence=item['sequence'] + 1, observedAt=int(time.time()), step='judgment',
                   state='completed', verified=True, resultType='executed', evidenceSha256='a'*64, outcome=outcome)
    return {**payload, **changes}


def post(client, headers, item, **changes):
    return client.post(URL+'/events', headers=headers, json=done(item, **changes))


@pytest.mark.parametrize('custom', [False, True], ids=['sourcing', 'custom'])
def test_500_postgres_multi_ai(tmp_path, sourcing_database_url, custom):
    settings = Settings(database_url=sourcing_database_url, state_dir=tmp_path,
                        admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40))
    app = create_app(settings)
    app.state.log_agent = agent = Recorder()
    admin = {'Authorization': 'Bearer ' + settings.admin_token}
    with TestClient(app) as client:
        sessions = enable(app)
        with sessions.begin() as session:
            gid = session.scalar(select(Group.id))
            ids = [str(uuid4()) for _ in range(500)]
            session.execute(Candidate.__table__.insert(), [
                dict(id=cid, group_id=gid, category_path=[], product_id=str(10000000000+i), platform='douyin',
                     source_status='pending', selected_at=i+1, updated_at=i+1) for i, cid in enumerate(ids)])
        bots = [access(client, admin) for _ in range(8)]
        req = make_batch(gid, 500)
        if custom:
            app.state.settings = replace(app.state.settings, ledger_custom_types=True)
            definition = dict(eventId=uuid4().hex, label='主图复核', completion='对照清单逐件回读主图',
                              steps=['check', 'verify'], outcomes=['verified', 'rejected'])
            req['kind'] = ok(client.post(URL+'/types', headers=admin, json=definition))['kind']
        created = ok(client.post(BATCHES, headers=bots[0], json=req))
        parent = created['taskId']
        if custom:
            update = dict(definition, eventId=uuid4().hex, label='主图验收', completion='使用新标准复查',
                          expectedVersion=1, steps=['inspect'], outcomes=['accepted'])
            assert ok(client.put(URL+'/types/'+req['kind'], headers=admin, json=update))['version'] == 2
        target = group(client, admin, '临时挪走')
        for cid in ids[:10]:
            ok(client.patch(f'/api/v1/candidates/{cid}/group', headers=admin, json={'groupId': target}))
        for i in range(20):
            assert client.post('/api/v1/candidates', headers=admin, json={
                'groupId': gid, 'productId': str(90000000000+i)}).is_success
        assert ok(client.post(BATCHES, headers=bots[0], json=req)) == created
        assert client.post(BATCHES, headers=bots[0], json=make_batch(gid, 500, req['kind'])).status_code == 409
        gate = Barrier(len(bots))
        matched = set(ids[:480])

        def consume(headers):
            seen = []
            gate.wait(timeout=20)
            while True:
                key = uuid4().hex
                item = claim(client, headers, parent, key)
                if not item['taskId']:
                    return seen
                if not seen:
                    assert claim(client, headers, parent, key) == item  # lost claim response
                cid = item['objectId']
                seen.append((cid, item['taskId']))
                result = done(item, 'approved' if cid in matched else 'no_source')
                if custom:
                    result.update(step='verify', outcome='verified' if cid in matched else 'rejected')
                answer = ok(client.post(URL+'/events', headers=headers, json=result))
                if len(seen) == 1:
                    assert ok(client.post(URL+'/events', headers=headers, json=result)) == answer

        start = time.monotonic()
        with ThreadPoolExecutor(max_workers=len(bots)) as pool:
            parts = list(pool.map(consume, bots))
        elapsed = round(time.monotonic()-start, 3)
        assert all(parts)
        claimed = [pair for part in parts for pair in part]
        child_ids = {p[1] for p in claimed}
        assert len(claimed) == len(child_ids) == 500 and {p[0] for p in claimed} == set(ids)
        summary = ok(client.get(f'{BATCHES}/{parent}', headers=admin))
        assert summary['state'] == 'completed' and summary['finished'] == 500 and summary['progressPercent'] == 100
        if custom:
            assert summary['outcomes'] == {'verified':480, 'rejected':20}
            assert summary['completion'] == definition['completion'] and summary['ruleVersion'] == 1
        else:
            assert summary['outcomes'] == {'approved':480, 'no_source':20}
        rows = [row for offset in range(0, 500, 50) for row in ok(client.get(URL, headers=admin,
                params=dict(batchId=parent, offset=offset)))['items']]
        assert Counter((r['objectId'], r['taskId']) for r in rows) == Counter(claimed)
        assert sum(r['count'] for r in ok(client.get(URL+'/summary', headers=admin))['items']) == 500
        events = Counter(data['ledger_task_id'] for _, _, data in agent.rows if 'ledger_task_id' in data)
        assert set(events) == child_ids
        with sessions.begin() as session:
            assert session.scalar(select(func.count()).select_from(Task)) == 501
            assert not session.scalar(select(SourcingJob.id).limit(1))
            assert rollup(session, int(time.time()) + 2*DAY) == 500
            assert rollup(session, int(time.time()) + 2*DAY) == 0
        if dest := os.getenv('OPS_BATCH_TEST_RESULTS'):
            if custom:
                dest = Path(dest).with_suffix('.custom.json')
            Path(dest).write_text(json.dumps(dict(summary=summary, perAgent=list(map(len, parts)),
                seconds=elapsed, taskIds=len(child_ids), repeated=len(claimed)-len(child_ids),
                missed=len(set(ids)-{p[0] for p in claimed}), logIds=len(events), logs=sum(events.values()),
                daily=500, duplicateDaily=0, exampleIds=sorted(child_ids)[:3], moved=10, added=20,
                replayedClaims=len(bots), replayedResults=len(bots), sourcingJobs=0), indent=2))


def test_lease_retry_and_verified_review(tmp_path):
    app, admin, calls = setup_app(tmp_path)
    with TestClient(app) as client:
        cid, gid = candidate(client, admin, legacy=False)
        request = make_batch(gid, objectIds=[cid])
        assert client.post(BATCHES, headers=admin, json=request).status_code == 403
        sessions = enable(app)
        a, b = access(client, admin), access(client, admin)
        original = ok(client.post(URL+'/register', headers=a, json=report(cid)))
        parent = ok(client.post(BATCHES, headers=a, json=request))['taskId']
        assert ok(client.post(URL+'/register', headers=b, json=report(cid)))['taskId'] == original['taskId']
        assert client.post(BATCHES, headers=a, json=dict(request, kind='collection')).status_code == 409
        first = claim(client, a, parent, 'original')
        assert first['taskId'] == original['taskId']
        assert not claim(client, b, parent)['taskId']
        assert post(client, b, first).status_code == 409
        assert post(client, a, first, verified=False).status_code == 409
        assert post(client, a, first, outcome='other').status_code == 409
        assert post(client, a, first, sequence=first['sequence']+2).status_code == 409
        progress = dict(eventId='price', taskId=first['taskId'], attemptId=first['attemptId'], step='price',
                        state='running', sequence=first['sequence']+1, observedAt=int(time.time()))
        updated = ok(client.post(URL+'/events', headers=a, json=progress))
        assert updated['leaseUntil'] >= first['leaseUntil']
        assert client.post(URL+'/events', headers=a, json=dict(progress, eventId='same',
                           sequence=updated['sequence']+1)).status_code == 409
        with sessions.begin() as s:
            s.get(Task, first['taskId']).lease_until = int(time.time()) - 1
        assert ok(client.get(f'{BATCHES}/{parent}', headers=a))['states'] == {'pending': 1}
        assert len(ok(client.get(URL+'?state=pending', headers=a))['items']) == 1
        assert not ok(client.get(URL+'?state=running', headers=a))['items']
        assert post(client, a, first, sequence=updated['sequence']+1).status_code == 409
        second = claim(client, b, parent)
        assert second['taskId'] == first['taskId'] and second['attemptId'] != first['attemptId']
        assert post(client, a, first, sequence=second['sequence']+1).status_code == 409
        assert client.post(f'{BATCHES}/{parent}/claim', headers=a, json={'eventId':'original'}).status_code == 409
        review = dict(eventId='write-intent', taskId=second['taskId'], attemptId=second['attemptId'],
                      sequence=second['sequence']+1, observedAt=int(time.time()), step='price',
                      state='review', reason='unconfirmed')
        ack = ok(client.post(URL+'/events', headers=b, json=review))
        assert ack['leaseUntil'] is None
        assert not claim(client, a, parent)['taskId']
        status = ok(client.get(f'{BATCHES}/{parent}', headers=a))
        assert status['remaining'] == 1 and status['progressPercent'] == 0
        app.state.settings = replace(app.state.settings, ledger_batches=False)
        assert client.post(f'{BATCHES}/{parent}/claim', headers=a, json={'eventId':'off'}).status_code == 403
        item = dict(second, sequence=ack['sequence'])
        assert post(client, b, item, verified=False).status_code == 409
        assert post(client, b, item, outcome='no_source').is_success
        assert ok(client.get(f'{BATCHES}/{parent}', headers=a))['outcomes'] == {'no_source': 1}
        assert not calls


def test_rule_snapshot_survives_restart_rollover_and_switch(tmp_path, monkeypatch):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        enable(app)
        cid, gid = candidate(client, admin, legacy=False)
        request = make_batch(gid)
        parent = ok(client.post(BATCHES, headers=admin, json=request))['taskId']
        first = claim(client, admin, parent, 'lost-claim')
        cfg = app.state.settings
    label, old = CANDIDATE_TASKS['sourcing']
    changed = old.model_copy(update={'version': 2, 'steps': ('check', 'decide'), 'outcomes': ('verified',)})
    monkeypatch.setitem(CANDIDATE_TASKS, 'sourcing', (label, changed))
    restarted = create_app(replace(cfg, shared_ledger=False))
    with TestClient(restarted) as client:
        sessions = enable(restarted)
        assert claim(client, admin, parent, 'lost-claim') == first
        assert ok(client.post(BATCHES, headers=admin, json=request))['taskId'] == parent
        assert post(client, admin, first, step='decide', outcome='verified').status_code == 409
        assert post(client, admin, first).is_success
        fresh = ok(client.post(BATCHES, headers=admin, json=make_batch(gid)))['taskId']
        assert fresh != parent
        new = claim(client, admin, fresh)
        assert new['ruleVersion'] == 2 and new['step'] == 'check' and new['objectId'] == cid
        assert post(client, admin, new).status_code == 409
        assert post(client, admin, first).status_code == 409
        assert post(client, admin, new, step='decide', outcome='verified').is_success
        for key, version in [(parent, 1), (fresh, 2)]:
            view = ok(client.get(f'{BATCHES}/{key}', headers=admin))
            assert (view['ruleVersion'],view['finished']) == (version, 1)
        restarted.state.settings = replace(restarted.state.settings, ledger_batches=False)
        assert client.post(BATCHES, headers=admin, json=make_batch(gid)).status_code == 403
        assert ok(client.post(URL+'/register', headers=admin, json=report(cid, kind='pricing', goal='verified')))
        with sessions() as db:
            assert db.scalar(select(func.count()).select_from(Task)) == 5


def test_reconcile_move_retry_and_keep_whole_batch(tmp_path):
    app, admin, calls = setup_app(tmp_path)
    with TestClient(app) as client:
        sessions = enable(app)
        db = app.state.database
        cid, gid = candidate(client, admin, legacy=False)
        other = ok(client.post('/api/v1/candidates', headers=admin,
                               json={'groupId':gid, 'productId':'123456780'}))['candidateId']
        destination = group(client, admin, '临时组')
        path = '/api/v1/candidates/'+cid
        assert client.put('/api/v1/groups/'+gid+'/ledger-rule', headers=admin,
                          json={'ledgerRule':'sourcing'}).is_success
        t = int(time.time())
        assert tick(db, app.state.settings, t, 0, True)
        baseline = {r['taskId'] for r in ok(client.get(URL, headers=admin))['items']}
        request = make_batch(gid, 2, objectIds=[cid,other])
        assert client.post(BATCHES, headers=admin, json=dict(request,objectIds=[cid,cid])).status_code == 422
        parent = ok(client.post(BATCHES, headers=admin, json=request))['taskId']
        for target in (destination,gid):
            assert client.patch(path+'/group', headers=admin, json={'groupId':target}).is_success
            assert tick(db, app.state.settings, t, 0, True)
        assert baseline == {r['taskId'] for r in ok(client.get(URL, headers=admin))['items']}
        with sessions.begin() as session:
            session.execute(text("""CREATE TRIGGER offline BEFORE UPDATE ON ops_task_ledger
                BEGIN SELECT RAISE(ABORT, 'offline'); END"""))
        # The business decision must survive repeated failures to record it.
        ok(client.patch(path+'/source', headers=admin, json={'status':'approved','reference':'test'}))
        assert tick(db, app.state.settings, t+5, 0, True)
        with sessions.begin() as session:
            assert session.get(Candidate, cid).source_status == 'approved'
            assert session.scalar(select(ReportingOutbox).where(ReportingOutbox.state=='ledger_retry'))
            session.execute(text("DROP TRIGGER offline"))
        assert ok(client.get(f'{BATCHES}/{parent}', headers=admin))['finished'] == 0
        task = claim(client, admin, parent)
        assert task['objectId'] == other
        assert not claim(client, admin, parent)['taskId']
        for at in [t+60,t+120]:
            tick(db, app.state.settings, at, 0, True)
            partial = ok(client.get(f'{BATCHES}/{parent}', headers=admin))
            assert partial['finished']==1 and partial['state'] != 'completed'
        with sessions.begin() as session:
            expire(session, t+100*DAY)
        assert ok(client.get(f'{BATCHES}/{parent}', headers=admin))['remaining']==1
        assert post(client, admin, task, state='failed', outcome=None, reason='network').is_success
        tick(db, app.state.settings, t+180, 0, True)
        final = ok(client.get(f'{BATCHES}/{parent}', headers=admin))
        assert final['finished']==2 and final['outcomes']=={'approved':1}
        assert final['states']=={'failed':1, 'completed':1}
        with sessions.begin() as session:
            assert session.scalar(select(func.count()).select_from(Task)) == 3
            assert rollup(session, t+2*DAY)==2
            expire(session, t+100*DAY, require_ack=True)
            assert session.scalar(select(func.count()).select_from(Task))==3
            for entry in session.scalars(select(ReportingOutbox).where(ReportingOutbox.state=='pending')):
                entry.state='sent'
            session.flush()
            expire(session, t+100*DAY, require_ack=True)
            assert session.scalar(select(func.count()).select_from(Task))==0
        assert ok(client.post(BATCHES, headers=admin, json=request))['taskId']==parent
        assert not calls


def test_unacknowledged_batch_does_not_hold_up_other_batches(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        sessions = enable(app)
        cid, gid = candidate(client, admin, legacy=False)
        parents = []
        now = int(time.time())
        for i in range(2):
            batch = ok(client.post(BATCHES, headers=admin, json=make_batch(gid, objectIds=[cid])))['taskId']
            parents.append(batch)
            assert post(client, admin, claim(client, admin, batch)).is_success
            with sessions.begin() as session:
                session.get(Task, batch).closed_at = now + i
                assert rollup(session, now+2*DAY) == 1
                if i == 1:
                    child = session.scalar(select(Task).where(Task.batch_id == batch))
                    session.get(ReportingOutbox, child.summary_event_id).state = 'sent'
        with sessions.begin() as session:
            expire(session, now+100*DAY, require_ack=True)
            assert session.get(Task, parents[1]) is None
            assert session.get(Task, parents[0]) is not None
            assert session.scalar(select(func.count()).select_from(Task)) == 2


def test_two_reporters_same_child_and_move_out_of_scope(tmp_path, sourcing_database_url):
    settings = Settings(database_url=sourcing_database_url, state_dir=tmp_path,
                        admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40))
    app = create_app(settings)
    admin = {'Authorization':'Bearer ' + settings.admin_token}
    with TestClient(app) as client:
        enable(app)
        gid = group(client, admin, '允许')
        other = group(client, admin, '受限')
        bots = [access(client, admin, [gid]) for i in range(2)]
        restricted = access(client, admin, [other])
        cid = ok(client.post('/api/v1/candidates', headers=admin,
                 json={'groupId':gid, 'productId':'123456780'}))['candidateId']
        request = make_batch(gid)
        assert client.post(BATCHES, headers=restricted, json=request).status_code == 403
        gate = Barrier(2)
        def register(_):
            gate.wait(timeout=10)
            return ok(client.post(BATCHES, headers=bots[0], json=request))
        with ThreadPoolExecutor(2) as pool:
            a,b = pool.map(register, range(2))
        assert a == b
        parent = a['taskId']
        assert client.get(f'{BATCHES}/{parent}', headers=restricted).status_code == 403
        def race(i):
            gate.wait(timeout=10)
            return claim(client, bots[i], parent, 'one-' + str(i))
        with ThreadPoolExecutor(2) as pool:
            answers = list(pool.map(race, range(2)))
        (winner, item), = [(i, ans) for i, ans in enumerate(answers) if ans['taskId']]
        assert claim(client, bots[winner], parent, 'one-' + str(winner)) == item
        assert post(client, bots[1-winner], item).status_code == 409
        ok(client.patch(f'/api/v1/candidates/{cid}/group', headers=admin, json={'groupId': other}))
        assert post(client, bots[winner], item).status_code == 404
        assert ok(client.get(f'{BATCHES}/{parent}', headers=admin))['remaining']==1
        ok(client.patch(f'/api/v1/candidates/{cid}/group', headers=admin, json={'groupId': gid}))
        assert post(client, bots[winner], item).is_success


def test_software_adopts_batch_task_once(flow):
    client, admin, worker, cid, gid = flow
    enable(client.app)
    parent = ok(client.post(BATCHES, headers=admin, json=make_batch(gid, kind='collection')))['taskId']
    pending = claim(client, admin, parent)
    browser, saved = start(client, admin, worker, cid)
    assert post(client, admin, pending, step='save', outcome='saved').status_code == 409
    assert not claim(client, admin, parent)['taskId']
    for _ in range(2):
        sync(client, worker, browser, saved)
    child, = ok(client.get(URL, headers=admin))['items']
    assert child['taskId'] == pending['taskId'] and child['batchId'] == parent
    assert child['outcome'] == 'saved' and child['leaseUntil'] is None
    assert ok(client.get(f'{BATCHES}/{parent}', headers=admin))['finished'] == 1


def test_batch_migration_downgrade_guard(tmp_path, monkeypatch):
    url = f"sqlite+pysqlite:///{(tmp_path/'isolated.sqlite').as_posix()}"
    cfg = _config(url, tmp_path, monkeypatch)
    engine = create_engine(url)
    try:
        command.upgrade(cfg, 'head')
        command.downgrade(cfg, '0044_ledger_read_indexes')
        assert 'batch_id' not in {c['name'] for c in inspect(engine).get_columns('ops_task_ledger')}
        command.upgrade(cfg, 'head')
        with engine.begin() as db:
            db.execute(text("""INSERT INTO ops_task_ledger(id,event_id,kind,group_id,object_type,object_id,
                origin,state,step,sequence,retries,created_at,detail)
                VALUES ('a','b','sourcing','c','batch','d','batch','pending','batch',1,0,1,'{}')"""))
        with pytest.raises(RuntimeError, match='Batch history exists'):
            command.downgrade(cfg, '0044_ledger_read_indexes')
        with engine.begin() as db:
            assert db.scalar(text("SELECT count(*) FROM ops_task_ledger WHERE object_type='batch'")) == 1
    finally:
        engine.dispose()


def test_cannot_fake_parent_or_skip_a_missing_child(tmp_path):
    app, admin, calls = setup_app(tmp_path)
    with TestClient(app) as client:
        sessions = enable(app)
        cid, gid = candidate(client, admin, legacy=False)
        assert client.post(BATCHES, headers=admin, json=make_batch(gid, 2)).status_code == 409
        assert client.post(BATCHES, headers=admin, json=make_batch(gid, 1, completed=1)).status_code == 422
        assert client.post(BATCHES, headers=admin, json=make_batch(gid, 1, kind='listing')).status_code == 403
        assert not ok(client.get(URL, headers=admin))['items']
        parent = ok(client.post(BATCHES, headers=admin, json=make_batch(gid)))['taskId']
        first = claim(client, admin, parent)
        assert post(client, admin, first, taskId=parent).status_code == 404
        assert post(client, admin, first, state='retry', outcome=None, resultType=None,
                    reason='network', verified=False).status_code == 409
        assert post(client, admin, first, state='retry', outcome=None, resultType=None,
                    reason='network').is_success
        second = claim(client, admin, parent)
        assert second['taskId']==first['taskId'] and second['attemptId']!=first['attemptId']
        assert post(client, admin, first).status_code == 409
        # Simulate a lost row. Missing evidence never counts as a completed item.
        with sessions.begin() as s:
            s.delete(s.get(Task, first['taskId']))
        assert client.get(f'{BATCHES}/{parent}',headers=admin).status_code==409
        assert not calls
