"""Live group choices, scoped self-reporting and one sourcing round across both writers."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import secrets
from threading import Barrier
import time
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select, text

from app.config import Settings
from app.main import create_app
from app.selection.models import Candidate, SOURCE_GROUP_ID
from app.sourcing.ledger import observe, tick
from app.task_ledger import Task
from test_shared_ledger import URL, configure, registration
from test_sourcing import setup_app, candidate
from test_sourcing_postgres import sourcing_database_url

GROUPS = '/api/v1/groups'
AI = ['group.read', 'candidate.read', 'ledger.read', 'ledger.report', 'ledger.candidate']


def access(client, admin, groups=None, permissions=AI):
    reply = client.post('/api/v1/tokens', headers=admin, json={
        'name': uuid4().hex, 'permissions': permissions, 'groupIds': groups})
    assert reply.is_success
    return {'Authorization': 'Bearer ' + reply.json()['token']}


def group(client, admin, name, rule=None):
    res = client.post(GROUPS, headers=admin, json={'name': name, 'ledgerRule': rule})
    assert res.status_code == 201
    return res.json()['groupId']


def report(cid, gid=SOURCE_GROUP_ID, kind='sourcing', goal='approved'):
    return dict(eventId=uuid4().hex, attemptId=str(uuid4()), observedAt=int(time.time()),
                objectId=cid, groupId=gid, kind=kind, source='operations', goal=goal)


def test_permission_is_opt_in_and_revocation_takes_effect_without_a_server_file(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        issued = client.post('/api/v1/tokens', headers=admin, json={'name':'模拟岗位', 'permissions':AI}).json()
        bot = {'Authorization': 'Bearer ' + issued['token']}
        assert client.get(URL+'/options', headers=bot).status_code == 403
        app.state.settings = replace(app.state.settings, shared_ledger=True)
        app.state.database.sessions.configure(info={'shared_ledger':True})
        menu = client.get(URL+'/options', headers=bot)
        assert menu.is_success and menu.headers['cache-control'] == 'no-store'
        assert not any(item['source']=='pdc' for item in menu.json()['taskTypes'])
        cid, _ = candidate(client, admin, legacy=False)
        item = report(cid)
        ack = client.post(URL+'/register', headers=bot, json=item).json()
        assert ack['step'] == 'search' and not ack.get('automatic')
        assert client.patch('/api/v1/tokens/'+issued['record']['id'], headers=admin,
                            json={'permissions':AI[:-1]}).is_success
        assert not client.get(URL+'/options',headers=bot).json()['groups']
        assert not client.get(URL,headers=bot).json()['items']
        assert client.post(URL+'/register',headers=bot,json=item).status_code == 403
        assert client.get(URL,headers=admin).json()['items'][0]['taskId'] == ack['taskId']


def test_old_template_and_product_grants_remain_separate(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        configure(app, tmp_path)
        issued = client.post('/api/v1/tokens', headers=admin, json={'name':'旧授权', 'permissions':AI[:-1]}).json()
        bot = {'Authorization': 'Bearer ' + issued['token']}
        scope = dict(principal=issued['record']['id'], groups=[SOURCE_GROUP_ID])
        grants = [dict(scope,source='operations',kind='attributes'),dict(scope,source='pdc',kind='listing',shops=['121'])]
        app.state.settings.ledger_policy_file.write_text(json.dumps(dict(grants=grants)),encoding='utf8')
        cid, _ = candidate(client,admin,legacy=False)
        item = report(cid, kind='attributes', goal='verified')
        menu = client.get(URL+'/options',headers=bot).json()
        assert menu['groups'] == [] and menu['taskTypes'][0]['shopIds'] == ['121']
        assert client.post(URL+'/register',headers=bot,json=item).status_code==409
        assert client.put(GROUPS+'/'+SOURCE_GROUP_ID+'/ledger-rule',headers=admin,json={'ledgerRule':'attributes'}).is_success
        assert client.post(URL+'/register',headers=bot,json=item).is_success
        assert client.post(URL+'/register',headers=bot,json=registration()).is_success
        assert client.post(URL+'/register',headers=bot,json=dict(registration(),shopId='122')).status_code==403
        rows = client.get(URL,headers=bot).json()['items']
        assert {r['source']:r['groupName'] for r in rows} == {'operations':'找货源','pdc':None}


def test_existing_ai_sees_new_and_renamed_groups_without_binding_or_backfill(tmp_path):
    app, admin, calls = setup_app(tmp_path)
    with TestClient(app) as client:
        configure(app, tmp_path)
        bot = access(client, admin)
        restricted = access(client, admin, [SOURCE_GROUP_ID])
        old = access(client, admin, permissions=AI[:-1])

        def options(headers):
            return client.get(URL+'/options', headers=headers).json()

        before = options(bot)
        gid = group(client, admin, '普通组')
        after = options(bot)
        assert len(after['groups']) == len(before['groups'])+1
        assert {t['kind'] for t in after['taskTypes']} == {'collection','pricing','sourcing','attributes','transfer'}
        assert all(gid in t['groupIds'] for t in after['taskTypes'])
        assert options(restricted)['groups'] == [g for g in before['groups'] if g['groupId']==SOURCE_GROUP_ID]
        assert options(old) == {'groups': [], 'taskTypes': []}
        assert not client.get(URL, headers=bot).json()['items']
        cid = client.post('/api/v1/candidates', headers=admin, json={'productId': '123456789', 'groupId':gid}).json()['candidateId']
        assert not client.get(URL, headers=bot).json()['items']
        item = report(cid, gid, 'pricing', 'verified')
        for headers in (restricted, old):
            assert client.post(URL+'/register', headers=headers, json=item).status_code == 403
        assert client.post(URL+'/register', headers=bot, json=registration()).status_code == 403
        assert client.post(URL+'/register', headers=bot, json=dict(item,groupId=SOURCE_GROUP_ID)).status_code == 409
        reply = client.post(URL+'/register', headers=bot, json=item).json()
        assert client.post(URL+'/register', headers=bot, json=item).json() == reply
        assert client.post(URL+'/register', headers=bot, json=dict(item,goal='other')).status_code == 409
        assert client.post(URL+'/register', headers=bot, json=report(cid,gid,'pricing','verified')).status_code == 409
        assert client.patch(GROUPS+'/'+gid, headers=admin, json={'name': '新组名'}).is_success
        assert next(g for g in options(bot)['groups'] if g['groupId']==gid)['name'] == '新组名'
        row, = client.get(URL, headers=bot).json()['items']
        assert (row['groupId'],row['groupName'],row['taskId']) == (gid, '新组名', reply['taskId'])
        assert not client.get(URL+'/summary', headers=restricted).json()['items']
        running = dict(taskId=reply['taskId'], attemptId=item['attemptId'], sequence=2, eventId=uuid4().hex,
                       step='calculate', state='running', observedAt=int(time.time()))
        assert client.post(URL+'/events', headers=restricted, json=running).status_code == 403
        assert client.post(URL+'/events', headers=bot, json=running).is_success
        done = dict(running, sequence=3, eventId=uuid4().hex, state='completed', step='verify', verified=True,
                    resultType='executed', evidenceSha256='a'*64, outcome='verified')
        receipt = client.post(URL+'/events', headers=bot, json=done)
        assert receipt.is_success and receipt.json()['state']=='completed'
        assert client.post(URL+'/events', headers=bot, json=done).json() == receipt.json()
        assert client.post(URL+'/register', headers=bot, json=report(cid,gid,'collection','saved')).is_success
        assert len(client.get(URL, headers=bot).json()['items']) == 2
        assert client.patch('/api/v1/candidates/'+cid+'/group', headers=admin, json={'groupId':SOURCE_GROUP_ID}).is_success
        assert client.delete(GROUPS+'/'+gid, headers=admin).is_success
        assert all(g['groupId'] != gid for g in options(bot)['groups'])
        assert all(gid not in t['groupIds'] for t in options(bot)['taskTypes'])
        assert len(client.get(URL, headers=bot).json()['items']) == 2
        assert not calls


@pytest.mark.parametrize('first', ['observer', 'register', 'before_move', 'missed_move'])
def test_sourcing_one_id_and_only_the_observer_decides_an_automatic_result(tmp_path, first):
    app, admin, calls = setup_app(tmp_path)
    with TestClient(app) as client:
        configure(app, tmp_path)
        bot = access(client, admin)
        target = group(client, admin, '自动找货源', 'sourcing')
        end = group(client, admin, '自定义终局', 'sourcing.reject')
        db = app.state.database
        cid, _ = candidate(client, admin, legacy=False)
        path = '/api/v1/candidates/'+cid+'/group'
        now = int(time.time())
        if first == 'register':
            target = SOURCE_GROUP_ID
            assert client.put(GROUPS+'/'+target+'/ledger-rule', headers=admin, json={'ledgerRule':'sourcing'}).is_success
        if first in ('before_move', 'missed_move'):
            manual = report(cid)
            original = client.post(URL+'/register', headers=bot, json=manual).json()
            progress = dict(eventId='first', sequence=2, state='running', step='search', observedAt=int(time.time()),
                            attemptId=manual['attemptId'], taskId=original['taskId'])
            assert client.post(URL+'/events', headers=bot, json=progress).is_success
            if first=='missed_move':
                with db.sessions.begin() as session:
                    session.execute(text("""CREATE TRIGGER ledger_unavailable BEFORE UPDATE ON ops_task_ledger
                        BEGIN SELECT RAISE(ABORT, 'ledger unavailable'); END"""))
        if first != 'register':
            assert client.patch(path, headers=admin, json={'groupId':target}).is_success
        if first == 'missed_move':
            with db.sessions.begin() as session:
                assert session.get(Candidate, cid).group_id == target
                assert session.get(Task, original['taskId']).origin == 'external'
                session.execute(text('DROP TRIGGER ledger_unavailable'))
            assert client.post(URL+'/events', headers=bot, json=dict(progress,eventId='late',sequence=3)).status_code == 409
            assert tick(db, app.state.settings, now+2, 0, True)
        item = report(cid, target)
        ack = client.post(URL+'/register', headers=bot, json=item).json()
        assert ack['automatic']
        if first in ('before_move', 'missed_move'):
            assert ack['taskId'] == original['taskId']
            assert client.post(URL+'/events', headers=bot, json=progress).json()['sequence'] == 2
        assert client.post(URL+'/register', headers=bot, json=report(cid,target)).json() == ack
        assert client.post(URL+'/register', headers=bot, json=dict(item,goal='ready')).status_code == 409
        event = dict(taskId=ack['taskId'], attemptId=item['attemptId'], eventId='manual', observedAt=int(time.time()),
                     step='judgment', state='completed', outcome='approved', verified=True, sequence=ack['sequence']+1,
                     resultType='business', evidenceSha256='a'*64)
        assert client.post(URL+'/events', headers=bot, json=event).status_code == 409
        assert client.patch(path, headers=admin, json={'groupId':end}).is_success
        assert tick(db, app.state.settings, now+10, 0, True)
        assert client.post(URL+'/register', headers=bot, json=item).json() == ack
        assert client.post(URL+'/register', headers=bot, json=report(cid,end)).status_code == 409
        row, = client.get(URL, headers=bot).json()['items']
        assert (row['taskId'],row['groupId'],row['state'],row['step']) == (ack['taskId'],target,'completed','rejected')
        assert not calls


def test_postgres_parallel_ai_registration_and_auto_observation(tmp_path, sourcing_database_url):
    key = secrets.token_urlsafe(40)
    app = create_app(Settings(database_url=sourcing_database_url, state_dir=tmp_path,
                              admin_token=key, recovery_key=None))
    admin = {'Authorization': 'Bearer ' + key}
    with TestClient(app) as client:
        configure(app,tmp_path)
        gid = group(client,admin,'并发')
        cid = client.post('/api/v1/candidates', headers=admin, json={'productId':'123456789','groupId':gid}).json()['candidateId']
        assert client.put(GROUPS+'/'+gid+'/ledger-rule', headers=admin, json={'ledgerRule':'sourcing'}).is_success
        db = app.state.database
        barrier = Barrier(4)
        body = report(cid,gid)

        def register(index):
            barrier.wait(timeout=10)
            if index % 2:
                with db.sessions.begin() as session:
                    return observe(session, session.get(Candidate,cid,with_for_update=True))
            return client.post(URL+'/register', headers=admin, json=body).json()['taskId']

        with ThreadPoolExecutor(4) as pool:
            ids = list(pool.map(register,range(4)))
        with db.sessions() as session:
            assert set(ids) == {session.scalars(select(Task)).one().id}
