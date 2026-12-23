"""Two operators, one product, independent shops. All shops and devices are fixtures."""
from dataclasses import replace
import json
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.ledger_rules import PROMOTION_SOURCE
from app.marketing.models import MarketingRun
from app.rpa_queue.models import RpaTask
from app.selection.center_client import CenterClient, MappedShop
from app.selection.models import SOURCE_GROUP_ID
from app.task_ledger import Task
from test_foundation import context
from test_ledger_batches import BATCHES, done, enable, make_batch, ok
from test_ledger_options import AI, URL
from test_marketing_api import prepared
from test_shared_ledger import configure, registration
from test_sourcing import setup_app, candidate

RUNS = '/api/v1/marketing/runs'
SHOPS = '/api/v1/marketing/shops'
REGISTER = URL + '/register'
EVENTS = URL + '/events'
MARKETING = ['marketing.read', 'marketing.write', 'marketing.reconcile', 'ledger.report', 'ledger.read', 'group.read']


def issue(client, admin, perms=AI, groups=None):
    response = client.post('/api/v1/tokens', headers=admin, json=dict(
        name=uuid4().hex, permissions=perms, groupIds=groups))
    assert response.status_code == 201
    return response.json()['record']['id'], {'Authorization': 'Bearer ' + response.json()['token']}


def grant(actor, shop, **extra):
    return dict(principal=actor, source='pdc', kind='listing', groups=[SOURCE_GROUP_ID], shops=[shop]) | extra


def apply(app, grants):
    app.state.settings.ledger_policy_file.write_text(json.dumps({'grants': grants}), encoding='utf8')


def test_same_product_different_stores_shared_window_and_revocation(tmp_path):
    app, admin, calls = setup_app(tmp_path)
    with TestClient(app) as client:
        configure(app, tmp_path)
        sessions = enable(app)
        _, gid = candidate(client, admin, False)
        a, first = issue(client, admin, groups=[gid])
        b, second = issue(client, admin, groups=[gid])
        shared, other = uuid4().hex, uuid4().hex
        partner = str(uuid4())
        ga = grant(a, '121', windowId=shared, partnerId=partner)
        gb = grant(b, '122', windowId=shared)
        apply(app, [ga, gb])

        def create(headers, shop):
            body = dict(registration(), windowId=shared, shopId=shop)
            ack = ok(client.post(REGISTER, headers=headers, json=body))
            return body, done(dict(ack, attemptId=body['attemptId']), 'warehouse_saved',
                              step='verify', windowId=shared, shopId=shop)

        left, left_done = create(first, '121')
        right, right_done = create(second, '122')
        assert left['objectId'] == right['objectId'] and left_done['taskId'] != right_done['taskId']
        assert ok(client.post(EVENTS, headers=first, json=left_done))['state'] == 'completed'
        for actor, allowed, blocked, foreign in [(first,'121',right,right_done),(second,'122',left,left_done)]:
            items = ok(client.get(URL, headers=actor))['items']
            assert [r['shopId'] for r in items] == [allowed]
            assert items[0]['windowId'] == shared
            assert items[0].get('partnerId') == (partner if allowed == '121' else None)
            assert not ok(client.get(URL, headers=actor, params={'taskId':foreign['taskId']}))['items']
            assert not ok(client.get(URL+'/summary', headers=actor, params={'shopId':blocked['shopId']}))['items']
            assert client.post(REGISTER, headers=actor, json=blocked).status_code == 403
            assert client.post(EVENTS, headers=actor, json=foreign).status_code == 403
            assert client.post(EVENTS, headers=actor, json=dict(foreign, shopId=allowed)).status_code == 403
        for window in [other, None]:
            assert client.post(REGISTER, headers=second, json=dict(right, windowId=window)).status_code == 403
            assert client.post(EVENTS, headers=second, json=dict(right_done, windowId=window)).status_code == 403
        assert client.post(REGISTER, headers=second,
                           json=dict(right, groupId=str(uuid4()))).status_code == 403
        apply(app, [ga, dict(gb, windowId=other)])
        assert not ok(client.get(URL, headers=second))['items']
        assert client.post(EVENTS, headers=second, json=dict(right_done, windowId=other)).status_code == 403
        assert client.post(EVENTS, headers=second, json=right_done).status_code == 403
        apply(app, [gb])
        assert client.post(EVENTS, headers=first, json=left_done).status_code == 403
        assert ok(client.post(EVENTS, headers=second, json=right_done))['state'] == 'completed'
        assert ok(client.post(EVENTS, headers=second, json=right_done))['state'] == 'completed'
        with sessions() as db:
            assert db.scalar(select(func.count()).select_from(Task)) == 2
        assert not calls


def test_revoke_before_claim_and_before_replaying_claim(tmp_path):
    app, admin, calls = setup_app(tmp_path)
    with TestClient(app) as client:
        enable(app)
        cid, gid = candidate(client, admin, False)
        a, first = issue(client, admin, groups=[gid])
        b, second = issue(client, admin, groups=[gid])
        parent = ok(client.post(BATCHES, headers=first, json=make_batch(gid)))['taskId']
        path = BATCHES+'/'+parent+'/claim'
        for actor, headers in [(a,first), (b,second)]:
            if actor == b:
                assert ok(client.post(path, headers=headers, json={'eventId':'same'}))['objectId'] == cid
            assert client.delete('/api/v1/tokens/'+actor, headers=admin).status_code == 204
            assert client.post(path, headers=headers, json={'eventId':'same'}).status_code == 401
        assert not calls


def test_promotion_list_dispatch_receipt_review_revoke_and_old_switch(context, monkeypatch, tmp_path):
    client, app, admin, device, body = prepared(context, monkeypatch)
    configure(app, tmp_path)
    async def mapped(_self, **kwargs):
        return [MappedShop(device, local, shop, '模拟', True, None, device_name='模拟设备',
                           skill_version='1.0.0', executor_kind='workstation')
                for local, shop in [('local-a', '123'), ('local-b','234')]]
    monkeypatch.setattr(CenterClient, 'mapped_shops', mapped)
    a, first = issue(client, admin, MARKETING)
    b, second = issue(client, admin, MARKETING)
    assert len(ok(client.get(SHOPS, headers=first))['shops']) == 2
    app.state.settings = replace(app.state.settings, marketing_shop_scope=True)
    assert client.get(SHOPS, headers=first).status_code == 403
    ga = grant(a, '123', kind='promotion', source=PROMOTION_SOURCE)
    gb = grant(b, '234', kind='promotion', source=PROMOTION_SOURCE)
    apply(app, [ga, gb])
    for actor, shop in [(first,'123'), (second,'234')]:
        assert [s['platformShopId'] for s in ok(client.get(SHOPS, headers=actor))['shops']] == [shop]
    assert client.post(RUNS, headers=second, json=body).status_code == 403
    assert client.post(RUNS, headers=second, json=dict(body, platformShopId='234')).status_code == 409
    created = client.post(RUNS, headers=first, json=body)
    assert created.status_code == 202
    run_id = created.json()['runId']
    path = RUNS+'/'+run_id
    assert client.post(RUNS, headers=first, json=body).json() == created.json()
    assert client.post(RUNS, headers=second, json=body).status_code == 403
    assert client.get(path, headers=second).status_code == 403
    assert ok(client.get(path, headers=first))['platformShopId'] == '123'
    with app.state.database.sessions.begin() as db:
        assert db.scalar(select(func.count()).select_from(RpaTask)) == 1
        db.get(MarketingRun, run_id).state = 'unknown'
    review = dict(observedState='not_applied', executionStopped=True)
    assert client.post(path+'/acknowledge', headers=second, json=review).status_code == 403
    assert ok(client.get(path, headers=first))['state'] == 'unknown'
    assert ok(client.post(path+'/acknowledge', headers=first, json=review))['state'] == 'resolved'
    apply(app, [gb])
    assert client.get(path, headers=first).status_code == 403
    assert client.post(RUNS, headers=first, json=body).status_code == 403
    app.state.settings.ledger_policy_file.write_text('not valid', encoding='utf8')
    assert client.post(RUNS, headers=first, json=body).status_code == 503
    assert client.get(SHOPS, headers=second).status_code == 503
    assert client.get(SHOPS, headers=admin).is_success
    with app.state.database.sessions() as db:
        assert db.scalar(select(func.count()).select_from(RpaTask)) == 1


def test_child_cannot_expand_promotion_scope(context, monkeypatch, tmp_path):
    client, app, admin, device, body = prepared(context, monkeypatch)
    configure(app, tmp_path)
    parent, origin = issue(client, admin, [*MARKETING, 'token.create', 'token.reveal'])
    child, reporter = issue(client, origin, MARKETING)
    app.state.settings = replace(app.state.settings, marketing_shop_scope=True)
    ga = grant(parent, '123', kind='promotion', source=PROMOTION_SOURCE)
    gb = grant(child, '234', kind='promotion', source=PROMOTION_SOURCE)
    apply(app, [ga, gb])
    assert client.get(SHOPS, headers=reporter).status_code == 403
    assert not ok(client.get(URL+'/options', headers=reporter))['taskTypes']
    apply(app, [ga, dict(gb, shops=['123','234'])])
    assert ok(client.get(SHOPS, headers=reporter))['shops'][0]['platformShopId'] == '123'
    assert ok(client.get(URL+'/options', headers=reporter))['taskTypes'][0]['shopIds'] == ['123']
    apply(app, [gb])
    assert client.post(RUNS, headers=reporter, json=body).status_code == 403


def test_revoked_while_loading_shop_mapping_never_enqueues(context, monkeypatch, tmp_path):
    client, app, admin, device, body = prepared(context, monkeypatch)
    configure(app, tmp_path)
    actor, headers = issue(client, admin, MARKETING)
    app.state.settings = replace(app.state.settings, marketing_shop_scope=True)
    apply(app, [grant(actor, '123', kind='promotion', source=PROMOTION_SOURCE)])
    original = CenterClient.mapped_shops

    async def revoke(client, **kwargs):
        apply(app, [])
        return await original(client, **kwargs)

    monkeypatch.setattr(CenterClient, 'mapped_shops', revoke)
    assert client.post(RUNS, headers=headers, json=body).status_code == 403
    with app.state.database.sessions() as db:
        assert db.scalar(select(MarketingRun.id)) is None
        assert db.scalar(select(RpaTask.id)) is None
