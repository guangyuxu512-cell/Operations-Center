"""Business identifiers, not group names, bind the two independent task types."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import secrets
from threading import Barrier
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.config import Settings
from app.main import create_app
from app.reporting.models import ReportingOutbox
from app.selection.models import NativeCollectionJob
from app.sourcing.ledger import tick
from app.task_ledger import Task
from test_ledger_options import access, group, report
from test_native_collector import issue, make_app, sample_capture, worker_payload
from test_shared_ledger import URL, configure
from test_sourcing_ledger_logs import Recorder
from test_sourcing_postgres import sourcing_database_url

SYNC = '/api/v1/collection/worker/sync'
PRODUCT = '3839700432112975915'


@pytest.fixture
def flow(tmp_path):
    app, admin = make_app(tmp_path)
    app.state.log_agent = Recorder()
    with TestClient(app) as client:
        configure(app, tmp_path)
        app.state.database.sessions.configure(info={'shared_ledger':True, 'log_ledger':True})
        gid = group(client, admin, '任意新组')
        cid = client.post('/api/v1/candidates', headers=admin,
                          json={'productId':PRODUCT, 'groupId':gid}).json()['candidateId']
        worker = issue(client, admin, '抖音', ['collection.worker'])
        yield client, admin, worker, cid, gid


def tasks(client, admin, kind):
    return client.get(URL, params={'kind':kind}, headers=admin).json()['items']


def sync(client, worker, browser, *reports):
    res = client.post(SYNC, headers=worker, json=dict(browser, reports=reports))
    assert res.is_success
    return res.json()


def start(client, admin, worker, cid):
    url = f'/api/v1/candidates/{cid}/collection'
    result = client.post(url, headers=admin)
    assert result.status_code == 202
    job = result.json()['taskId']
    assert client.post(url, headers=admin).json()['taskId'] == job
    browser = worker_payload()
    assert sync(client, worker, browser)['task']['taskId'] == job
    return browser, dict(status='saved', taskId=job, capture=sample_capture(PRODUCT))


@pytest.mark.parametrize('order', ['ai-first','service-first','late','no-ai'])
def test_native_capture_follows_job_once(flow, order):
    client, admin, worker, cid, gid = flow
    bot = access(client, admin)
    registration = report(cid, gid, 'collection', 'saved')
    def register():
        res = client.post(URL+'/register', headers=bot, json=registration)
        assert res.is_success
        return res.json()
    if order == 'ai-first':
        ack = register()
    browser, saved = start(client, admin, worker, cid)
    task, = tasks(client, admin, 'collection')
    assert task['state'] == 'running' and task['sourceJobIds'] == [saved['taskId']]
    if order == 'ai-first':
        assert ack['taskId'] == task['taskId']
    if order == 'service-first':
        ack = register()
        assert ack['automatic'] and ack['taskId'] == task['taskId']
    assert sync(client, worker, browser, saved)['acknowledged'] == [saved['taskId']]
    done, = tasks(client, admin, 'collection')
    assert (done['state'], done['step'], done['resultType'], done['outcome']) == ('completed','save','executed','saved')
    assert done['closedAt'] and done['taskId'] == task['taskId']
    if order == 'late':
        ack = register()
        assert ack['automatic'] and ack['taskId'] == task['taskId']
    if order != 'no-ai':
        assert register() == ack
    sync(client, worker, browser, saved)
    assert tasks(client, admin, 'collection') == [done]
    assert {r['ledger_task_id'] for _,_,r in client.app.state.log_agent.rows
            if r.get('task_id') == saved['taskId']} == {done['taskId']}


@pytest.mark.parametrize('auto_group', [True, False])
def test_price_job_in_ordinary_group_and_account_wait(flow, auto_group):
    client, admin, worker, cid, gid = flow
    browser, saved = start(client, admin, worker, cid)
    sync(client, worker, browser, saved)
    path = f'/api/v1/candidates/{cid}'
    if auto_group:
        gid = group(client, admin, '入口', 'sourcing')
        assert client.patch(path+'/group', headers=admin, json={'groupId':gid}).is_success
        original, = tasks(client, admin, 'sourcing')
        target = group(client, admin, '待补价【符合入库】')
        assert client.patch(path+'/group', headers=admin, json={'groupId':target}).is_success
    job = client.post(path+'/sourcing/jobs', headers=admin,
                      json={'operation':'detail', 'offerId':'123456789'}).json()['jobId']
    token = issue(client, admin, '实测补价', ['sourcing.worker'])
    slot = str(uuid4())
    claimed = client.post('/api/v1/sourcing/worker/claim', headers=token, json={'slotId':slot}).json()['job']
    assert claimed['jobId'] == job
    payload = dict(slotId=slot, leaseId=claimed['leaseId'], status='failed', errorCode='SESSION_EXPIRED')
    for _ in range(2):
        assert client.post('/api/v1/sourcing/worker/jobs/'+job+'/result',headers=token,json=payload).is_success
    now = int(time.time())
    for i in range(2):
        assert tick(client.app.state.database, client.app.state.settings, now+i, now, True)
    task, = tasks(client, admin, 'sourcing')
    assert (task['state'],task['step'],task['reason']) == ('retry','price','expired')
    assert task['sourceJobIds'] == [job] and task['groupId'] == gid
    if auto_group:
        assert task['taskId'] == original['taskId']
    assert {r['ledger_task_id'] for _,_,r in client.app.state.log_agent.rows
            if r.get('task_id')==job} == {task['taskId']}
    assert client.patch(path+'/source', headers=admin, json={'status':'approved','reference':'checked'}).is_success
    done, = tasks(client, admin, 'sourcing')
    assert done['state'] == 'completed' and done['taskId'] == task['taskId']


@pytest.mark.parametrize('first', ['incomplete', 'failed', 'skipped'])
def test_retry_in_new_group_and_late_receipt_never_duplicate(flow, first):
    client, admin, worker, cid, gid = flow
    browser, saved = start(client, admin, worker, cid)
    if first == 'incomplete':
        partial = dict(saved, capture=dict(saved['capture'], title=None))
    else:
        partial = dict(taskId=saved['taskId'], status=first)
    sync(client, worker, browser, partial)
    original, = tasks(client, admin, 'collection')
    assert original['state'] in ('retry', 'review') and not original['closedAt']
    if first == 'incomplete':
        assert original['reason'] == 'missing_data'
    new = group(client, admin, '补图或重新采集')
    path = f'/api/v1/candidates/{cid}'
    assert client.patch(path+'/group', headers=admin, json={'groupId':new}).is_success
    restricted = access(client, admin, [new])
    assert client.post(URL+'/register', headers=restricted,
                       json=report(cid, new, 'collection', 'saved')).status_code == 403
    job = client.post(path+'/collection', headers=admin, json={'retry':True}).json()['taskId']
    assert job != saved['taskId']
    assert sync(client,worker,browser,partial)['task']['taskId'] == job
    sync(client,worker,browser,dict(saved, taskId=job))
    sync(client,worker,browser,partial)
    done, = tasks(client,admin,'collection')
    assert done['taskId'] == original['taskId'] and done['state'] == 'completed'
    assert done['sourceJobIds'] == sorted([job,saved['taskId']]) and done['retries'] == 1


def test_receipt_with_pending_images_is_not_success(flow):
    from app.selection.capture_image_queue import process_capture_images
    from app.selection.capture_images import STORAGE_MARKER, CaptureImageStorage
    from test_capture_images import BASE, SOURCE, png, Image

    client, admin, worker, cid, _ = flow
    settings = client.app.state.settings
    store = settings.state_dir / 'test-media'
    store.mkdir()
    (store / STORAGE_MARKER).write_bytes(b'operations-capture-images-v1\n')
    client.app.state.settings = replace(settings, capture_image_processing_enabled=True,
        capture_image_dir=store, capture_image_base=BASE)
    browser, saved = start(client, admin, worker, cid)
    saved['capture'].update(mainImages=[SOURCE+'a.jpg'], detailImages=[])
    sync(client, worker, browser, saved)
    pending, = tasks(client, admin, 'collection')
    assert pending['state']=='running' and pending['step']=='validate' and not pending['closedAt']
    assert process_capture_images(client.app.state.database, CaptureImageStorage(store,BASE,local_schema=True),
        fetch=lambda *_: png(Image.new('RGB',(700,700))))
    done, = tasks(client, admin, 'collection')
    assert done['state']=='completed' and done['taskId']==pending['taskId']


def test_disabled_ledger_does_not_backfill_earlier_submissions(flow):
    client,admin,worker,cid,_ = flow
    sessions = client.app.state.database.sessions
    sessions.configure(info={'shared_ledger':False})
    browser,saved = start(client, admin, worker, cid)
    assert not tasks(client,admin,'collection')
    sessions.configure(info={'shared_ledger':True})
    sync(client, worker, browser, saved)
    sync(client, worker, browser, saved)
    assert not tasks(client,admin,'collection')


def test_sourcing_ai_first_in_arbitrary_group(flow):
    client,admin,worker,cid,gid = flow
    browser,saved = start(client, admin, worker, cid)
    sync(client, worker, browser, saved)
    bot = access(client,admin)
    reg = report(cid,gid)
    first = client.post(URL+'/register',headers=bot,json=reg).json()
    assert not first.get('automatic')
    path=f'/api/v1/candidates/{cid}'
    job = client.post(path+'/sourcing/jobs',headers=admin,json={'operation':'search'}).json()['jobId']
    new = group(client,admin,'后续操作')
    assert client.patch(path+'/group',headers=admin,json={'groupId':new}).is_success
    reply = client.post(URL+'/register',headers=bot,json=report(cid,new)).json()
    assert reply['automatic'] and reply['taskId']==first['taskId']
    assert client.post(URL+'/register',headers=bot,json=reg).json()==first
    t, = tasks(client,admin,'sourcing')
    assert t['sourceJobIds'] == [job]
    token = issue(client,admin,'窗口',['sourcing.worker'])
    slot = str(uuid4())
    job_data = client.post('/api/v1/sourcing/worker/claim',headers=token,json={'slotId':slot}).json()['job']
    assert job_data['jobId']==job
    body = dict(status='failed', errorCode='NETWORK_ERROR', slotId=slot, leaseId=job_data['leaseId'])
    assert client.post('/api/v1/sourcing/worker/jobs/'+job+'/result',headers=token,json=body).is_success
    assert tick(client.app.state.database,client.app.state.settings,int(time.time()),0,True)
    t, = tasks(client,admin,'sourcing')
    assert t['state']=='review' and t['step']=='search' and t['reason']=='collection_failed'


def test_parallel_repeated_submission_and_ai_share_one_task(tmp_path,sourcing_database_url):
    key=secrets.token_urlsafe(36)
    app=create_app(Settings(database_url=sourcing_database_url, state_dir=tmp_path, admin_token=key,
                            recovery_key=None, collector_enabled=True,native_collector_enabled=True))
    admin={'Authorization':'Bearer '+key}
    with TestClient(app) as client:
        configure(app,tmp_path)
        gid=group(client,admin,'并发测试')
        cid=client.post('/api/v1/candidates',headers=admin,json={'productId':PRODUCT,'groupId':gid}).json()['candidateId']
        barrier=Barrier(4)
        reg=report(cid,gid,'collection','saved')
        def run(i):
            barrier.wait(timeout=15)
            if i%2:
                res=client.post(URL+'/register',headers=admin,json=reg)
            else:
                res=client.post(f'/api/v1/candidates/{cid}/collection',headers=admin)
            assert res.is_success
            return res.json()['taskId']
        with ThreadPoolExecutor(4) as pool:
            ids=list(pool.map(run,range(4)))
        with app.state.database.sessions() as db:
            task=db.scalars(select(Task)).one()
            job=db.scalars(select(NativeCollectionJob)).one()
            assert ids == [job.task_id,task.id]*2 and list(task.detail['sourceJobs']) == [job.task_id]


@pytest.mark.parametrize('when', ['submit','completion','sourcing','sourcing_move'])
def test_write_failure_and_restart_do_not_replay_business(flow,when):
    client,admin,worker,cid,gid=flow
    db=client.app.state.database
    def break_writes():
        with db.sessions.begin() as session:
            for op in ('INSERT','UPDATE'):
                session.execute(text(f"""CREATE TRIGGER fail_{op} BEFORE {op} ON ops_task_ledger
                    BEGIN SELECT RAISE(ABORT,'ledger unavailable'); END"""))
    if when=='submit':
        break_writes()
    browser,saved=start(client,admin,worker,cid)
    if when=='completion':
        break_writes()
    assert sync(client,worker,browser,saved)['acknowledged']==[saved['taskId']]
    path=f'/api/v1/candidates/{cid}'
    assert client.get(path+'/capture',headers=admin).json()['product']['productId']==PRODUCT
    if when.startswith('sourcing'):
        break_writes()
        source=client.post(path+'/sourcing/jobs',headers=admin,json={'operation':'detail','offerId':'111111111'})
        assert source.status_code==202
    if when in ('submit', 'sourcing'):
        late = report(cid, gid) if when == 'sourcing' else report(cid, gid, 'collection', 'saved')
        retry_registration = client.post(URL+'/register', headers=access(client, admin), json=late)
        assert retry_registration.status_code == 409 and '补记' in retry_registration.text
    if when == 'sourcing_move':
        moved = group(client, admin, '补账之前移走')
        assert client.patch(path+'/group', headers=admin, json={'groupId':moved}).is_success
    now=int(time.time())
    retry=select(ReportingOutbox).where(ReportingOutbox.state=='ledger_retry')
    for sec in [1,15]:
        assert tick(db,client.app.state.settings,now+sec,0,False)
        with db.sessions() as session:
            assert session.scalars(retry).one().attempts >= 1
    with db.sessions.begin() as session:
        for op in ('INSERT','UPDATE'):
            session.execute(text(f'DROP TRIGGER fail_{op}'))
    db.engine.dispose()
    for sec in (40,60):
        assert tick(db,client.app.state.settings,now+sec,0,True,True)
    with db.sessions() as session:
        assert not session.scalar(retry)
        assert session.scalars(select(NativeCollectionJob)).one().task_id==saved['taskId']
    row,=tasks(client,admin,'collection')
    assert row['state']=='completed' and row['sourceJobIds']==[saved['taskId']]
    if when.startswith('sourcing'):
        row,=tasks(client,admin,'sourcing')
        assert row['sourceJobIds']==[source.json()['jobId']] and row['groupId']==gid
        if when == 'sourcing_move':
            assert row['leftAt']


@pytest.mark.parametrize('ai_first', [True, False])
def test_guest_first_round_no_group_rule_repeated_sample_and_decision(flow,ai_first):
    from app.sourcing.ledger import sample
    from app.sourcing.progress import GuestSnapshot

    client,admin,_,cid,gid=flow
    bot = access(client,admin)
    if ai_first:
        ack = client.post(URL+'/register', headers=bot, json=report(cid,gid)).json()
    now=int(time.time())
    snap=GuestSnapshot(version=1,observedAt=now,state='running',
                       rows=[dict(candidateId=cid,kind='search',total=2,done=1,failed=0)])
    def poll():
        with client.app.state.database.sessions.begin() as session:
            sample(session,[],snap,now,0)
    poll()
    first,=tasks(client,admin,'sourcing')
    if ai_first:
        assert ack['taskId']==first['taskId']
    assert first['state']=='running' and first['step']=='search'
    poll()
    assert tasks(client,admin,'sourcing')==[first]
    path=f'/api/v1/candidates/{cid}'
    other=group(client,admin,'随意新建')
    assert client.patch(path+'/group',headers=admin,json={'groupId':other}).is_success
    for _ in range(2):
        assert client.patch(path+'/source', headers=admin, json={'status':'rejected','note':'不符合'}).is_success
        poll()
    done,=tasks(client,admin,'sourcing')
    assert done['taskId']==first['taskId'] and done['closedAt'] and done['step']=='rejected'


def test_preexisting_receipt_not_rewritten_and_ai_cannot_claim_other_group(flow):
    client,admin,worker,cid,gid=flow
    bot=access(client,admin)
    req=report(cid,gid,'collection','saved')
    registered=client.post(URL+'/register',headers=bot,json=req).json()
    browser,saved=start(client,admin,worker,cid)
    late=dict(eventId=uuid4().hex,taskId=registered['taskId'],attemptId=req['attemptId'],
              sequence=2,state='running',step='capture',observedAt=int(time.time()))
    assert client.post(URL+'/events',headers=bot,json=late).status_code==409
    assert sync(client,worker,browser,saved)['acknowledged']==[saved['taskId']]
    bad=dict(saved,capture=dict(saved['capture'],title='伪造'))
    assert client.post(SYNC,headers=worker,json=dict(browser,reports=[bad])).status_code==409
    assert client.post(URL+'/register',headers=bot,json=dict(req,goal='different')).status_code==409
    one,=tasks(client,admin,'collection')
    assert one['taskId']==registered['taskId'] and one['state']=='completed'


def test_saved_without_title_and_images_completes_once_after_correction(flow):
    from test_capture_correction import correction, incomplete

    client, admin, worker, cid, gid = flow
    browser, saved = start(client, admin, worker, cid)
    sync(client, worker, browser, dict(saved, capture=incomplete(PRODUCT)))
    before, = tasks(client, admin, 'collection')
    assert before['reason'] == 'missing_data' and not before['closedAt']
    patch = correction(PRODUCT)
    for replayed in (False, True):
        result = client.post(f'/api/v1/candidates/{cid}/capture/correction', headers=admin, json=patch)
        assert result.is_success and result.json()['replayed'] is replayed
        after, = tasks(client, admin, 'collection')
        assert after['taskId'] == before['taskId'] and after['state'] == 'completed'
        assert after['sequence'] == before['sequence'] + 1
    assert client.post(URL+'/register', headers=access(client, admin),
                       json=report(cid, gid, 'collection', 'saved')).json()['taskId'] == before['taskId']


def test_sourcing_result_survives_write_failure_and_late_ai_registration(flow):
    client, admin, worker, cid, gid = flow
    browser, saved = start(client, admin, worker, cid)
    sync(client, worker, browser, saved)
    candidate = f'/api/v1/candidates/{cid}'
    job = client.post(candidate+'/sourcing/jobs', headers=admin, json={'operation':'search'}).json()['jobId']
    early = report(cid, gid)
    agent = issue(client, admin, '搜索执行', ['sourcing.worker'])
    slot = str(uuid4())
    root = '/api/v1/sourcing/worker'
    claim = client.post(root+'/claim', headers=agent, json={'slotId':slot}).json()['job']
    db = client.app.state.database
    with db.sessions.begin() as session:
        session.execute(text("""CREATE TRIGGER unavailable BEFORE UPDATE ON ops_task_ledger
                            BEGIN SELECT RAISE(ABORT,'ledger unavailable'); END"""))
    payload = dict(status='failed', errorCode='NETWORK_ERROR', slotId=slot, leaseId=claim['leaseId'])
    assert client.post(root+'/jobs/'+job+'/result', headers=agent, json=payload).is_success
    with db.sessions.begin() as session:
        session.execute(text('DROP TRIGGER unavailable'))
    db.engine.dispose()
    assert tick(db, client.app.state.settings, int(time.time())+5, 0, False)
    restored, = tasks(client, admin, 'sourcing')
    assert restored['step'] == 'search' and restored['reason'] == 'collection_failed'
    assert client.patch(candidate+'/source', headers=admin, json={'status':'rejected','note':'无匹配'}).is_success
    bot = access(client, admin)
    assert client.post(URL+'/register', headers=bot, json=early).status_code == 409
    done, = tasks(client, admin, 'sourcing')
    assert done['taskId'] == restored['taskId'] and done['state'] == 'completed'


def test_quick_search_does_not_hide_another_waiting_offer(flow):
    client, admin, worker, cid, gid = flow
    browser, saved = start(client, admin, worker, cid)
    sync(client, worker, browser, saved)
    agent = issue(client, admin, '图搜与详情', ['sourcing.worker'])
    path = f'/api/v1/candidates/{cid}/sourcing/jobs'
    root = '/api/v1/sourcing/worker'
    slot = str(uuid4())
    jobs = []
    for request, outcome in [
            (dict(operation='detail', offerId='123456789'), dict(status='failed', errorCode='SESSION_EXPIRED')),
            (dict(operation='search'), dict(status='success', result={'offers':[]}))]:
        job = client.post(path, headers=admin, json=request).json()['jobId']
        jobs.append(job)
        claim = client.post(root+'/claim', headers=agent, json={'slotId':slot}).json()['job']
        assert claim['jobId'] == job
        res = client.post(root+'/jobs/'+job+'/result', headers=agent,
                          json=dict(outcome, slotId=slot, leaseId=claim['leaseId']))
        assert res.is_success
        row, = tasks(client, admin, 'sourcing')
        assert row['sourceJobIds'] == sorted(jobs)
        assert (row['state'], row['step'], row['reason']) == ('retry', 'price', 'expired')


def test_another_group_template_never_changes_sourcing_identity(flow):
    client, admin, worker, cid, gid = flow
    path = f'/api/v1/candidates/{cid}'
    assert client.patch(path+'/group', headers=admin,
                        json={'groupId':group(client, admin, '采集组', 'collection')}).is_success
    browser, saved = start(client, admin, worker, cid)
    sync(client, worker, browser, saved)
    job = client.post(path+'/sourcing/jobs', headers=admin, json={'operation':'search'}).json()['jobId']
    before, = tasks(client, admin, 'sourcing')
    assert before['sourceJobIds'] == [job] and before['step'] == 'intake'
    assert client.patch(path+'/group', headers=admin,
                        json={'groupId':group(client, admin, '属性组', 'attributes')}).is_success
    after, = tasks(client, admin, 'sourcing')
    assert after['taskId'] == before['taskId'] and after['step'] == before['step']
    collected, = tasks(client, admin, 'collection')
    assert collected['taskId'] != before['taskId'] and collected['sourceJobIds'] == [saved['taskId']]


def test_batched_guest_snapshot_keeps_one_record_per_candidate(flow):
    from app.selection.models import Candidate
    from app.sourcing.ledger import sample
    from app.sourcing.progress import GuestSnapshot

    client, admin, worker, cid, gid = flow
    db = client.app.state.database
    now = int(time.time())
    ids = [str(uuid4()) for _ in range(500)]
    with db.sessions.begin() as session:
        session.add_all(Candidate(id=c, platform='douyin', product_id=str(1000000000+i), group_id=gid,
                        category_path=[], source_status='pending', selected_at=now, updated_at=now)
                        for i,c in enumerate(ids))
    snapshot = GuestSnapshot(version=1, observedAt=now, state='running',
        rows=[dict(candidateId=c,kind='search',total=3,done=1,failed=0) for c in [cid, *ids]])
    for more in (True, False, False):
        with db.sessions.begin() as session:
            assert sample(session, [], snapshot, now, 0) is more
    with db.sessions() as session:
        rows = session.scalars(select(Task.object_id).where(Task.state=='running')).all()
        assert len(rows) == 501 and set(rows) == {cid, *ids}
