"""Real HTTP, savepoint, old data, per-shop identity and durable receipts."""
from dataclasses import replace
from datetime import datetime
import json
import time
from uuid import uuid4

from alembic import command
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from app.ledger_daily import rollup, ZONE
from app.reporting.dispatcher import finish, reserve
from app.reporting.models import ReportingOutbox
from app.selection.models import Candidate, CandidateTerminal, SOURCE_GROUP_ID
from app.sourcing.ledger import tick
from app.task_ledger import DAY, Task, expire
from test_poll_indexes import _config
from test_sourcing import setup_app, candidate
from test_sourcing_postgres import sourcing_database_url

URL='/api/v1/task-ledger'


def configure(app, tmp_path, group=SOURCE_GROUP_ID):
    cfg=tmp_path/'grants.json'
    cfg.write_text(json.dumps({'grants':[dict(principal='master',source='pdc',kind='listing',
                                                groups=[group], shops=['121','122'])]}))
    app.state.settings=replace(app.state.settings,shared_ledger=True,ledger_policy_file=cfg)
    app.state.database.sessions.configure(info={'shared_ledger':True})


def registration():
    return dict(eventId=uuid4().hex, source='pdc', kind='listing', groupId=SOURCE_GROUP_ID, shopId='121',
                objectId='manual:156048432', goal='warehouse_saved', observedAt=int(time.time()), attemptId=str(uuid4()))


def test_one_product_two_shops_no_replay(tmp_path):
    app, admin, calls=setup_app(tmp_path)
    with TestClient(app) as client:
        configure(app,tmp_path)
        def post(path, body, status=200):
            r=client.post(URL+path,headers=admin,json=body)
            assert r.status_code==status
            return r.json()
        item=registration()
        a=post('/register',item)
        assert a==post('/register',item)
        post('/register',dict(item,shopId='122'),409)
        post('/register',dict(item,eventId='duplicate'),409)
        post('/register',dict(item,eventId='bad',shopId='123'),403)
        post('/register',dict(item,eventId='missing',shopId=None),403)
        b=post('/register',dict(registration(),shopId='122'))
        assert b['taskId']!=a['taskId']
        event=dict(eventId='review1',taskId=a['taskId'],attemptId=item['attemptId'],step='submit',
                   observedAt=int(time.time()),sequence=2,state='review',reason='unconfirmed')
        post('/events',dict(event,sequence=3),409)
        post('/events',dict(event,attemptId=str(uuid4())),409)
        ack=post('/events',event)
        post('/events',dict(event,state='running',reason=None),409)
        post('/events',dict(event,eventId='blind',state='retry',sequence=3,reason='network'),409)
        done=dict(event,eventId='done',sequence=3,state='completed',step='verify',reason=None,
                  resultType='executed',evidenceSha256='1'*64,outcome='warehouse_saved',verified=True)
        post('/events',dict(done,outcome='published'),409)
        post('/events',dict(done,verified=False),409)
        assert post('/events',done)['state']=='completed'
        assert post('/events',event)==ack
        post('/events',dict(event,eventId='late'),409)
        query=client.get(URL+'?shopId=121',headers=admin).json()['items']
        assert len(query)==1 and query[0]['closedAt'] and query[0]['outcome']=='warehouse_saved'
        assert len(client.get(URL+'/summary',headers=admin).json()['items'])==2
        with app.state.database.sessions.begin() as db:
            assert rollup(db,int(time.time())+DAY)==1
            assert rollup(db,int(time.time())+DAY)==0
        with app.state.database.session() as db:
            entry=reserve(db)
            assert entry['payload']['action']=='ledger.daily' and entry['payload']['count']==1
            expire(db,int(time.time())+100*DAY,require_ack=True)
            assert db.get(Task,a['taskId'])
            assert finish(db,entry)
        with app.state.database.sessions.begin() as db:
            expire(db,int(time.time())+100*DAY,require_ack=True)
        assert len(client.get(URL,headers=admin).json()['items'])==1
        assert post('/register',item)==a
        assert not calls


def test_follow_later_exit_and_recover_old_pilot(tmp_path):
    app, admin, _=setup_app(tmp_path)
    with TestClient(app) as client:
        configure(app,tmp_path)
        def bind(gid, rule, window=None):
            r=client.put('/api/v1/groups/'+gid+'/ledger-rule',headers=admin,
                         json=dict(ledgerRule=rule,ledgerWindow=window))
            assert r.status_code==200 and r.json()['ledgerRule']==rule
        def group(rule):
            return client.post('/api/v1/groups',headers=admin,json={'name':uuid4().hex,'ledgerRule':rule}).json()['groupId']
        bind(SOURCE_GROUP_ID,'sourcing',19)
        downstream=group('sourcing.price')
        end=group('sourcing.reject')
        cid,_=candidate(client,admin,legacy=False)
        def read(filters=''):
            row, = client.get(URL+'?window=19'+filters,headers=admin).json()['items']
            return row
        def move(gid):
            assert client.patch('/api/v1/candidates/'+cid+'/group',headers=admin,json={'groupId':gid}).is_success
        move(downstream)
        first=read()
        assert first['step']=='price' and first['leftAt'] and not first['closedAt']
        move(end)
        assert read()['taskId']==first['taskId'] and read()['step']=='rejected' and read()['closedAt']
        move(SOURCE_GROUP_ID)
        move(downstream)
        second=read('&openOnly=true')
        assert second['taskId']!=first['taskId']
        stamp=int(time.time())+25
        with app.state.database.sessions.begin() as db:
            task=db.get(Task,second['taskId'])
            task.step,task.reason,task.state='moved','no_decision','review'
            row=db.get(Candidate,cid)
            db.add(CandidateTerminal(platform=row.platform,product_id=row.product_id,reason='discarded',created_at=stamp))
        for _ in range(2):
            assert tick(app.state.database,app.state.settings,stamp+1,0,True)
        final=read('&taskId='+second['taskId'])
        assert final['step']=='rejected' and final['finishedAt']==stamp and final['sequence']==second['sequence']+1


@pytest.mark.parametrize('rule,step,stale', [
    ('sourcing.price', 'price', False),
    ('sourcing.review', 'judgment', False),
    ('sourcing.price', 'price', True),
])
def test_repair_missed_custom_rejection_after_exit(tmp_path, rule, step, stale):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        configure(app, tmp_path)
        db = app.state.database
        assert client.put('/api/v1/groups/'+SOURCE_GROUP_ID+'/ledger-rule', headers=admin,
                          json={'ledgerRule':'sourcing'}).is_success
        cid, _ = candidate(client, admin, legacy=False)

        def move_to(template):
            group = client.post('/api/v1/groups', headers=admin,
                                json={'name':uuid4().hex, 'ledgerRule':template}).json()['groupId']
            assert client.patch('/api/v1/candidates/'+cid+'/group', headers=admin, json={'groupId':group}).is_success
            with db.sessions() as session:
                assert session.get(Candidate, cid).group_id == group

        move_to(rule)
        with db.sessions.begin() as session:
            task = session.scalars(select(Task)).one()
            task_id, sequence = task.id, task.sequence
            assert task.step == step and task.left_at and not task.closed_at
            if stale:
                row = session.get(Candidate, cid)
                session.add(CandidateTerminal(platform=row.platform, product_id=row.product_id,
                                              reason='discarded', created_at=task.left_at))
                task.progress_at = task.left_at + 1
        now = int(time.time()) + 2
        assert tick(db, app.state.settings, now, 0, True)
        with db.sessions.begin() as session:
            assert session.get(Task, task_id).sequence == sequence
            session.execute(text("""CREATE TRIGGER ledger_down BEFORE UPDATE ON ops_task_ledger
                BEGIN SELECT RAISE(ABORT, 'ledger unavailable'); END"""))
        move_to('sourcing.reject')
        for delay in (0, 10):
            with pytest.raises(IntegrityError, match='ledger unavailable'):
                tick(db, app.state.settings, now+delay, 0, True)
        with db.sessions.begin() as session:
            task = session.get(Task, task_id)
            assert task.step == step and task.sequence == sequence and not task.closed_at
            session.execute(text('DROP TRIGGER ledger_down'))
        for delay in (20, 320, 620):
            assert tick(db, app.state.settings, now+delay, 0, True)
            with db.sessions() as session:
                task = session.scalars(select(Task)).one()
                assert task.id == task_id and task.sequence == sequence+1
                assert (task.state, task.step, task.closed_at) == ('completed', 'rejected', now+20)
        with db.sessions.begin() as session:
            assert rollup(session, now+DAY+620) == 1
            assert rollup(session, now+DAY+620) == 0


def check_postgres_counts(engine):
    """Use two independent writers and compare the endpoint to the original rows."""
    from types import SimpleNamespace
    from sqlalchemy.orm import Session
    from app.ledger_api import summary

    def task(**changes):
        obj = str(uuid4())
        values = dict(id=obj, event_id=str(uuid4()), kind='listing', source_scope='library',
                      object_type='product', object_id=obj, group_id=SOURCE_GROUP_ID,
                      shop_id='101', origin='listing', state='completed', step='verify',
                      created_at=1, closed_at=2)
        return Task(**(values | changes))

    def check(session, *, enabled=True):
        session.flush()
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            settings=SimpleNamespace(ledger_batches=enabled))))
        rows = summary(request, SimpleNamespace(session=session), SimpleNamespace(master=True),
                       kind='listing', shopId='101')['items']
        expected = session.execute(text("""
            SELECT CASE WHEN :enabled AND state='running' AND lease_until=1 THEN 'pending'
                        ELSE state END, step, result_type, reason, count(*)
            FROM ops_task_ledger
            WHERE object_type <> 'batch' AND kind='listing' AND shop_id='101'
            GROUP BY 1, 2, 3, 4
        """), {'enabled':enabled}).all()
        actual = [(r['state'],r['step'],r['resultType'],r['reason'],r['count']) for r in rows]
        assert len(actual) == len(expected) and set(actual) == set(expected)

    with Session(engine) as a, Session(engine) as b:
        first = task()
        a.add(first)
        a.commit()
        first.state = 'failed'
        first.reason = 'platform'
        a.flush()
        # B must not block behind A's uncommitted update to the same subtotal.
        b.execute(text("SET LOCAL lock_timeout='350ms'"))
        second = task()
        b.add(second)
        b.commit()
        check(b)
        a.rollback()
        check(a)
        a.add_all([task(state='running', lease_until=1, closed_at=None), task(object_type='batch'),
                   task(shop_id='102'), task(state='review', closed_at=None)])
        first.state = 'failed'
        first.reason = 'platform'
        check(a)
        check(a, enabled=False)
        first.shop_id = '103'
        check(a)
        a.rollback()
        a.delete(first)
        a.delete(a.get(Task, second.id))
        check(a)
        a.commit()


def exercise(engine,cfg):
    command.upgrade(cfg,'0038_task_ledger')
    n=4812
    with engine.begin() as db:
        db.execute(text("""INSERT INTO ops_task_ledger(id,event_id,kind,owner_window,object_type,object_id,
            group_id,origin,state,step,sequence,retries,created_at,finished_at,left_at,detail)
            VALUES (:id,:event,'sourcing',13,'candidate',:obj,:g,'baseline',:status,:step,1,0,1,:finish,:left,'{}')"""),
            [dict(id=str(uuid4()),event=str(uuid4()),obj=str(uuid4()),g=SOURCE_GROUP_ID,
                  status='completed' if i<44 else 'review' if i<182 else 'pending',
                  step='rejected' if i<44 else 'moved' if i<182 else 'intake',
                  finish=2 if i<44 else None,left=2 if i<182 else None) for i in range(n)])
        original=db.execute(text('SELECT id,event_id,state,step,object_id FROM ops_task_ledger ORDER BY id')).all()
    command.upgrade(cfg,'0040_task_indexes')
    command.upgrade(cfg,'head')
    if engine.dialect.name == 'postgresql':
        with engine.connect() as db:
            assert db.scalar(text('SELECT sum(total) FROM ops_ledger_counts')) == 44
        check_postgres_counts(engine)
    command.downgrade(cfg,'0048_listing_trace')
    if engine.dialect.name == 'postgresql':
        with engine.connect() as db:
            assert db.scalar(text("SELECT to_regclass('ops_ledger_counts')")) is None
    command.upgrade(cfg,'head')
    command.upgrade(cfg,'head')
    with engine.begin() as db:
        assert original==db.execute(text('SELECT id,event_id,state,step,object_id FROM ops_task_ledger ORDER BY id')).all()
        assert db.scalar(text("SELECT count(*) FROM ops_task_ledger WHERE closed_at is null"))==n-44
        assert db.scalar(text("SELECT count(*) FROM ops_task_ledger WHERE shop_id='' AND source_scope='operations'"))==n
        # Enforce uniqueness independently of the planner's choice of a read index.
        from sqlalchemy.exc import IntegrityError
        active=db.scalar(text("SELECT object_id FROM ops_task_ledger WHERE closed_at IS NULL LIMIT 1"))
        with pytest.raises(IntegrityError), db.begin_nested():
            db.execute(text("""INSERT INTO ops_task_ledger(id,event_id,kind,owner_window,object_type,object_id,
                group_id,origin,state,step,sequence,retries,created_at,detail)
                VALUES (:id,:event,'sourcing',13,'candidate',:obj,:g,'baseline','pending','intake',1,0,1,'{}')"""),
                dict(id=str(uuid4()),event=str(uuid4()),obj=active,g=SOURCE_GROUP_ID))
        if engine.dialect.name=='postgresql':
            assert db.scalar(text("SELECT indisvalid AND indisready FROM pg_index "
                                  "WHERE indexrelid='ix_ops_reporting_activity'::regclass "
                                  "AND indrelid='ops_reporting_outbox'::regclass AND indpred IS NOT NULL"))
            db.execute(text('ANALYZE ops_task_ledger'))
            for sql, idx in [
                ("kind='sourcing' AND source_scope='operations' AND object_type='candidate' AND object_id=:obj AND shop_id='' AND closed_at IS NULL",'uq_ops_task_open_round'),
                ("kind='sourcing' AND state='review' ORDER BY created_at,id LIMIT 20",'ix_ops_task_kind_state'),
                ("object_id=:obj ORDER BY created_at DESC,id DESC LIMIT 50",'ix_ops_task_object_time'),
                ("closed_at < 30 ORDER BY closed_at LIMIT 10",'ix_ops_task_closed')]:
                plan=db.execute(text("EXPLAIN (ANALYZE, BUFFERS) SELECT id FROM ops_task_ledger WHERE "+sql),{'obj':original[0][-1]}).scalars()
                lines=' '.join(plan)
                # At this size the covering history key can be cheaper for a scoped point lookup.
                if idx == 'uq_ops_task_open_round':
                    assert any(name in lines for name in (idx,'ix_ops_task_scope_history','ix_ops_task_object_time')),lines
                else:
                    assert idx in lines,lines

    with engine.begin() as db:
        row = text("""INSERT INTO ops_task_ledger(id,event_id,kind,source_scope,object_type,object_id,
            group_id,shop_id,origin,state,step,sequence,retries,created_at,detail)
            VALUES (:id,:event,'promotion','douyin-marketing','product','88881111','','123',
            'marketing','review','verify',1,0,1,:data)""")
        for _ in range(2):
            data = json.dumps(dict(promotionRequestKey=str(uuid4())))
            db.execute(row, dict(id=str(uuid4()),event=str(uuid4()),data=data))
        with pytest.raises(IntegrityError), db.begin_nested():
            db.execute(row, dict(id=str(uuid4()),event=str(uuid4()),data=data))
    with pytest.raises(RuntimeError, match='Preserve promotion history'):
        command.downgrade(cfg,'0048_listing_trace')
    with engine.connect() as db:
        assert db.scalar(text('SELECT count(*) FROM ops_task_ledger')) == n + 2


def test_postgres_upgrade(tmp_path,monkeypatch,sourcing_database_url):
    admin=create_engine(make_url(sourcing_database_url).set(query={}))
    schema='ledger_'+uuid4().hex
    url=admin.url.update_query_dict({'options':'-csearch_path='+schema})
    with admin.begin() as db:
        db.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine=create_engine(url)
    try:
        exercise(engine,_config(url.render_as_string(hide_password=False),tmp_path,monkeypatch))
    finally:
        engine.dispose()
        with admin.begin() as db:
            db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def test_sqlite_upgrade(tmp_path,monkeypatch):
    url=f"sqlite+pysqlite:///{(tmp_path/'ledger.sqlite').as_posix()}"
    engine=create_engine(url)
    try:
        exercise(engine,_config(url,tmp_path,monkeypatch))
    finally:
        engine.dispose()


def test_grants_templates_retries_and_read_only_sourcing(tmp_path):
    from app.security.access import require_api_access
    from app.security.scoped_tokens import Principal
    app, admin, calls = setup_app(tmp_path)
    with TestClient(app) as client:
        configure(app, tmp_path)
        path = app.state.settings.ledger_policy_file
        app.state.database.sessions.configure(info={"shared_ledger": True, "ledger_policy_file": path})
        policy = dict(templates={"audit": dict(label="核查", objectType="candidate", steps=["check"], outcomes=["done"])},
            grants=[dict(principal="operator", source="pdc", kind="listing", groups=[SOURCE_GROUP_ID], shops=["121"]),
                    dict(principal="operator", source="operations", kind="sourcing", groups=[SOURCE_GROUP_ID])])
        path.write_text(json.dumps(policy), encoding="utf8")
        assert "audit" in {r["value"] for r in client.get("/api/v1/groups", headers=admin).json()["ledgerRules"]}
        assert client.post("/api/v1/groups", headers=admin, json={"name": "test-extra", "ledgerRule": "audit"}).status_code == 201
        assert client.put("/api/v1/groups/"+SOURCE_GROUP_ID+"/ledger-rule", headers=admin,
                          json={"ledgerRule": "sourcing"}).is_success
        candidate(client, admin, legacy=False)
        grants = frozenset({"ledger.read", "ledger.report"})
        app.dependency_overrides[require_api_access] = lambda: Principal("operator", grants)
        assert len(client.get(URL+"?kind=sourcing").json()["items"]) == 1
        item = registration()
        assert client.post(URL+"/register", json=dict(item, shopId="122")).status_code == 403
        assert client.post(URL+"/register", json=dict(item, source="operations", kind="sourcing", shopId=None)).status_code == 403
        task = client.post(URL+"/register", json=item).json()
        attempt = item["attemptId"]
        retry = dict(eventId="r1", attemptId=attempt, taskId=task["taskId"], observedAt=int(time.time()),
                     step="submit", sequence=2, state="retry", reason="network")
        assert client.post(URL+"/events", json=retry).status_code == 409
        assert client.post(URL+"/events", json=dict(retry, verified=True, evidenceSha256="a"*64)).is_success
        run = dict(retry, eventId="r2", sequence=3, state="running", reason=None)
        assert client.post(URL+"/events", json=run).status_code == 409
        run.update(previousAttemptId=attempt, attemptId=str(uuid4()))
        assert client.post(URL+"/events", json=run).is_success
        assert client.post(URL+"/events", json=dict(retry, sequence=4, eventId="r3")).status_code == 409
        assert client.get(URL+"?shopId=121").json()["items"][0]["retries"] == 1
        app.dependency_overrides[require_api_access] = lambda: Principal("operator", grants, frozenset({str(uuid4())}))
        assert not client.get(URL).json()["items"]
        assert client.post(URL+"/register", json=item).status_code == 403
        assert not calls
