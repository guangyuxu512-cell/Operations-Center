"""Production-shaped service credentials and synthetic shop business. No real writes."""
from dataclasses import replace
import json
import time
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.marketing.ledger import pending_shops
from app.marketing.models import MarketingRun
from app.rpa_queue.models import RpaTask
from app.selection.models import SOURCE_GROUP_ID
from app.sourcing.ledger_logs import install
from app.task_ledger import Task
from test_foundation import context
from test_ledger_actions import save_evidence
from test_ledger_listing import activate, intent, post, read, receipt, refresh
from test_ledger_scopes import issue
from test_promotion_rounds import configure, deliver, order, poll, PID
from test_shared_ledger import URL
from test_sourcing import setup_app
from test_sourcing_ledger_logs import Recorder


def enable(app):
    app.state.settings = replace(app.state.settings, ledger_shop_since=int(time.time()) - 30)


def service(c, app, auth, tmp_path, **extra):
    actor, reporter = issue(c, auth, ['ledger.read', 'ledger.report'])
    activate(app, tmp_path, reporter=actor, shops=['121'], allGroups=False, groups=[SOURCE_GROUP_ID])
    path = app.state.settings.ledger_policy_file
    setup = json.loads(path.read_text())
    if extra:
        setup['grants'].append(dict(setup['grants'][0], **extra))
        path.write_text(json.dumps(setup))
    enable(app)
    return actor, reporter


def test_fresh_window_and_new_shop_without_rules(tmp_path):
    app, admin, calls = setup_app(tmp_path)
    with TestClient(app) as c:
        actor, bot = issue(c, admin, ['ledger.read', 'ledger.report'])
        _, reporter = service(c, app, admin, tmp_path, principal=actor, shops=['351'])
        recorder = Recorder()
        install(app.state.database.sessions, recorder)
        editor = app.state.settings.ledger_policy_file
        initial = editor.read_bytes()
        workers = [uuid4().hex for _ in range(3)]
        items = []
        for index in range(14):
            shop = str(351 + index)
            row = receipt(shop, workerId=workers[index % 3])
            if index == 0:
                ai = c.post(URL+'/register', headers=bot, json=intent(row))
                assert ai.status_code == 200
            if index == 2:
                row = receipt(shop, workerId=workers[index % 3], status='failed', vendorProductId=None,
                              skuLinks=[], confirmedAt=None)
            answer = post(c, reporter, row)
            assert post(c, reporter, row) == answer
            item, = read(c, reporter, taskId=answer['taskId'])
            assert item['shopId'] == shop and item['windowId'] == row['workerId']
            assert item['state'] == ('failed' if index == 2 else 'completed')
            items.append(item)
        assert ai.json()['taskId'] == items[0]['taskId']
        again = c.post(URL+'/register', headers=bot, json=intent(receipt('351')))
        assert again.json()['taskId'] == items[0]['taskId']
        assert len(read(c, bot)) == 1 and not read(c, bot, taskId=items[1]['taskId'])
        assert not read(c, reporter, kind='listing')
        assert len({r['taskId'] for r in items}) == len(read(c, admin)) == 14
        # A new shop in a new product group appears without an account list rewrite.
        extra = receipt('902', groupId=str(uuid4()), workerId=uuid4().hex)
        response = post(c, reporter, extra)
        assert read(c, reporter, taskId=response['taskId'])[0]['groupId'] == extra['groupId']
        assert len(read(c, admin)) == 15 and editor.read_bytes() == initial
        assert len({d['ledger_task_id'] for _,k,d in recorder.rows if k=='ledger.observe'}) == 15
        assert not calls
        save_evidence('shops-listing', existing=len(items), additional=1, rows=len(read(c,admin)),
                      replayed=len(items), workers=len(workers), logs=15, aiJoined=1)


def test_dedicated_receipts_only_and_cutover(tmp_path):
    app, admin, calls = setup_app(tmp_path)
    with TestClient(app) as c:
        actor, reporter = service(c, app, admin, tmp_path)
        other = str(uuid4())
        row = receipt('352', groupId=other)
        post(c, admin, row, 403)
        post(c, reporter, dict(row, shopId='123'), 409)
        post(c, reporter, refresh(row, source='external'), 403)
        # Use the configured cutover, even when the requests above cross a second boundary.
        post(c, reporter, refresh(row, startedAt=app.state.settings.ledger_shop_since - 1), 403)
        assert c.post(URL+'/register', headers=reporter, json=intent(row)).status_code == 403
        assert c.post('/api/v1/marketing/runs', headers=reporter, json={}).status_code == 403
        with app.state.database.sessions.begin() as db:
            db.execute(text("CREATE TRIGGER fail BEFORE INSERT ON ops_task_ledger "
                            "WHEN NEW.kind='listing' BEGIN SELECT RAISE(ABORT,'offline'); END"))
        post(c,reporter,row,409)
        assert not read(c,admin)
        with app.state.database.sessions.begin() as db:
            db.execute(text("DROP TRIGGER fail"))
        one = post(c, reporter, row)
        assert c.patch('/api/v1/tokens/'+actor, headers=admin, json={'groupIds':[SOURCE_GROUP_ID]}).is_success
        post(c, reporter, row, 403)
        assert not read(c, reporter, taskId=one['taskId'])
        assert c.patch('/api/v1/tokens/'+actor, headers=admin, json={'groupIds':None}).is_success
        assert post(c,reporter,row) == one
        app.state.settings = replace(app.state.settings, ledger_shop_since=None)
        post(c,reporter,row,403)
        enable(app)
        assert post(c,reporter,row) == one
        assert c.delete('/api/v1/tokens/'+actor, headers=admin).is_success
        post(c,reporter,row,401)
        assert len(read(c,admin)) == 1 and not calls


def test_promotion_follows_authorized_runs_and_late_shop_links(context, tmp_path):
    c, app, admin, _ = context
    recorder = configure(app, tmp_path)
    enable(app)
    initial = app.state.settings.ledger_policy_file.read_bytes()
    db = app.state.database
    with db.sessions.begin() as s:
        for index in range(11):
            run, _ = order(s, str(700 + index), [PID])
            deliver(s, run, [PID], failure={1:'TIMEOUT', 2:'SESSION_INVALID'}.get(index))
        order(s, '850', [PID], age=80)
        order(s, '851', [PID], operation='list')
        wrong, wrong_job = order(s, '852', [PID])
        s.get(RpaTask,wrong_job).local_shop_id = 'another'
        s.execute(text("CREATE TRIGGER fail BEFORE INSERT ON ops_task_ledger "
                       "WHEN NEW.shop_id='703' BEGIN SELECT RAISE(ABORT,'down'); END"))
    poll(app)
    poll(app)
    assert len(read(c,admin,kind='promotion')) == 10
    with db.sessions.begin() as s:
        assert s.get(MarketingRun,wrong.id).ledger_state is None
        s.execute(text("DROP TRIGGER fail"))
        later, _ = order(s,'999',[PID])
    poll(app)
    with db.sessions.begin() as s:
        deliver(s,s.get(MarketingRun,later.id),[PID])
    poll(app)
    poll(app)
    rows = read(c,admin,kind='promotion')
    assert len(rows)==len({r['shopId'] for r in rows})==12
    by_shop = {r['shopId']:r for r in rows}
    assert by_shop['701']['state']=='review' and by_shop['702']['state']=='failed'
    assert sum(r['state']=='completed' for r in rows)==10
    assert len({d['ledger_task_id'] for _,k,d in recorder.rows if k=='ledger.observe'})==12
    # No more pending marketing jobs. New evidence still links the original row.
    post(c,admin,receipt('121',verifiedShopId='999',vendorProductId=PID))
    poll(app)
    linked, = read(c,admin,kind='promotion',shopId='999')
    assert linked['listingTaskId'] and linked['taskId']==by_shop['999']['taskId']
    assert app.state.settings.ledger_policy_file.read_bytes() == initial
    with db.sessions.begin() as s:
        assert all(t.attempt==0 for t in s.scalars(select(RpaTask)))
        assert set(s.scalars(pending_shops(app.state.settings.ledger_shop_since)))=={'852'}
        assert len(s.scalars(select(Task).where(Task.kind=='promotion')).all())==12
    save_evidence('shops-promotion', existing=11, additional=1, rows=len(rows), logs=12, restored=1,
                  failed=1, review=1, completed=10)
