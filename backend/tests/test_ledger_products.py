"""Product-library workflow observations share the ledger, never a candidate or shop grant."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import secrets
from threading import Barrier
import json
import time
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from test_ledger_options import URL, access
from test_sourcing import setup_app
from test_sourcing_postgres import sourcing_database_url
from test_sourcing_ledger_logs import Recorder
from app.task_ledger import Task

PRODUCTS = URL + '/products/pdc'
TYPES = PRODUCTS + '/types'
EVENTS = PRODUCTS + '/events'
PID = 'manual:120000123'
ACTOR = 'a' * 64


def spec(**change):
    return dict(dict(eventId=uuid4().hex, actorRef=ACTOR, label='改图', completion='新图保存并回读'), **change)


def event(kind, **change):
    return dict(dict(eventId=uuid4().hex, taskId=str(uuid4()), productId=PID, kind=kind, actorRef=ACTOR,
                     groupId=str(uuid4()), sequence=1, step='work', observedAt=int(time.time()),
                     leaseUntil=int(time.time())+1800, ruleVersion=1, attemptId=str(uuid4()), state='running'), **change)


@pytest.fixture
def scene(tmp_path):
    app, admin, calls = setup_app(tmp_path)
    app.state.log_agent = Recorder()
    with TestClient(app) as client:
        policy = tmp_path/'product.json'
        policy.write_text(json.dumps({'productReporters':{'pdc':'master'}}))
        app.state.settings = replace(app.state.settings, shared_ledger=True, ledger_custom_types=True,
                                     ledger_policy_file=policy)
        sessions = app.state.database.sessions
        sessions.configure(info={**sessions.kw['info'], 'shared_ledger': True})
        yield client, admin
        assert not calls


def test_types_and_scope(scene):
    c, admin = scene
    user = access(c, admin, permissions=['ledger.report','ledger.read','ledger.types'])
    for label in ('上架','优惠','新人礼金','转入商品库','ＰＲＯＭＯＴＩＯＮ','listing'):
        assert c.post(TYPES, headers=admin, json=spec(label=label)).status_code == 409
    for path, headers in [(TYPES,user),(TYPES.replace('pdc','another'),admin)]:
        assert c.get(path, headers=headers).status_code == 403
        assert c.post(path, headers=headers, json=spec()).status_code == 403
    body = spec(label='完善属性')
    created = c.post(TYPES, headers=admin, json=body).json()
    assert created['objectType']=='product' and created['source']=='pdc'
    assert c.post(TYPES,headers=admin,json=body).json()==created
    assert c.post(TYPES,headers=admin,json=dict(body, label='其他')).status_code==409
    assert c.post(TYPES,headers=admin,json=spec(label='完善属性')).json()==created
    kind=created['kind']
    assert c.get(TYPES,headers=admin).json()['items'][0]['kind']==kind
    assert c.get(TYPES,headers=admin,params={'kind':kind}).json()['items'][0]['kind']==kind
    assert c.get(TYPES,headers=admin,params={'kind':'pl_'+uuid4().hex}).json()['items']==[]
    assert all(t['kind']!=kind for t in c.get(URL+'/options',headers=admin).json()['taskTypes'])
    assert c.put(TYPES+'/'+kind,headers=admin,json=spec(actorRef='f'*64,expectedVersion=1)).status_code==403
    assert c.put(URL+'/types/'+kind,headers=admin,json={k:v for k,v in spec(expectedVersion=1).items()
                                                       if k!='actorRef'}).status_code==403
    assert c.post(EVENTS,headers=user,json=event(kind)).status_code==403
    assert c.post(EVENTS,headers=admin,json=event('listing')).status_code==422
    assert c.post(EVENTS,headers=admin,json=event('promotion')).status_code==422
    assert c.post(EVENTS,headers=admin,json=event(kind, shopId='121')).status_code==422


def test_delayed_first_claim_pin_retry_move_readback_and_conflicts(scene):
    c, admin = scene
    kind = c.post(TYPES,headers=admin,json=spec()).json()['kind']
    start = event(kind)
    v2 = c.put(TYPES+'/'+kind,headers=admin,json=spec(expectedVersion=1,steps=['other'])).json()
    assert v2['version']==2

    def send(data, code=200):
        r=c.post(EVENTS,headers=admin,json=data)
        assert r.status_code==code, r.text
        return r.json()

    moved=str(uuid4())
    pause=dict(start,sequence=2,eventId=uuid4().hex,groupId=moved,state='retry',
               reason='network',evidenceSha256='b'*64,leaseUntil=None)
    send(pause,409)
    assert send(start)==send(start)
    send(dict(start,step='verify'),409)
    send(event(kind),409)
    send(dict(pause,actorRef='c'*64),409)
    send(dict(pause,sequence=3),409)
    send(dict(pause,evidenceSha256=None),422)
    send(pause)
    again=dict(start,groupId=moved,eventId=uuid4().hex,sequence=3,attemptId=str(uuid4()),actorRef='d'*64)
    send(again)
    done=dict(again,eventId=uuid4().hex,sequence=4,state='completed',leaseUntil=None,step='verify',
              outcome='verified',evidenceSha256='e'*64)
    send(dict(done,outcome='incorrect'),422)
    send(dict(done,attemptId=start['attemptId']),409)
    assert send(done)==send(done)
    send(dict(done,eventId=uuid4().hex),409)
    send(start)
    row,=c.get(URL,headers=admin,params={'productLibraryId':PID}).json()['items']
    assert (row['state'],row['sequence'],row['groupId'],row['ruleVersion'],row['retries'])==('completed',4,moved,1,1)
    assert row['origin']=='product-ai' and row['taskId']==start['taskId']
    send(event(kind),409)
    send(event(kind,previousTaskId=str(uuid4())),409)
    assert c.get(URL+'/summary',headers=admin,params={'kind':kind}).json()['items'][0]['count']==1
    assert not c.get(URL,headers=admin,params={'productLibraryId':PID,'openOnly':True}).json()['items']
    with c.app.state.database.sessions() as session:
        assert session.query(Task).filter_by(kind=kind).count()==1
    observed=[data for _,action,data in c.app.state.log_agent.rows if action=='ledger.observe']
    assert len(observed)==4 and {e['ledger_task_id'] for e in observed}=={row['taskId']}
    assert all(e['object_id']==PID and e['shop_id'] is None for e in observed)
    next_round=event(kind,previousTaskId=start['taskId'],step='other',ruleVersion=2)
    send(next_round)
    send(dict(next_round,sequence=2,eventId=uuid4().hex,state='failed',leaseUntil=None,
              reason='network',evidenceSha256='c'*64))
    send(event(kind,previousTaskId=start['taskId']),409)


def test_shared_type_directory_and_review_are_independent_of_category(scene):
    c, admin = scene
    automatic = c.get(TYPES, headers=admin).json()['automatic']
    assert {(t['kind'], t['mode'], t['perShop']) for t in automatic} == {
        ('listing', 'automatic', True), ('promotion', 'automatic', True)}
    for label in ('商品上架', '自动上架', '商品优惠券', '单品折扣'):
        assert c.post(TYPES, headers=admin, json=spec(label=label)).status_code == 409
    first = c.post(TYPES, headers=admin, json=spec()).json()
    same = c.post(TYPES, headers=admin, json=spec(actorRef='b'*64)).json()
    assert same['kind'] == first['kind']
    other = c.post(TYPES, headers=admin, json=spec(label='核对规格', actorRef='b'*64)).json()
    start = event(first['kind'])
    parallel = event(other['kind'], actorRef='b'*64, groupId=start['groupId'])
    review = dict(start, eventId=uuid4().hex, sequence=2, state='review', leaseUntil=None,
                  reason='verify', evidenceSha256='c'*64)
    resumed = dict(start, eventId=uuid4().hex, sequence=3, actorRef='d'*64, groupId=str(uuid4()), attemptId=str(uuid4()))
    for item in (start, parallel, review, review, resumed):
        assert c.post(EVENTS, headers=admin, json=item).status_code == 200
    assert c.post(EVENTS, headers=admin, json=dict(review, eventId=uuid4().hex, sequence=4)).status_code == 409
    rows = c.get(URL, headers=admin, params={'productLibraryId': PID}).json()['items']
    assert {(t['kind'], t['sequence'], t['groupId']) for t in rows} == {
        (first['kind'], 3, resumed['groupId']), (other['kind'], 1, start['groupId'])}


def test_postgres_concurrent_definition_and_first_claim(tmp_path, sourcing_database_url):
    from app.config import Settings
    from app.main import create_app
    settings = Settings(database_url=sourcing_database_url, state_dir=tmp_path,
                        admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40))
    app = create_app(settings)
    admin = {'Authorization': 'Bearer ' + settings.admin_token}
    with TestClient(app) as client:
        policy = tmp_path / 'product.json'
        policy.write_text(json.dumps({'productReporters': {'pdc': 'master'}}))
        app.state.settings = replace(settings, shared_ledger=True, ledger_custom_types=True,
                                     ledger_policy_file=policy)
        sessions = app.state.database.sessions
        sessions.configure(info={**sessions.kw['info'], 'shared_ledger': True})

        gate = Barrier(8)
        def request(path, body):
            gate.wait(timeout=15)
            return client.post(path, json=body, headers=admin)

        with ThreadPoolExecutor(max_workers=8) as pool:
            actors = [f'{i:064x}' for i in range(8)]
            definitions = list(pool.map(lambda a: request(TYPES, spec(actorRef=a)), actors))
            assert all(r.status_code == 200 for r in definitions)
            kind, = {r.json()['kind'] for r in definitions}
            attempts = list(pool.map(lambda a: request(EVENTS, event(kind, actorRef=a)), actors))
        assert sorted(r.status_code for r in attempts) == [200] + [409]*7
        assert len(client.get(TYPES, headers=admin).json()['items']) == 1
        rows = client.get(URL, headers=admin, params={'productLibraryId': PID}).json()['items']
        assert len(rows) == 1 and rows[0]['kind'] == kind
