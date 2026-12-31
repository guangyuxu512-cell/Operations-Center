"""Stage 07: actual HTTP handlers, isolated data, no network or platform activity."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
import secrets
from threading import Barrier
import time
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.config import Settings
from app.ledger_actions import KINDS
from app.main import create_app
from app.reporting.models import ReportingOutbox
from app.selection.models import Group, SOURCE_GROUP_ID
from app.sourcing.ledger import tick
from test_attribute_backfill import BACKFILL
from test_automatic_candidate_ledger import sync
from test_ledger_batches import BATCHES, done, enable, make_batch
from test_ledger_options import URL, access, group, report
from test_native_collector import issue, sample_capture, worker_payload
from test_pricing_correction import library, transferred
from test_product_pricing import matched_draft, multiple_skus, plan_body
from test_sourcing import setup_app
from test_sourcing_ledger_logs import Recorder
from test_sourcing_postgres import sourcing_database_url


def turn_on(app, enabled=True):
    sessions = enable(app)
    app.state.settings = replace(app.state.settings, ledger_candidate_actions=enabled,
                                 collector_enabled=True, native_collector_enabled=True)
    sessions.configure(info={**sessions.kw['info'], 'ledger_candidate_actions':enabled, 'log_ledger':True})


class Library:
    def __init__(self):
        self.writes = []
        self.mode = 'ok'

    def __call__(self, request):
        if request.method == 'POST':
            product = json.loads(request.content)
            self.writes.append(product['transferRef'])
            if self.mode == 'lost':
                raise httpx.ReadTimeout('simulated')
            if self.mode == 'rejected':
                return httpx.Response(422)
            return httpx.Response(200, json={'productId':'manual:987654321'})
        assert request.method == 'GET'
        if request.url.path.endswith('/manual:987654321'):
            return httpx.Response(200, json={'transferRef':self.writes[0]})
        items = [dict(product_id='manual:987654321', source_product_id='123456789',
                      source_platform='douyin')] if self.mode == 'found' else []
        return httpx.Response(200, json={'items':items})


@pytest.fixture
def setup(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    app.state.log_agent = Recorder()
    mock = Library()
    app.state.product_library_transport = httpx.MockTransport(mock)
    with TestClient(app) as client:
        app.state.settings = replace(app.state.settings,
            product_library_write_token_file=app.state.settings.product_library_token_file)
        # This fixture creates only the business data, before enrollment.
        cid, base, _ = multiple_skus(client, admin)
        turn_on(app)
        yield client, admin, cid, base, mock


def rows(client, admin, kind=None):
    response = client.get(URL, headers=admin, params={'kind':kind} if kind else {})
    assert response.is_success
    return [item for item in response.json()['items'] if item['kind'] in KINDS]


def move(client, admin, cid, gid):
    assert client.patch('/api/v1/candidates/'+cid+'/group', headers=admin, json={'groupId':gid}).is_success


def supplement(client, admin, cid, *, retry=False):
    res = client.post(BACKFILL, headers=admin, json={'candidateIds':[cid], 'retry':retry})
    assert res.status_code == 202
    return res.json()['items'][0]['taskId']


def capture():
    product = sample_capture('123456789')
    product['attributes'] = [{'propertyId':'3127', 'name':'材质', 'values':['塑料']}]
    return product


def fail(db, active):
    with db.sessions.begin() as session:
        for op in ('INSERT', 'UPDATE'):
            sql = (f"CREATE TRIGGER break_{op} BEFORE {op} ON ops_task_ledger "
                   "WHEN NEW.kind IN ('attributes','pricing','transfer') "
                   "BEGIN SELECT RAISE(ABORT,'offline'); END" if active else f'DROP TRIGGER break_{op}')
            session.execute(text(sql))


def retries(db):
    with db.sessions() as session:
        return session.scalars(select(ReportingOutbox).where(ReportingOutbox.state == 'ledger_retry')).all()


def save_evidence(name, **data):
    path = os.getenv('OPS_ACTION_RESULTS')
    if path:
        Path(path, name + '.json').write_text(json.dumps(data, sort_keys=True, indent=2), encoding='utf-8')


@pytest.mark.parametrize('mode', ['ai-first', 'software-first', 'outage'])
def test_one_candidate_three_actions_even_after_restart(setup, mode):
    client, admin, cid, base, mock = setup
    app, db = client.app, client.app.state.database
    worker = issue(client, admin, '采集', ['collection.worker'])
    bot, browser = access(client, admin), worker_payload()
    first, other = group(client, admin, '自由新建'), group(client, admin, '临时移出')
    move(client, admin, cid, first)
    assert rows(client, admin) == []
    intents = {k:report(cid, first, k, 'transferred' if k=='transfer' else 'verified') for k in KINDS}
    original = {}
    if mode == 'ai-first':
        for kind, intent in intents.items():
            answer = client.post(URL+'/register', headers=bot, json=intent)
            assert answer.is_success
            original[kind] = answer.json()['taskId']
    if mode == 'outage':
        fail(db, True)
    jid = supplement(client, admin, cid)
    assert supplement(client, admin, cid) == jid
    assert sync(client, worker, browser)['task']['taskId'] == jid
    move(client, admin, cid, other)
    feedback = dict(taskId=jid, status='saved', capture=capture())
    for _ in range(2):
        assert sync(client, worker, browser, feedback)['acknowledged'] == [jid]
    pricing = base + '/pricing-plan'
    body = plan_body()
    body['skuPrices'].pop()
    assert client.put(pricing, headers=admin, json=body).is_success
    if mode != 'outage':
        partial, = rows(client, admin, 'pricing')
        assert partial['state'] == 'running' and not partial['closedAt']
    move(client, admin, cid, first)
    assert client.put(pricing, headers=admin, json=plan_body(1)).is_success
    assert client.put(pricing, headers=admin, json=plan_body(1)).status_code == 409
    assert client.put(pricing, headers=admin, json=plan_body(2)).is_success
    assert client.put(base+'/ai-draft', headers=admin, json=matched_draft()).is_success
    for _ in range(2):
        result = client.post(base+'/transfer', headers=admin, json={})
        assert result.json() == {'status':'completed', 'productId':'manual:987654321'}
    assert len(mock.writes) == 1
    if mode == 'outage':
        assert rows(client, admin) == []
        assert len(retries(db)) == 3
        for intent in intents.values():
            assert client.post(URL+'/register', headers=bot, json=intent).status_code == 409
        now = int(time.time())
        for offset in (1, 17):
            tick(db, app.state.settings, now + offset, 0, False)
            assert len(retries(db)) == 3
        fail(db, False)
        db.engine.dispose()  # New sessions and connections, persisted recovery queue only.
        for offset in (100, 500):
            tick(db, app.state.settings, now + offset, 0, False)
        assert not retries(db)
    items = rows(client, admin)
    assert len(items) == 3 and {t['kind'] for t in items} == set(KINDS)
    assert all(t['objectId']==cid and t['state']=='completed' and t['closedAt'] for t in items)
    ids = {t['kind']:t['taskId'] for t in items}
    assert not original or original == ids
    for kind, intent in intents.items():
        if original:
            assert client.post(URL+'/register', headers=bot, json=intent).json()['taskId'] == ids[kind]
        fresh = dict(intent, eventId=uuid4().hex, attemptId=str(uuid4()))
        answer = client.post(URL+'/register', headers=bot, json=fresh)
        assert answer.json()['taskId'] == ids[kind] and answer.json()['automatic']
        assert client.post(URL+'/register', headers=bot, json=fresh).json() == answer.json()
    assert rows(client, admin) == items
    transfer, = rows(client, admin, 'transfer')
    assert transfer['productLibraryId'] == 'manual:987654321'
    lookup = {'productLibraryId':transfer['productLibraryId']}
    assert client.get(URL, headers=bot, params=lookup).json()['items'] == [transfer]
    assert client.get(URL, headers=access(client, admin, [other]), params=lookup).json()['items'] == []
    assert client.get(URL, headers=admin, params={'productLibraryId':'123456789'}).status_code == 422
    assert len(mock.writes) == 1
    linked = {context.get('ledger_task_id') for _, action, context in app.state.log_agent.rows
              if action=='ledger.observe' and context.get('task_id')}
    assert linked >= set(ids.values())
    save_evidence(mode, ids=ids, candidate=cid, product=transfer['productLibraryId'],
                  logs=sorted(linked.intersection(ids.values())), registered=len(items),
                  duplicate=len(items)-len(ids), writes=len(mock.writes), recovered=3 if mode=='outage' else 0)


def test_late_batch_cannot_reopen_finished_actions_after_move(setup):
    client, admin, cid, base, mock = setup
    worker = issue(client, admin, '采集', ['collection.worker'])
    browser = worker_payload()
    job = supplement(client, admin, cid)
    assert sync(client, worker, browser)['task']['taskId'] == job
    sync(client, worker, browser, dict(taskId=job, status='saved', capture=capture()))
    assert client.put(base+'/pricing-plan', headers=admin, json=plan_body()).is_success
    assert client.post(base+'/transfer', headers=admin, json={}).is_success
    before = rows(client, admin)
    assert len(before) == 3 and all(item['closedAt'] for item in before)
    gid = group(client, admin, '移组后再建批')
    move(client, admin, cid, gid)
    for kind in KINDS:
        batch = make_batch(gid, kind=kind, objectIds=[cid])
        assert client.post(BATCHES, headers=admin, json=batch).status_code == 409
    assert rows(client, admin) == before and len(mock.writes) == 1


def test_attribute_retry_and_late_receipt_after_move(setup):
    client, admin, cid, _, _ = setup
    worker = issue(client, admin, '采集', ['collection.worker'])
    browser = worker_payload()
    task = supplement(client, admin, cid)
    assert sync(client, worker, browser)['task']['taskId'] == task
    failed = dict(taskId=task, status='saved', capture=sample_capture('123456789'))
    sync(client, worker, browser, failed)
    first, = rows(client, admin)
    assert first['state']=='retry' and first['reason']=='missing_data' and not first['closedAt']
    move(client, admin, cid, group(client, admin, '任意改组'))
    retry = supplement(client, admin, cid, retry=True)
    assert retry != task and sync(client, worker, browser, failed)['task']['taskId'] == retry
    saved = dict(taskId=retry, status='saved', capture=capture())
    assert sync(client, worker, browser, saved)['acknowledged'] == [retry]
    sync(client, worker, browser, failed)
    final, = rows(client, admin)
    assert final['taskId'] == first['taskId'] and final['state']=='completed'
    assert final['sourceJobIds'] == sorted([task, retry]) and final['retries']==1
    assert client.get(URL, headers=access(client, admin, [first['groupId']])).json()['items'] == []


def test_pricing_real_change_and_duplicate_terms_in_same_second(setup, monkeypatch):
    client, admin, cid, base, _ = setup
    now = int(time.time())
    monkeypatch.setattr(time, 'time', lambda: now)
    body = plan_body()
    for stage in body['stages']:
        del stage['id']  # client allows the server to assign ids
    for i in range(2):
        assert client.put(base+'/pricing-plan', headers=admin, json=dict(body, expectedVersion=i)).is_success
    original, = rows(client, admin, 'pricing')
    assert original['state'] == 'completed'
    for i, value in enumerate(('22','20'), 2):
        body['skuPrices'][0]['normalPrice'] = value
        assert client.put(base+'/pricing-plan', headers=admin, json=dict(body, expectedVersion=i)).is_success
    history = rows(client, admin, 'pricing')
    assert len(history) == 3
    latest, = set(row['taskId'] for row in history) - set(row.get('previousTaskId') for row in history)
    intent = report(cid, SOURCE_GROUP_ID, 'pricing', 'verified')
    assert client.post(URL+'/register', headers=admin, json=intent).json()['taskId'] == latest
    stale = dict(intent, eventId=uuid4().hex, previousTaskId=original['taskId'])
    assert client.post(URL+'/register', headers=admin, json=stale).status_code == 409
    redo = dict(stale, previousTaskId=latest)
    ack = client.post(URL+'/register', headers=admin, json=redo).json()
    assert ack['taskId'] not in {row['taskId'] for row in history}
    rework = make_batch(SOURCE_GROUP_ID, kind='pricing', objectIds=[cid])
    batch = client.post(BATCHES, headers=admin, json=rework).json()['taskId']
    assert client.put(base+'/pricing-plan', headers=admin, json=dict(body, expectedVersion=4)).is_success
    final, = rows_by_id(client, admin, ack['taskId'])
    assert final['state']=='completed' and final['previousTaskId']==latest
    assert final['batchId']==batch and client.get(BATCHES+'/'+batch, headers=admin).json()['finished']==1
    assert client.post(BATCHES, headers=admin, json=rework).json()['taskId']==batch
    assert len(rows(client, admin, 'pricing')) == 4


def rows_by_id(client, headers, task_id):
    return client.get(URL, headers=headers, params={'taskId':task_id}).json()['items']


def test_one_price_per_sku_and_batch_adoption(setup):
    client, admin, cid, base, _ = setup
    bot = access(client, admin)
    parent = client.post(BATCHES, headers=bot, json=make_batch(SOURCE_GROUP_ID, kind='pricing')).json()['taskId']
    batch = BATCHES+'/'+parent
    claim = client.post(batch+'/claim', headers=bot, json={'eventId':'one'}).json()
    premature = done(claim, outcome='verified', step='verify')
    assert client.post(URL+'/events', headers=bot, json=premature).status_code == 409
    for index, sku in enumerate(('black', 'white')):
        assert client.put(base+'/skus/'+sku+'/pricing-plan', headers=admin, json={
            'normalPrice':'20','expectedVersion':0,'discountZhe':'5','captureVersion':'a'*64}).is_success
        item, = rows(client, admin)
        assert item['taskId']==claim['taskId'] and not item['leaseUntil']
        assert client.get(batch, headers=bot).json()['finished'] == index
        assert client.post(batch+'/claim', headers=bot, json={'eventId':uuid4().hex}).json()['taskId'] is None
    assert item['state'] == 'completed' and item['batchId'] == parent
    assert client.post(URL+'/events', headers=bot, json=premature).status_code == 409


def test_sale_price_patch_draft_and_no_price_do_not_double_count(setup):
    client, admin, cid, base, _ = setup
    draft = matched_draft()
    assert client.put(base+'/ai-draft', headers=admin, json=draft).is_success
    assert rows(client, admin) == []
    draft['skus'][0]['salePrice'] = '23'
    assert client.put(base+'/ai-draft', headers=admin, json=draft).is_success
    first, = rows(client, admin)
    assert first['state']=='running'
    for amount in ('27', '27.00'):
        assert client.patch(base+'/skus/black/sale-price', headers=admin,
                            json={'captureVersion':'a'*64,'salePrice':amount}).is_success
    finished, = rows(client, admin)
    assert finished['state']=='completed' and first['taskId']==finished['taskId']


def test_verified_correction_uses_request_and_never_backfills_transfer(tmp_path):
    app, admin, _ = setup_app(tmp_path, legacy_pricing=True)
    with TestClient(app) as client:
        _, base, code, correction = transferred(client, admin)
        turn_on(app)
        app.state.product_library_transport, _ = library(code, price='32.00')
        assert client.post(base+'/pricing-correction', headers=admin, json=correction).status_code==409
        assert rows(client, admin) == []
        app.state.product_library_transport, calls = library(code)
        for again in [False, True]:
            answer = client.post(base+'/pricing-correction', headers=admin, json=correction)
            assert answer.json()['replayed'] is again
        item, = rows(client, admin)
        assert item['state']=='completed' and item['sourceJobIds']==[correction['requestId']]
        assert item['kind']=='pricing' and all(method=='GET' for method, _ in calls)


@pytest.mark.parametrize('error', ['lost', 'rejected'])
def test_transfer_reject_or_lost_reply_can_only_complete_on_verified_save(setup, error):
    client, admin, cid, base, mock = setup
    assert client.post(base+'/transfer', headers=admin, json={}).status_code == 409
    assert rows(client, admin) == []
    assert client.put(base+'/pricing-plan', headers=admin, json=plan_body()).is_success
    mock.mode = error
    assert client.post(base+'/transfer', headers=admin, json={}).status_code in (409,503)
    before, = rows(client, admin, 'transfer')
    assert before['state']==('review' if error=='lost' else 'retry')
    assert before['closedAt'] is None and 'productLibraryId' not in before
    for _ in range(2):
        tick(client.app.state.database, client.app.state.settings, int(time.time())+301, 0, True)
    assert len(mock.writes)==1
    assert rows(client, admin, 'transfer') == [before]
    mock.mode = 'found' if error=='lost' else 'ok'
    assert client.post(base+'/transfer', headers=admin, json={}).is_success
    assert len(mock.writes) == (1 if error=='lost' else 2)
    after, = rows(client, admin, 'transfer')
    assert after['state']=='completed' and after['taskId']==before['taskId']
    assert after['resultType']==('reused' if error=='lost' else 'executed')
    assert after['productLibraryId']=='manual:987654321'


def test_disabled_and_preexisting_actions_do_not_backfill(setup):
    client, admin, cid, base, mock = setup
    app = client.app
    assert Settings('', Path('.'), None, None).ledger_candidate_actions is False
    turn_on(app, False)
    jid = supplement(client, admin, cid)
    assert client.put(base+'/pricing-plan', headers=admin, json=plan_body()).is_success
    assert client.post(base+'/transfer', headers=admin, json={}).is_success
    assert rows(client, admin) == []
    turn_on(app)
    worker = issue(client, admin, '采集', ['collection.worker'])
    browser = worker_payload()
    assert sync(client, worker, browser)['task']['taskId']==jid
    sync(client, worker, browser, dict(taskId=jid, status='saved', capture=capture()))
    assert client.post(base+'/transfer', headers=admin, json={}).is_success
    assert supplement(client, admin, cid)==jid
    assert rows(client, admin)==[] and not retries(app.state.database)
    assert len(mock.writes)==1


def test_concurrent_reporting_and_execution_postgres(tmp_path, sourcing_database_url):
    settings = Settings(sourcing_database_url, tmp_path, secrets.token_urlsafe(40), secrets.token_urlsafe(40), legacy_candidate_pricing=True,
                        product_library_origin='https://pdc.example.test')
    app = create_app(settings)
    admin = {'Authorization':'Bearer '+settings.admin_token}
    mock = Library()
    app.state.product_library_transport = httpx.MockTransport(mock)
    with TestClient(app) as client:
        db = app.state.database
        with db.sessions.begin() as session:
            session.add(Group(id=SOURCE_GROUP_ID, name='初始', name_key='初始', purpose='sourcing', created_at=1))
        key = tmp_path/'mock'
        key.write_text('synthetic-only', encoding='utf-8')
        key.chmod(0o600)
        app.state.settings = replace(settings, product_library_write_token_file=key)
        cid, base, _ = multiple_skus(client, admin)
        turn_on(app)
        gid = group(client, admin, '任意组')
        move(client, admin, cid, gid)
        bot = access(client, admin)

        def race(kind, submit):
            barrier = Barrier(6)

            def run(i):
                barrier.wait(15)
                if i % 2:
                    intent = report(cid, gid, kind, 'transferred' if kind=='transfer' else 'verified')
                    response = client.post(URL+'/register', headers=bot, json=intent)
                    assert response.is_success
                    return response.json()['taskId']
                return submit().status_code

            with ThreadPoolExecutor(6) as pool:
                results = list(pool.map(run, range(6)))
            item, = rows(client, admin, kind)
            assert set(results[1::2]) == {item['taskId']}
            return sorted(results[::2])

        assert race('attributes', lambda: client.post(BACKFILL, headers=admin,
                    json={'candidateIds':[cid]})) == [202]*3
        worker = issue(client, admin, '采集', ['collection.worker'])
        browser = worker_payload()
        job = sync(client, worker, browser)['task']['taskId']
        sync(client, worker, browser, dict(taskId=job, status='saved', capture=capture()))
        assert race('pricing', lambda: client.put(base+'/pricing-plan', headers=admin,
                    json=plan_body())) == [200,409,409]
        assert race('transfer', lambda: client.post(base+'/transfer', headers=admin, json={})) == [200]*3
        items = rows(client, admin)
        assert len(items)==3 and all(t['state']=='completed' for t in items)
        for kind in KINDS:
            retry = make_batch(gid, kind=kind, objectIds=[cid])
            assert client.post(BATCHES, headers=bot, json=retry).status_code == 409
        assert rows(client, admin) == items
        assert not retries(db) and len(mock.writes)==1
        save_evidence('race', contenders=6, rounds=3, productWrites=len(mock.writes),
                      ledgerIds={t['kind']:t['taskId'] for t in items})


def test_retry_with_same_second_multiple_business_results(setup):
    client, admin, _, base, _ = setup
    db = client.app.state.database
    fail(db, True)
    for n, price in enumerate(('20', '21', '21', '20')):
        if n==2:
            fail(db, False)  # keep the first two facts ahead of subsequent writes
        body = plan_body(n)
        body['skuPrices'][0]['normalPrice'] = price
        assert client.put(base+'/pricing-plan', headers=admin, json=body).is_success
    assert rows(client, admin)==[] and len(retries(db))==1
    tick(db, client.app.state.settings, int(time.time())+31, 0, False)
    assert len(rows(client, admin))==3 and not retries(db)


def test_private_pricing_template_not_taken_over(setup, tmp_path):
    client, admin, _, base, _ = setup
    path = tmp_path/'policy.json'
    path.write_text(json.dumps({'templates':{'pricing':{'objectType':'candidate',
        'steps':['private'], 'outcomes':['ok']}}}))
    sessions = client.app.state.database.sessions
    sessions.configure(info={**sessions.kw['info'], 'ledger_policy_file':path})
    assert client.put(base+'/pricing-plan', headers=admin, json=plan_body()).is_success
    assert rows(client, admin)==[]
    assert not retries(client.app.state.database)


def test_already_registered_manual_work_can_finish_then_software_owns_new_work(setup):
    client, admin, cid, base, _ = setup
    bot = access(client, admin)
    turn_on(client.app, False)
    intent = report(cid, SOURCE_GROUP_ID, 'pricing', 'verified')
    old = client.post(URL+'/register', headers=bot, json=intent).json()
    turn_on(client.app)
    completed = done({**old, 'attemptId':intent['attemptId']}, outcome='verified', step='verify')
    assert client.post(URL+'/events', headers=bot, json=completed).is_success
    new = report(cid, SOURCE_GROUP_ID, 'pricing', 'verified')
    ack = client.post(URL+'/register', headers=bot, json=new).json()
    late = done({**ack, 'attemptId':new['attemptId']}, outcome='verified', step='verify')
    assert client.post(URL+'/events', headers=bot, json=late).status_code==409
    assert client.put(base+'/pricing-plan', headers=admin, json=plan_body()).is_success
    assert client.post(URL+'/events', headers=bot, json=late).status_code==409
    assert {row['taskId'] for row in rows(client, admin)}=={ack['taskId'],old['taskId']}


def test_no_phantom_task_or_log_on_transaction_rollback(setup):
    client, admin, cid, _, _ = setup
    app = client.app
    from app.ledger_actions import attributes
    from app.selection.models import Candidate, NativeAttributeBackfill
    with app.state.database.sessions() as session:
        job = NativeAttributeBackfill(candidate_id=cid, task_id=uuid4().hex, state='queued',
                                      created_at=1, updated_at=1)
        session.add(job)
        attributes(session, session.get(Candidate, cid), job, start=True)
        session.rollback()
    assert not rows(client, admin)
    assert not any(d.get('task_id')==job.task_id for _, _, d in app.state.log_agent.rows)


def test_legacy_empty_attrs_are_not_filled_and_batch_does_not_finish(setup):
    client, admin, cid, _, _ = setup
    worker = issue(client, admin, '采集', ['collection.worker'])
    parent = client.post(BATCHES, headers=admin, json=make_batch(SOURCE_GROUP_ID, kind='attributes')).json()['taskId']
    browser = worker_payload()
    job = supplement(client, admin, cid)
    assert sync(client, worker, browser)['task']['taskId'] == job
    sync(client, worker, browser, dict(taskId=job, status='saved', capture={**capture(), 'attributes':[]}))
    item, = rows(client, admin)
    assert item['state']=='review' and item['reason']=='missing_data' and item['closedAt'] is None
    assert client.get(BATCHES+'/'+parent, headers=admin).json()['finished']==0


def test_legacy_rule_cannot_start_or_close_work_by_moving_in_category_mode(setup):
    from app.task_ledger import Task
    from app.sourcing.ledger import reconcile
    from app.ledger_rules import bindings
    client, admin, cid, *_ = setup
    sessions = client.app.state.database.sessions
    entry = group(client, admin, '厨房', 'sourcing')
    terminal = group(client, admin, '收纳', 'sourcing.reject')
    menu = client.get('/api/v1/groups', headers=admin).json()
    assert not menu.get('ledgerRules') and all('ledgerRule' not in row for row in menu['groups'])
    for gid in (entry,terminal,entry):
        move(client, admin, cid, gid)
        with sessions.begin() as db:
            assert db.get(Group, entry).ledger_rule == 'sourcing'
            reconcile(db, bindings(db), int(time.time()), False)
            assert not db.scalar(select(Task.id).where(Task.object_id==cid))
