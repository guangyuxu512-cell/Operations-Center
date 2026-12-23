"""Isolated, authenticated AI reports. No platform clients or production data."""
from dataclasses import replace
import time
from uuid import uuid4

from alembic import command
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select, text

from app.task_ledger import Task, TaskType
from test_ledger_batches import BATCHES, claim, done, enable, make_batch, ok
from test_ledger_options import AI, URL, access, group, report
from test_poll_indexes import _config
from test_sourcing import candidate, setup_app

TYPES = URL + '/types'
REGISTER = URL + '/register'
EVENTS = URL + '/events'


def spec(**changes):
    return dict(dict(eventId=uuid4().hex, label='AI 改首图', completion='逐件回读首图与交付摘要一致'), **changes)


@pytest.fixture
def scene(tmp_path):
    app, admin, calls = setup_app(tmp_path)
    with TestClient(app) as client:
        sessions = enable(app)
        cid, gid = candidate(client, admin, False)
        creator = access(client, admin, [gid], [*AI, 'ledger.types'])
        bot = access(client, admin, [gid])
        app.state.settings = replace(app.state.settings, ledger_custom_types=True)
        yield client, admin, creator, bot, sessions, cid, gid
        assert not calls


def test_shared_definition_does_not_grant_work_or_control_other_types(scene):
    client, admin, creator, bot, sessions, cid, gid = scene
    other = access(client, admin, permissions=[*AI, 'ledger.types'])
    body = spec()
    assert client.post(TYPES, headers=bot, json=body).status_code == 403
    for change in [dict(objectType='product'), dict(steps=['work', 'work']),
                   dict(completion='  '), dict(outcomes=['valid', 'valid']), dict(version=42)]:
        assert client.post(TYPES, headers=creator, json=spec(**change)).status_code == 422
    for reserved in ('上架', '定价', 'listing', 'ＰＲＯＭＯＴＩＯＮ'):
        assert client.post(TYPES, headers=creator, json=spec(label=reserved)).status_code == 409
    created = ok(client.post(TYPES, headers=creator, json=body))
    kind = created['kind']
    assert ok(client.post(TYPES, headers=creator, json=body)) == created
    assert ok(client.post(TYPES, headers=other, json=spec(label='ＡＩ  改首图'))) == created
    assert client.post(TYPES, headers=creator, json=spec(completion='无需回读')).status_code == 409
    assert client.post(TYPES, headers=creator, json=dict(body, label='另一个')).status_code == 409
    assert client.put(TYPES+'/'+kind, headers=other, json=spec(expectedVersion=1)).status_code == 403
    choice, = [o for o in ok(client.get(URL+'/options', headers=bot))['taskTypes'] if o['kind'] == kind]
    assert choice['groupIds'] == [gid] and choice['completion'] == body['completion']
    assert choice['objectType'] == 'candidate' and not choice['shopIds']
    assert client.post(REGISTER, headers=bot, json=dict(registration_like(cid, gid, kind),
                                                       shopId='321')).status_code == 403
    with sessions() as db:
        assert len(db.scalars(select(TaskType)).all()) == 1
        assert db.scalar(select(Task.id)) is None


def registration_like(cid, gid, kind):
    return report(cid, gid, kind, 'verified')


def test_separate_work_really_can_overlap_on_the_same_product(scene):
    client, admin, creator, bot, sessions, cid, gid = scene
    kind = ok(client.post(TYPES, headers=creator, json=spec()))['kind']
    photo = ok(client.post(REGISTER, headers=bot, json=registration_like(cid, gid, kind)))
    price = ok(client.post(REGISTER, headers=bot, json=report(cid, gid, 'pricing', 'verified')))
    assert photo['taskId'] != price['taskId']
    assert ok(client.post(REGISTER, headers=creator, json=registration_like(cid, gid, kind))) == photo
    assert len(ok(client.get(URL, headers=bot, params=dict(objectId=cid)))['items']) == 2


def test_hand_off_rename_stale_report_and_deliberate_rework(scene):
    client, admin, creator, bot, sessions, cid, gid = scene
    first = spec()
    key = ok(client.post(TYPES, headers=creator, json=first))['kind']
    apply = registration_like(cid, gid, key)
    opened = ok(client.post(REGISTER, headers=creator, json=apply))
    assert opened['attemptId'] == apply['attemptId']
    revision = spec(label='主图调整', expectedVersion=1, completion='比对新的版本', steps=['design', 'check'])
    path = TYPES+'/'+key
    v2 = ok(client.put(path, headers=creator, json=revision))
    assert v2['kind'] == key and v2['version'] == 2
    assert ok(client.put(path, headers=creator, json=revision)) == v2
    assert client.put(path, headers=creator, json=spec(expectedVersion=1)).status_code == 409
    # Another authorized reporter finds the exact work, including the old attempt id.
    assert ok(client.post(REGISTER, headers=bot, json=registration_like(cid, gid, key))) == opened
    row, = ok(client.get(URL, headers=bot, params={'taskId':opened['taskId']}))['items']
    assert row['completion'] == first['completion'] and row['ruleVersion'] == 1
    assert row['typeName'] == first['label'] and row['steps'] == ['work', 'verify']
    final = done(opened, 'verified', step='verify')
    for change in [dict(step='check'), dict(verified=False), dict(attemptId=str(uuid4()))]:
        assert client.post(EVENTS, headers=bot, json={**final, **change}).status_code == 409
    response = ok(client.post(EVENTS, headers=bot, json=final))
    assert response['state'] == 'completed'
    assert ok(client.post(REGISTER, headers=creator, json=apply)) == opened
    again = registration_like(cid, gid, key)
    assert client.post(REGISTER, headers=creator, json=again).status_code == 409
    assert client.post(REGISTER, headers=bot, json=dict(again, previousTaskId=str(uuid4()))).status_code == 409
    again.update(previousTaskId=opened['taskId'], observedAt=int(time.time()))
    next_item = ok(client.post(REGISTER, headers=bot, json=again))
    assert next_item['taskId'] != opened['taskId'] and next_item['ruleVersion'] == 2
    assert ok(client.post(EVENTS, headers=bot, json=final)) == response
    assert client.post(EVENTS, headers=creator, json=dict(final, eventId=uuid4().hex)).status_code == 409
    second = done(next_item, 'verified', step='check')
    assert ok(client.post(EVENTS, headers=bot, json=second))['state'] == 'completed'
    assert client.post(REGISTER, headers=bot, json=dict(again, eventId=uuid4().hex,
                       attemptId=str(uuid4()))).status_code == 409
    with sessions() as db:
        rows = db.scalars(select(Task).order_by(Task.rule_version)).all()
        assert [r.rule_version for r in rows] == [1, 2]
        assert rows[1].detail['previousTaskId'] == rows[0].id


def test_move_out_and_revoke_prevent_access_even_via_replayed_ack(scene):
    client, admin, creator, bot, sessions, cid, gid = scene
    outside = group(client, admin, '另组')
    both = access(client, admin, [gid, outside])
    key = ok(client.post(TYPES, headers=creator, json=spec()))['kind']
    body = registration_like(cid, gid, key)
    task = ok(client.post(REGISTER, headers=bot, json=body))
    old = dict(eventId=uuid4().hex, taskId=task['taskId'], attemptId=body['attemptId'], sequence=2,
               step='work', state='running', observedAt=int(time.time()))
    ok(client.post(EVENTS, headers=bot, json=old))
    move = '/api/v1/candidates/'+cid+'/group'
    ok(client.patch(move, headers=admin, json={'groupId': outside}))
    assert not ok(client.get(URL, headers=bot))['items']
    assert not ok(client.get(URL+'/summary', headers=bot))['items']
    assert client.post(REGISTER, headers=bot, json=body).status_code == 404
    assert client.post(EVENTS, headers=bot, json=old).status_code == 404
    assert ok(client.post(REGISTER, headers=both, json=registration_like(cid, outside, key)))['taskId'] == task['taskId']
    ok(client.patch(move, headers=admin, json={'groupId': gid}))
    assert ok(client.post(REGISTER, headers=bot, json=registration_like(cid, gid, key)))['sequence'] == 2
    assert len(ok(client.get(URL, headers=bot))['items']) == 1


def test_switch_off_keeps_claimed_item_but_no_new_claims(scene):
    client, admin, creator, bot, sessions, cid, gid = scene
    key = ok(client.post(TYPES, headers=creator, json=spec()))['kind']
    batch = ok(client.post(BATCHES, headers=bot, json=make_batch(gid, kind=key)))['taskId']
    item = claim(client, bot, batch)
    client.app.state.settings = replace(client.app.state.settings, ledger_custom_types=False)
    assert not any(o['kind'] == key for o in ok(client.get(URL+'/options', headers=bot))['taskTypes'])
    assert client.post(TYPES, headers=creator, json=spec()).status_code == 403
    assert client.post(BATCHES, headers=bot, json=make_batch(gid, kind=key)).status_code == 403
    assert client.post(BATCHES+'/'+batch+'/claim', headers=bot, json={'eventId': uuid4().hex}).status_code == 403
    assert ok(client.post(EVENTS, headers=bot, json=done(item,'verified',step='verify')))['state'] == 'completed'
    assert client.post(REGISTER, headers=bot, json=registration_like(cid, gid, key)).status_code == 403
    assert ok(client.get(BATCHES+'/'+batch, headers=bot))['finished'] == 1


def test_preserve_catalog_on_downgrade(tmp_path, monkeypatch):
    url = f"sqlite+pysqlite:///{(tmp_path/'types.sqlite').as_posix()}"
    cfg = _config(url, tmp_path, monkeypatch)
    engine = create_engine(url)
    try:
        command.upgrade(cfg, 'head')
        with engine.begin() as db:
            db.execute(text("INSERT INTO ops_ledger_types VALUES ('a','design','owner','{}',1)"))
        with pytest.raises(RuntimeError, match='任务类型已在使用'):
            command.downgrade(cfg, '0045_ledger_batches')
        with engine.connect() as db:
            assert db.scalar(text('SELECT count(*) FROM ops_ledger_types')) == 1
    finally:
        engine.dispose()
