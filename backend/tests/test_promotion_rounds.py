"""Real ledger, marketing protocol and database, no connection to a shop."""
from concurrent.futures import ThreadPoolExecutor
import json
import secrets
from threading import Barrier
import time
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.config import Settings
from app.ledger_rules import PROMOTION_SOURCE
from app.main import create_app
from app.marketing.delivery import apply_marketing_result
from app.marketing.ledger import reconcile
from app.marketing.models import MarketingRun
from app.rpa_queue.models import RpaTask
from app.selection.models import SOURCE_GROUP_ID
from app.selection.worker_delivery import Terminal
from app.sourcing.ledger_logs import install
from app.task_ledger import Task, registration
from test_foundation import context
from test_ledger_actions import save_evidence
from test_ledger_listing import activate, post, read, receipt
from test_ledger_scopes import issue
from test_marketing_api import prepared
from test_marketing_queue import add_run
from test_shared_ledger import URL
from test_sourcing_ledger_logs import Recorder
from test_sourcing_postgres import sourcing_database_url


SHOPS = ['123', '124', '125']
LIB = 'manual:987654321'
PID = '880000001'


def configure(app, tmp, *other):
    activate(app, tmp)
    file = app.state.settings.ledger_policy_file
    config = json.loads(file.read_text())
    grant = dict(principal='master', source=PROMOTION_SOURCE, kind='promotion',
                 allGroups=True, groups=[], shops=SHOPS)
    config['grants'].extend([grant, *[dict(grant, **extra) for extra in other]])
    config['promotionSince'] = int(time.time()) - 60
    file.write_text(json.dumps(config))
    logs = Recorder()
    install(app.state.database.sessions, logs)
    return logs


def poll(app):
    reconcile(app.state.database, app.state.settings, {})


def intent(key, pid=PID, shop='123'):
    return dict(kind='promotion', source=PROMOTION_SOURCE, objectId=pid, groupId=SOURCE_GROUP_ID,
                shopId=shop, goal='verified', eventId=uuid4().hex, attemptId=str(uuid4()),
                requestKey=key, observedAt=int(time.time()))


def order(s, shop, ids, activity='456', promo='full_discount', operation='add', age=0):
    rid, execution = add_run(s, device=str(uuid4()), shop=shop, activity=activity, operation=operation)
    run = s.get(MarketingRun, rid)
    run.created_at = run.updated_at = int(time.time()) - age
    run.activity_id = activity
    products = {'productIds':ids}
    if promo == 'newcomer_gift':
        products = {'giftProducts':[dict(productId=pid, amountYuan=6) for pid in ids]}
    run.request = dict(run.request, promotionType=promo, **products)
    return run, execution


def deliver(s, run, ids, *, reused=(), failure=None):
    data = dict(activity_id=run.activity_id, requested_product_ids=ids, preserved_originals=True)
    if run.operation == 'remove':
        data.update(removed_product_ids=ids, absent_product_ids=[], before_count=len(ids), after_count=0)
    else:
        data.update(added_product_ids=[pid for pid in ids if pid not in reused], already_product_ids=list(reused),
                    before_count=len(reused), after_count=len(ids))
    if run.request.get('promotionType') == 'newcomer_gift':
        data.update(updated_product_ids=[], product_amounts=[dict(product_id=p, amount_yuan=6) for p in ids])
    ctx = dict(platform_shop_id=run.platform_shop_id, operation=run.operation)
    result = (Terminal(status='failed', error_code=failure, error_message='test') if failure
              else Terminal(status='success', result=dict(kind='douyin.marketing', data=data, **ctx)))
    apply_marketing_result(s, UUID(run.device_id), dict(correlation_id=run.id, local_shop_id=run.local_shop_id,
                                                       **ctx), result)


def test_ai_and_real_marketing_use_one_number_in_either_order(context, tmp_path, monkeypatch):
    c, app, auth, _, body = prepared(context, monkeypatch)
    actor, bot = issue(c, auth, ['ledger.read', 'ledger.report'])
    logs = configure(app, tmp_path, dict(principal=actor, shops=['123']))
    db = app.state.database
    items = body['productIds'] = [PID, '880000002']
    sale = post(c, auth, receipt(verifiedShopId='123', vendorProductId=PID))
    first = intent(body['requestKey'])
    register = URL + '/register'
    assert c.post(register, headers=bot, json=dict(first, shopId='124')).status_code == 403
    assert c.post(register, headers=bot, json=dict(first, requestKey=None)).status_code == 409
    start = c.post(register, headers=bot, json=first)
    assert start.status_code == 200, start.text
    tid = start.json()['taskId']
    assert c.post(register, headers=bot, json=dict(first, objectId=items[1])).status_code == 409
    for _ in range(2):
        assert c.post('/api/v1/marketing/runs', headers=auth, json=body).is_success
    poll(app)
    with db.sessions.begin() as s:
        run = s.scalars(select(MarketingRun)).one()
        rid = run.id
        execution = s.scalars(select(RpaTask)).one()
        assert execution.attempt == 0
        deliver(s, run, items, reused=items[1:])
    poll(app)
    poll(app)
    rows = read(c, bot, kind='promotion')
    assert len(rows) == 2
    linked, = read(c, bot, productLibraryId=LIB)
    assert linked['taskId'] == tid and linked['listingTaskId'] == sale['taskId']
    assert linked['marketingRunId'] == rid and linked['resultType'] == 'executed'
    assert c.post(register, headers=bot, json=first).json() == start.json()
    later = c.post(register, headers=bot, json=intent(body['requestKey'], items[1]))
    assert later.status_code == 200, later.text
    pending, = [r for r in rows if r['objectId'] == items[1]]
    assert pending['taskId'] == later.json()['taskId'] and pending['resultType'] == 'reused'
    assert pending['linkState'] == 'pending' and pending['groupId'] is None
    assert c.post(register, headers=auth, json=intent(body['requestKey'], '880000003')).status_code == 409
    assert c.post(register, headers=auth, json=intent(body['requestKey'], shop='125')).status_code == 409
    assert {data['ledger_task_id'] for _, _, data in logs.rows if data.get('task_id') == execution.id} == {
        tid, pending['taskId']}
    save_evidence('promotion-join', aiBefore=tid, aiAfter=pending['taskId'], run=rid, queueRows=1,
                  receipts=len(rows), linkedListing=sale['taskId'])


def test_same_product_overlapping_rounds_outage_late_proof_and_reboot(context, tmp_path):
    c, app, auth, _ = context
    logs = configure(app, tmp_path)
    db = app.state.database
    with db.sessions.begin() as s:
        runs = []
        for shop, error in zip(SHOPS, [None, 'SESSION_INVALID', 'TIMEOUT']):
            run, _ = order(s, shop, [PID])
            runs.append(run.id)
            deliver(s, run, [PID], failure=error)
        other, _ = order(s, '125', [PID], '457')
        deliver(s, other, [PID])
        third, _ = order(s, '125', [PID], '458')
        deliver(s, third, [PID], failure='TIMEOUT')
        order(s, '126', [PID])
        order(s, '124', [PID], age=100)
        order(s, '123', [PID], operation='list')
        s.execute(text("CREATE TRIGGER down BEFORE INSERT ON ops_task_ledger WHEN NEW.kind='promotion' "
                       "AND NEW.shop_id='124' BEGIN SELECT RAISE(ABORT,'down'); END"))
    poll(app)
    poll(app)
    observed = read(c, auth, kind='promotion')
    assert len(observed) == 4 and {x['shopId'] for x in observed} == {'123','125'}
    assert not any(data['shop_id']=='124' for _, _, data in logs.rows)
    with db.sessions.begin() as s:
        run = s.get(MarketingRun, runs[1])
        assert run.state == 'failed' and run.ledger_state is None
        assert all(t.attempt == 0 for t in s.scalars(select(RpaTask)))
        s.execute(text('DROP TRIGGER down'))
    poll(app)
    poll(app)
    rows = {r['marketingRunId']: r for r in read(c, auth, kind='promotion')}
    assert len(rows) == 5
    assert [rows[i]['state'] for i in runs] == ['completed','failed','review']
    assert rows[third.id]['state'] == 'review' and rows[other.id]['state'] == 'completed'
    # Delayed lookup binds the same self-issued ID in its own shop only.
    post(c, auth, receipt(verifiedShopId='125', vendorProductId=PID))
    with db.sessions.begin() as s:
        prev = s.get(MarketingRun, runs[2])
        prev.state = 'resolved'
        prev.result = dict(acknowledged=True, observedState='applied', verificationTaskId=str(uuid4()))
    poll(app)
    poll(app)
    linked = read(c, auth, kind='promotion', productLibraryId=LIB)
    assert {r['shopId'] for r in linked} == {'125'} and len(linked) == 3
    now = {r['marketingRunId']:r for r in read(c, auth, kind='promotion')}
    assert now[runs[2]]['resultType'] == 'business' and now[third.id]['state'] == 'review'
    assert {i:t['taskId'] for i,t in now.items()} == {i:t['taskId'] for i,t in rows.items()}
    save_evidence('promotion-outage', independentShops=len(SHOPS), runs=len(rows), failuresInjected=2,
                  recovered=len(rows)-len(observed), duplicates=len(now)-len(rows),
                  lateLinks=len(linked), pending=sum(r['state']=='review' for r in now.values()))


def test_postgres_500_products_three_shops_concurrent_reporters(tmp_path, sourcing_database_url):
    settings = Settings(sourcing_database_url, tmp_path, secrets.token_urlsafe(40), secrets.token_urlsafe(40))
    app = create_app(settings)
    auth = {'Authorization':'Bearer ' + settings.admin_token}
    now = int(time.time())
    with TestClient(app) as c:
        db = app.state.database
        logs = configure(app, tmp_path)
        expected = {}
        with db.sessions.begin() as s:
            for j, shop in enumerate(SHOPS):
                promo = ['full_discount', 'newcomer_gift', 'single_discount'][j]
                for offset in range(0, 500, 50):
                    ids = []
                    for i in range(offset, offset + 50):
                        pid, lib = str(80000000000+i*10+j), 'manual:' + str(90000000+i)
                        row = registration(kind='listing', window=None, object_type='product', object_id=lib,
                            group=SOURCE_GROUP_ID, origin='receipt', now=now-5, step='verify', event=pid)
                        row.source_scope, row.shop_id = 'pdc', str(121+j)
                        row.state, row.closed_at, row.finished_at = 'completed', now-3, now-3
                        row.detail = dict(linkState='verified', platformShopId=shop, platformProductId=pid)
                        s.add(row)
                        expected[shop, pid] = (row.id, lib)
                        ids.append(pid)
                    run, _ = order(s, shop, ids, str(500+offset), promo, 'remove' if j == 2 else 'add')
                    if not j and not offset:
                        first = intent(run.request_key, ids[0], shop)
                    deliver(s, run, ids)
        barrier = Barrier(6)

        def race(i):
            barrier.wait(timeout=20)
            if i < 2:
                return poll(app)
            body = first if i < 4 else dict(first, eventId=uuid4().hex)
            reply = c.post(URL + '/register', headers=auth, json=body)
            assert reply.is_success, reply.text
            return reply.json()['taskId']

        with ThreadPoolExecutor(max_workers=6) as pool:
            replies = list(pool.map(race, range(6)))[2:]
        assert len(set(replies)) == 1
        poll(app)
        poll(app)
        with db.sessions() as s:
            rows = s.scalars(select(Task).where(Task.kind=='promotion')).all()
            assert len(rows) == len(expected) == 1500
            assert {r.id for r in rows} >= set(replies)
            assert all(r.state == 'completed' and r.closed_at for r in rows)
            actual = {(r.shop_id, r.object_id):(r.detail['listingTaskId'],r.detail['productLibraryId']) for r in rows}
            assert actual == expected
            jobs = s.scalars(select(RpaTask)).all()
            assert len(jobs) == 30 and not any(t.attempt for t in jobs)
            observed = [data for _, action, data in logs.rows if action=='ledger.observe']
            assert len(observed) == len(rows)
            assert {d['ledger_task_id'] for d in observed} == {t.id for t in rows}
            assert {d['task_id'] for d in observed} == {t.id for t in jobs}
            assert len(read(c, auth, productLibraryId='manual:90000000', kind='promotion')) == 3
            save_evidence('promotion-scale', products=500, shops=SHOPS, softwareOrders=len(jobs),
                ledgerIds=len(rows), verifiedLinks=len(actual), duplicates=len(rows)-len(actual),
                concurrentAiReplies=len(replies), distinctFirstIds=len(set(replies)), logs=len(observed),
                samples={shop:next(t.id for t in rows if t.shop_id==shop) for shop in SHOPS})


def test_gift_create_checkpoint_and_second_round_no_group_needed(context, tmp_path, monkeypatch):
    from test_marketing_gift_create import claim_and_deliver, prepared as gift, success_receipt

    c, app, admin, device, body = gift(context, monkeypatch)
    logs = configure(app, tmp_path)
    data = intent(body['requestKey'], '1001')
    del data['groupId']
    first = c.post(URL + '/register', headers=admin, json=data)
    assert first.is_success, first.text
    assert c.post('/api/v1/marketing/runs', headers=admin, json=body).status_code == 202
    poll(app)
    _, delivered = claim_and_deliver(c, device, success_receipt())
    assert delivered.status_code == 200
    poll(app)
    one, = read(c, admin, objectId='1001')
    assert one['taskId'] == first.json()['taskId'] and one['activityId'] == '777'
    assert one['operation'] == 'create' and one['state'] == 'completed'
    assert one['promotionType'] == 'newcomer_gift'
    assert len(logs.rows) == 4
    assert all(d['object_type'] is None and d['object_id'] is None for _, _, d in logs.rows)
    body['requestKey'] = str(uuid4())
    assert c.post('/api/v1/marketing/runs', headers=admin, json=body).status_code == 202
    poll(app)
    two = read(c, admin, kind='promotion', objectId='1001')
    assert len(two) == 2 and {r['state'] for r in two} == {'completed','pending'}
    assert c.post(URL + '/register', headers=admin, json=intent(body['requestKey'],'1001')).json()[
        'taskId'] != one['taskId']


def test_cutover_never_forks_a_run_or_writes_old_history(context, tmp_path):
    c, app, admin, _ = context
    configure(app, tmp_path)
    path = app.state.settings.ledger_policy_file
    now = int(time.time())
    config = json.loads(path.read_text())
    config['marketing'] = [dict(shopId='123', groupId=SOURCE_GROUP_ID, since=now-180)]
    path.write_text(json.dumps(config))
    db = app.state.database
    with db.sessions.begin() as s:
        old, _ = order(s, '123', [PID], age=100)
        new, _ = order(s, '123', [PID], '479')
        order(s, '123', [PID], '480', age=200)
    poll(app)
    initial = read(c, admin, kind='promotion')
    assert len(initial) == 2 and sum('requestKey' in r for r in initial) == 1
    with db.sessions.begin() as s:
        for row in [old, new]:
            deliver(s, s.get(MarketingRun, row.id), [PID])
    path.write_text(json.dumps({k:v for k,v in config.items() if k != 'promotionSince'}))
    poll(app)
    paused = read(c, admin, kind='promotion')
    assert len(paused) == 2
    assert {r['attemptId']:r['state'] for r in paused} == {old.id:'completed', new.id:'pending'}
    path.write_text(json.dumps(config))
    poll(app)
    resumed = read(c, admin, kind='promotion')
    assert {t['taskId'] for t in resumed if t['state']=='completed'} == {t['taskId'] for t in initial}


def test_scoped_shop_and_group_require_verified_link(context, tmp_path):
    c, app, admin, _ = context
    actor, bot = issue(c, admin, ['ledger.read', 'ledger.report'])
    configure(app, tmp_path, dict(principal=actor, shops=['123'], allGroups=False, groups=[SOURCE_GROUP_ID]))
    with app.state.database.sessions.begin() as s:
        run, _ = order(s, '123', [PID])
        order(s, '124', [PID])
    poll(app)
    assert not read(c, bot, kind='promotion')
    payload = intent(run.request_key)
    assert c.post(URL+'/register', headers=bot, json=payload).status_code == 403
    post(c, admin, receipt(verifiedShopId='123', vendorProductId=PID))
    poll(app)
    single, = read(c, bot, kind='promotion')
    assert single['shopId'] == '123' and single['productLibraryId'] == LIB
    assert c.post(URL+'/register', headers=bot, json=payload).json()['taskId'] == single['taskId']
    assert not read(c, bot, platformShopId='124', platformProductId=PID)
    assert not read(c, bot, platformShopId='121', platformProductId=PID)
    assert len(read(c, admin, platformShopId='123', platformProductId=PID)) == 2
