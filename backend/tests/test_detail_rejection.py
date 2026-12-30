"""Real worker receipt and ledger, no browser, account or platform requests."""
from concurrent.futures import ThreadPoolExecutor
import secrets
from threading import Barrier
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.config import Settings
from app.main import create_app
from app.selection.models import CapturedProduct
from app.sourcing.ledger import tick
from app.sourcing.ledger_view import attach_summary
from app.sourcing.models import SourcingJob
from app.sourcing.replay_rejection import replay
from app.task_ledger import Task
from test_automatic_candidate_ledger import PRODUCT, flow, group, issue, start, sync, tasks
from test_sourcing_postgres import sourcing_database_url

WORKER = '/api/v1/sourcing/worker'
REJECT = 'DETAIL_PLATFORM_REJECTED'


@pytest.fixture
def price(flow):
    client, admin, worker, cid, _ = flow
    browser, saved = start(client, admin, worker, cid)
    sync(client, worker, browser, saved)
    agent = issue(client, admin, '补价', ['sourcing.worker'])
    path = f'/api/v1/candidates/{cid}'

    def claim(offer='123456789'):
        slot = str(uuid4())
        job = client.post(path+'/sourcing/jobs', headers=admin, json=dict(operation='detail', offerId=offer)).json()['jobId']
        leased = client.post(WORKER+'/claim', headers=agent, json=dict(slotId=slot)).json()['job']
        assert leased['jobId'] == job

        def send(code=REJECT, **changes):
            payload = dict(status='failed', errorCode=code) if code else dict(status='success', result={
                'offerId':offer, 'priceSource':'dropship_selector', 'skus':[dict(skuId='a', spec='蓝', unitPrice='2.50')]})
            payload.update(slotId=slot, leaseId=leased['leaseId'])
            return client.post(f'{WORKER}/jobs/{job}/result', headers=agent, json={**payload, **changes})
        return job, send

    return client, admin, path, claim, lambda: tasks(client, admin, 'sourcing')


@pytest.mark.parametrize('code,status,reason', [
    (REJECT,'failed','platform_rejected'), ('PLATFORM_REQUEST_TIMEOUT','failed','network'),
    ('DETAIL_OFFER_UNAVAILABLE','failed','offer_unavailable'), ('VERIFICATION_REQUIRED','retry','verify'),
    ('DETAIL_RATE_LIMITED','retry','rate_limited'), ('DETAIL_RETRY_UNAVAILABLE','review','account'),
    ('ACCOUNT_IDENTITY_MISMATCH','review','conflict'), ('DETAIL_RESPONSE_INVALID','review','conflict'),
])
def test_result_immediately_visible_and_idempotent(price, code, status, reason):
    client, admin, path, claim, read = price
    gid = group(client, admin, '补价入口', 'sourcing')
    assert client.patch(path+'/group', headers=admin, json=dict(groupId=gid)).is_success
    job, send = claim()
    first, = read()
    assert send(code, leaseId=str(uuid4())).status_code == 404
    assert read() == [first]
    assert send(code).is_success
    result, = read()
    assert result['taskId'] == first['taskId'] and result['sourceJobIds'] == [job]
    assert (result['state'], result['step'], result['reason']) == (status, 'price', reason)
    assert bool(result['closedAt']) == (status == 'failed')
    if status != 'retry':
        assert result['errorCode'] == code
    assert send(code).is_success
    assert send('OTHER').status_code == 409
    now = int(time.time())
    db = client.app.state.database
    for i in range(2):
        assert tick(db, client.app.state.settings, now+i, now-3, True)
    assert read() == [result]
    with db.sessions() as session:
        p = {'groups':{}}
        attach_summary(session, p, now, now)
        assert p['groups'][gid]['ledger'][status] == 1
    if status == 'failed':
        second, _ = claim()
        assert len(read()) == 2 and second != job
        assert send(code).is_success and result in read()


@pytest.mark.parametrize('conflict', [None, 'peer', 'capture', 'new-round', 'other-link'])
def test_old_moved_baseline_requires_a_unique_provable_round(price, conflict):
    client, admin, path, claim, read = price
    job, send = claim()
    db = client.app.state.database
    if conflict == 'peer':
        claim('123456780')
    # Reproduce a committed receipt from the old service, then replay the exact ACK.
    db.sessions.configure(info={'shared_ledger':False})
    assert send().is_success
    db.sessions.configure(info={'shared_ledger':True, 'log_ledger':True})
    with db.sessions.begin() as s:
        row = s.get(SourcingJob, job)
        task = s.scalar(select(Task).where(Task.kind == 'sourcing'))
        task.origin, task.state, task.step, task.reason = 'baseline', 'review', 'moved', 'no_decision'
        task.detail = {'sourceJobs':{str(uuid4()):'detail'}} if conflict == 'other-link' else {}
        task.left_at = task.progress_at = row.created_at - 49
        task.created_at = row.created_at - 500
        if conflict == 'capture':
            s.get(CapturedProduct, row.candidate_id).payload_sha256 = 'a'*64
        if conflict == 'new-round':
            task.created_at = task.left_at = row.created_at + 1
    before, = read()
    assert send('OTHER').status_code == 409 and read() == [before]
    assert send().is_success
    after, = read()
    if conflict:
        assert after == before
    else:
        assert after['taskId'] == before['taskId'] and after['sourceJobIds'] == [job]
        assert after['reason'] == 'platform_rejected' and after['state'] == 'failed'
    assert send().is_success and read() == [after]


@pytest.mark.parametrize('linked', [True, False])
def test_targeted_repair_checks_digest_is_read_only_by_default_and_safe_to_repeat(price, linked):
    client, _, _, claim, read = price
    job, send = claim()
    db = client.app.state.database
    db.sessions.configure(info={'shared_ledger':False})
    assert send().is_success
    db.sessions.configure(info={'shared_ledger':True})
    with db.sessions.begin() as s:
        source = s.get(SourcingJob, job)
        task = s.scalar(select(Task).where(Task.kind=='sourcing'))
        ledger, original_digest = task.id, source.result_sha256
        task.created_at, task.left_at = source.created_at-500, source.created_at-49
        task.origin, task.state = 'baseline', 'review'
        task.step, task.reason = ('price','collection_failed') if linked else ('moved','no_decision')
        if not linked:
            task.detail = {}
    before, = read()
    with db.sessions.begin() as s:
        assert replay(s, job, ledger) == 'eligible'
        assert replay(s, job, str(uuid4()), apply=True) == 'different_task'
        assert not s.dirty
    assert [before] == read()
    with db.sessions() as s:
        s.get(SourcingJob, job).result_sha256 = 'b'*64
        s.flush()
        assert replay(s, job, ledger, apply=True) == 'unverified_receipt'
    with db.sessions.begin() as s:
        assert replay(s, job, ledger, apply=True) == 'recorded'
    with db.sessions.begin() as s:
        assert replay(s, job, ledger, apply=True) == 'already_recorded'
        assert s.get(SourcingJob, job).result_sha256 == original_digest
    repaired, = read()
    assert repaired['taskId'] == ledger and repaired['reason'] == 'platform_rejected'
    assert repaired['errorCode'] == REJECT and repaired['sourceJobIds'] == [job]


def test_one_offer_does_not_override_other_live_or_successful_work(price):
    _, _, _, claim, read = price
    _, one = claim()
    _, two = claim('123456780')
    assert one().is_success
    row, = read()
    assert row['state'] == 'running' and not row['closedAt']
    assert two(None).is_success
    row, = read()
    assert row['step'] == 'judgment' and not row['closedAt']
    _, three = claim('123456781')
    assert three().is_success
    row, = read()
    assert row['state'] == 'review' and row['reason'] == 'partial' and not row['closedAt']


def test_failed_projection_is_retried_from_durable_receipt(price):
    client, _, _, claim, read = price
    job, send = claim()
    db = client.app.state.database
    with db.sessions.begin() as session:
        session.execute(text("""CREATE TRIGGER offline BEFORE UPDATE ON ops_task_ledger
                             BEGIN SELECT RAISE(ABORT,'unavailable'); END"""))
    assert send().is_success
    assert read()[0]['state'] != 'failed'
    with db.sessions.begin() as session:
        assert session.get(SourcingJob, job).state == 'failed'
        session.execute(text('DROP TRIGGER offline'))
    db.engine.dispose()
    now = int(time.time()) + 30
    assert tick(db, client.app.state.settings, now, now, False)
    row, = read()
    assert row['reason'] == 'platform_rejected' and row['sourceJobIds'] == [job]
    assert send().is_success and read() == [row]


def test_postgres_concurrent_rejections_close_once_and_keep_the_same_id(tmp_path, sourcing_database_url):
    settings = Settings(database_url=sourcing_database_url, state_dir=tmp_path, admin_token=secrets.token_urlsafe(32),
                        recovery_key=secrets.token_urlsafe(40), collector_enabled=True,
                        native_collector_enabled=True, shared_ledger=True)
    app = create_app(settings)
    admin = {'Authorization':'Bearer '+settings.admin_token}
    with TestClient(app) as client:
        gid = group(client, admin, '并发补价')
        cid = client.post('/api/v1/candidates', headers=admin,
                          json=dict(productId=PRODUCT, groupId=gid)).json()['candidateId']
        worker = issue(client, admin, '采集', ['collection.worker'])
        browser, saved = start(client, admin, worker, cid)
        sync(client, worker, browser, saved)
        agent = issue(client, admin, '补价', ['sourcing.worker'])
        slot = str(uuid4())
        job = client.post(f'/api/v1/candidates/{cid}/sourcing/jobs', headers=admin,
                          json=dict(operation='detail', offerId='123456789')).json()['jobId']
        leased = client.post(WORKER+'/claim', headers=agent, json=dict(slotId=slot)).json()['job']
        before, = tasks(client, admin, 'sourcing')
        payload = dict(slotId=slot, leaseId=leased['leaseId'], status='failed', errorCode=REJECT)
        barrier = Barrier(3)

        def send(_):
            barrier.wait(timeout=15)
            return client.post(f'{WORKER}/jobs/{job}/result', headers=agent, json=payload).status_code

        with ThreadPoolExecutor(3) as pool:
            assert list(pool.map(send, range(3))) == [200]*3
        after, = tasks(client, admin, 'sourcing')
        assert after['taskId'] == before['taskId'] and after['reason'] == 'platform_rejected'
        assert after['sequence'] == before['sequence']+1 and after['closedAt'] and after['errorCode'] == REJECT
        with app.state.database.sessions.begin() as session:
            session.execute(text('SET TRANSACTION READ ONLY'))
            assert replay(session, job, after['taskId']) == 'already_recorded'
