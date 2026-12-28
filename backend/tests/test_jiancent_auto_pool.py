"""Synthetic device inventory only. No platform or real store connections."""
import importlib
import json
import secrets
import time
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect

from app.rpa_queue.models import JiancentPoolSnapshot, RpaTask
from app.task_ledger import Task
from test_jiancent import DIRECT, OFFER, QUOTE, SHOP, SKU, send, site
from test_jiancent_pilot import EMPTY, FOUND, POOL, claim, configure, more_captures, use_authorized
from test_sourcing_postgres import sourcing_database_url


REPORT = DIRECT + '/jiancent/pool'
SHOPS = [dict(local='local', platform=SHOP)] + [dict(local=f'shop-{i}', platform=f'{i}00000') for i in range(2, 6)]


def setup(site):
    c, url, admin, w, body, sessions = configure(site)
    use_authorized(c)
    c.app.state.settings = replace(c.app.state.settings, center_token=secrets.token_urlsafe(40))
    device = w['X-Device-ID']

    def center(r):
        if r.url.path == '/api/v1/workstations/identity':
            return httpx.Response(200, headers={'cache-control': 'no-store'},
                json={'device_id': device, 'device_enabled': True})
        assert r.url.path == f'/api/v1/devices/{device}/local-shops'
        assert r.url.params['executor_kind'] == 'workstation'
        return httpx.Response(200, json=dict(available=True, shops=[dict(platform='douyin',
            local_shop_id=s['local'], platform_shop_id=s['platform']) for s in SHOPS]))

    c.app.state.center_transport = httpx.MockTransport(center)
    return c, url, admin, {**w, 'X-Jiancent-Mode': 'direct-v1'}, body, sessions


def report(c, w, sequence, shops):
    return c.post(REPORT, headers=w, json=dict(sequence=sequence, shops=shops))


def live(w, seq):
    return {**w, 'X-Jiancent-Shadow-Shop':'pool-v2', 'X-Jiancent-Pool-Sequence':str(seq)}


def test_verified_only_empty_expired_restart_and_wrong_device(site):
    c, url, a, w, body, sessions = setup(site)
    assert c.get(POOL, headers=a).json()['shopCount'] == 1  # original client
    assert report(c, {}, 1, []).status_code == 401
    assert report(c, {**w, 'X-Device-ID':str(uuid4())}, 1, []).status_code == 403
    assert report(c, w, 1, [SHOPS[0]]*2).status_code == 422
    assert report(c, w, 1, [dict(SHOPS[0], extra='no')]).status_code == 422
    data = report(c, w, 1, SHOPS + [dict(local='unbound',platform='555555')]).json()
    assert data == dict(sequence=1,shopCount=5)
    assert c.get(POOL, headers=a).json()['readyCount'] == 5
    assert report(c, w, 2, []).json()['shopCount'] == 0
    assert report(c, w, 1, SHOPS).status_code == 409
    assert report(c, {**w, 'X-Workstation-Instance':str(uuid4())}, 3, SHOPS).status_code == 409
    assert c.get(POOL, headers=a).json()['readyCount'] == 0
    assert c.post(url, headers=a, json=body).status_code == 503
    with sessions.begin() as s:
        assert s.query(RpaTask).count() == s.query(Task).count() == 0
    new = {**w, 'X-Workstation-Instance':str(uuid4()), 'X-Workstation-Generation':'2'}
    assert report(c, new, 1, SHOPS[1:]).json()['shopCount'] == 4
    assert report(c, w, 3, SHOPS).status_code == 409
    assert c.post(url,headers=a,json=body).status_code == 202
    assert c.post(DIRECT+'/claim',headers=w).status_code == 204
    assert c.post(DIRECT+'/claim',headers=live(w,1)).status_code == 204
    with sessions.begin() as s:
        s.get(JiancentPoolSnapshot,w['X-Device-ID']).updated_at = int(time.time()) - 91
    assert c.get(POOL,headers=a).json()['shopCount'] == 0
    assert c.post(DIRECT+'/claim',headers=live(new,1)).status_code == 204
    assert report(c, new, 2, [SHOPS[4]]).json()['shopCount'] == 1
    assert c.post(DIRECT+'/claim',headers=live(new,1)).status_code == 204
    assert claim(c,live(new,2))['local_shops'][0]['platform_shop_id'] == SHOPS[4]['platform']


def test_handoff_keeps_read_history_and_quotes_with_original_platform_shop(site):
    c, url, admin, win, body, sessions = setup(site)
    assert report(c, win, 1, SHOPS[:1]).json()['shopCount'] == 1
    first = c.post(url, headers=admin, json=body).json()
    job = claim(c, live(win, 1))
    assert send(c, win, job, dict(status='success', result=FOUND)).status_code == 200
    read_url = url + '/' + job['task_id']
    quote = dict(operation='preview', requestId=str(uuid4()), searchId=job['task_id'],
                 offerId=OFFER, skuId=SKU, ledgerTaskId=first['ledgerTaskId'])
    cfg = c.app.state.settings
    orig = json.loads(cfg.jiancent_pilot)
    mac = {**win, 'X-Device-ID':str(uuid4()), 'X-Workstation-Instance':str(uuid4())}
    new = dict(local='mac-other-window', platform=SHOPS[0]['platform'])

    def center(r):
        if r.url.path == '/api/v1/workstations/identity':
            return httpx.Response(200, headers={'cache-control':'no-store'},
                                  json={'device_id':mac['X-Device-ID'], 'device_enabled':True})
        assert r.url.path == f"/api/v1/devices/{mac['X-Device-ID']}/local-shops"
        return httpx.Response(200, json=dict(available=True, shops=[dict(platform='douyin',
            local_shop_id=new['local'], platform_shop_id=new['platform'])]))

    def route(primary, peer, **changes):
        c.app.state.settings = replace(cfg, jiancent_pilot=json.dumps(
            dict(orig, device=primary['X-Device-ID'], peerDevice=peer['X-Device-ID'], **changes)))

    c.app.state.center_transport = httpx.MockTransport(center)
    assert report(c, mac, 1, [new]).status_code == 403
    route(win, mac)
    assert report(c, mac, 1, [new, SHOPS[1]]).json()['shopCount'] == 1
    with sessions.begin() as session:
        assert session.get(JiancentPoolSnapshot, win['X-Device-ID']).shops == [['local', SHOP]]
        assert session.get(JiancentPoolSnapshot, mac['X-Device-ID']).shops == [[new['local'], SHOP]]
    route(mac, {'X-Device-ID':str(uuid4())})
    assert c.get(read_url, headers=admin).status_code == 404
    route(mac, win, batch=str(uuid4()))
    assert c.get(read_url, headers=admin).status_code == 404
    route(mac, win)
    assert c.get(read_url, headers=admin).json()['receipt'] == FOUND
    assert c.post(url, headers=admin, json=body).json()['taskId'] == job['task_id']
    assert report(c, mac, 2, []).status_code == 200
    assert c.post(url, headers=admin, json=quote).status_code == 503
    new['platform'] = SHOPS[1]['platform']
    assert report(c, mac, 3, [new]).status_code == 200
    assert c.post(url, headers=admin, json=quote).status_code == 409
    new['platform'] = SHOP
    assert report(c, mac, 4, [new]).status_code == 200
    assert c.post(url, headers=admin, json=quote).status_code == 202
    route(win, mac)
    assert c.post(DIRECT+'/claim', headers=live(mac, 4)).status_code == 204
    route(mac, win)
    child = claim(c, live(mac, 4))
    assert child['local_shops'][0]['local_shop_id'] == new['local']
    assert child['local_shops'][0]['platform_shop_id'] == SHOP
    for _ in range(2):
        assert send(c, mac, child, dict(status='success', result=QUOTE)).status_code == 200
    assert c.post(url, headers=admin, json=quote).json()['taskId'] == child['task_id']
    route(win, mac)
    viewed = c.get(url+'/'+child['task_id'], headers=admin).json()
    assert viewed['receipt'] == QUOTE and viewed['ledgerTaskId'] == first['ledgerTaskId']
    with sessions.begin() as session:
        assert session.query(RpaTask).filter_by(kind='jiancent').count() == 2
        assert session.query(Task).count() == 1


def test_new_shop_quote_and_logout_do_not_discard_or_duplicate_receipts(site):
    c, url, a, w, body, sessions = setup(site)
    cfg = c.app.state.settings
    pool = json.loads(cfg.jiancent_pilot)
    del pool['shops']
    c.app.state.settings = replace(cfg, jiancent_pilot=json.dumps(pool))
    assert report(c,w,1,[SHOPS[4]]).json()['shopCount'] == 1
    first = c.post(url,headers=a,json=body).json()
    job = claim(c,live(w,1))
    assert job['local_shops'][0]['platform_shop_id'] == SHOPS[4]['platform']
    assert report(c,w,2,[]).status_code == 200
    assert send(c,w,job,dict(status='success',result=FOUND)).status_code == 200
    assert c.post(url,headers=a,json=body).json()['taskId'] == job['task_id']
    preview = dict(operation='preview',requestId=str(uuid4()),searchId=job['task_id'],
                   offerId=OFFER,skuId=SKU,ledgerTaskId=first['ledgerTaskId'])
    assert report(c,w,3,SHOPS[:4]).status_code == 200
    assert c.post(url,headers=a,json=preview).status_code == 409
    assert report(c,w,4,SHOPS).status_code == 200
    assert c.post(url,headers=a,json=preview).status_code == 202
    quote = claim(c,live(w,4))
    assert job['local_shops'] == quote['local_shops']
    for _ in range(2):
        assert send(c,w,quote,dict(status='success',result=QUOTE)).status_code == 200
    view = c.get(url+'/'+quote['task_id'],headers=a).json()
    assert view['receipt'] == QUOTE and view['ledgerTaskId'] == first['ledgerTaskId']
    with sessions.begin() as s:
        assert s.query(Task).filter_by(kind='sourcing').count() == 1
        assert s.query(RpaTask).filter_by(kind='jiancent',state='done').count() == 2


def test_queued_quote_after_logout_never_switches_shops_and_is_retryable(site):
    c, url, a, w, body, sessions = setup(site)
    assert report(c,w,1,[SHOPS[4]]).status_code == 200
    first = c.post(url,headers=a,json=body).json()
    job = claim(c,live(w,1))
    assert send(c,w,job,dict(status='success',result=FOUND)).status_code == 200
    preview = dict(operation='preview',requestId=str(uuid4()),searchId=job['task_id'],
                   offerId=OFFER,skuId=SKU,ledgerTaskId=first['ledgerTaskId'])
    pending = c.post(url,headers=a,json=preview).json()
    assert report(c,w,2,SHOPS[:4]).status_code == 200
    assert c.post(DIRECT+'/claim',headers=live(w,2)).status_code == 204
    with sessions.begin() as s:
        old = s.get(RpaTask,pending['taskId'])
        assert old.state == 'done' and old.attempt == 0 and old.shadow_result['review'] == 'POOL_CHANGED'
    assert report(c,w,3,SHOPS).status_code == 200
    assert c.get(POOL,headers=a).json()['readyCount'] == len(SHOPS)
    again = c.post(url,headers=a,json=dict(preview,requestId=str(uuid4())))
    assert again.status_code == 202 and again.json()['ledgerTaskId'] == first['ledgerTaskId']
    assert claim(c,live(w,3))['local_shops'] == job['local_shops']


def test_four_dynamic_shops_and_fifth_without_operator_configuration(site):
    c, url, a, w, body, sessions = setup(site)
    assert report(c,w,1,SHOPS[:4]).json()['shopCount'] == 4
    ids = [site[5], *more_captures(c,a,sessions,site[5],site[6],4)]
    for cid in ids:
        assert c.post(url.replace(site[5],cid),headers=a,json=dict(body,requestId=str(uuid4()))).status_code == 202
    work = [claim(c,live(w,1)) for _ in range(4)]
    assert len({j['local_shops'][0]['platform_shop_id'] for j in work}) == 4
    assert report(c,w,2,SHOPS).json()['shopCount'] == 5
    work.append(claim(c,live(w,2)))
    assert work[-1]['local_shops'][0]['platform_shop_id'] == SHOPS[4]['platform']
    for job in work:
        assert send(c,w,job,dict(status='success',result=EMPTY)).status_code == 200
    with sessions.begin() as s:
        assert s.query(Task).filter_by(kind='sourcing').count() == 5
        assert s.query(RpaTask).filter_by(kind='jiancent',state='done',attempt=1).count() == 5


def test_postgres_pool_migration_with_empty_and_live_state(sourcing_database_url):
    engine = create_engine(sourcing_database_url)
    module = importlib.import_module('migrations.versions.0054_jiancent_pool')
    try:
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
            assert 'ops_jiancent_pool' not in inspect(conn).get_table_names()
            module.upgrade()
            assert inspect(conn).get_pk_constraint('ops_jiancent_pool')['constrained_columns'] == ['device_id']
            conn.execute(JiancentPoolSnapshot.__table__.insert().values(device_id=str(uuid4()), batch_id=str(uuid4()),
                instance_id=str(uuid4()), generation=1, sequence=1, shops=[], updated_at=1))
            with pytest.raises(RuntimeError, match='keep the live'):
                module.downgrade()
    finally:
        engine.dispose()


def test_catalog_empty_search_only_fresh_inventory_and_rollback(site):
    c, url, a, w, body, sessions = setup(site)
    empty = [dict(x, searchable=False) for x in SHOPS]
    assert report(c, w, 1, [dict(SHOPS[0], searchable='false')]).status_code == 422
    assert report(c, w, 1, [*empty[:4], SHOPS[4]]).json()['shopCount'] == 5
    pool = c.get(POOL, headers=a).json()
    assert (pool['shopCount'], pool['readyCount']) == (5, 1)
    assert [s['state'] for s in pool['shops']] == ['no_product'] * 4 + ['ready']
    original = c.post(url, headers=a, json=body).json()
    image = claim(c, live(w, 1))
    assert image['local_shops'][0]['platform_shop_id'] == SHOPS[4]['platform']
    assert report(c, w, 2, empty).status_code == 200
    assert report(c, w, 1, SHOPS).status_code == 409
    assert c.get(POOL, headers=a).json()['readyCount'] == 0
    for _ in range(2):
        assert send(c, w, image, dict(status='success', result=FOUND)).status_code == 200
    assert c.post(url, headers=a, json=body).json()['taskId'] == image['task_id']
    fresh = dict(body, requestId=str(uuid4()))
    stopped = c.post(url, headers=a, json=fresh)
    assert stopped.status_code == 409 and 'JC_PRODUCT' in stopped.text
    quote = dict(operation='preview', requestId=str(uuid4()), searchId=image['task_id'],
                 offerId=OFFER, skuId=SKU, ledgerTaskId=original['ledgerTaskId'])
    assert c.post(url, headers=a, json=quote).status_code == 202
    price = claim(c, live(w, 2))
    assert price['local_shops'] == image['local_shops']
    assert send(c, w, price, dict(status='success', result=QUOTE)).status_code == 200
    assert report(c, w, 3, [SHOPS[0], *empty[1:]]).status_code == 200
    assert c.post(url, headers=a, json=fresh).status_code == 202
    assert c.post(DIRECT + '/claim', headers=live(w, 2)).status_code == 204
    job = claim(c, live(w, 3))
    assert job['local_shops'][0]['platform_shop_id'] == SHOP
    assert send(c, w, job, dict(status='success', result=EMPTY)).status_code == 200
    assert report(c, w, 4, SHOPS).status_code == 200
    assert c.get(POOL, headers=a).json()['readyCount'] == 5
    with sessions.begin() as s:
        assert s.get(JiancentPoolSnapshot, w['X-Device-ID']).shops[0] == ['local', SHOP]
        assert s.query(Task).filter_by(kind='sourcing').count() == 1
        assert s.query(RpaTask).count() == 3


def test_catalog_empty_before_claim_and_first_sync(site):
    c, url, a, w, body, sessions = setup(site)
    report(c, w, 1, SHOPS[:1])
    first = c.post(url, headers=a, json=body).json()
    report(c, w, 2, [dict(SHOPS[0], searchable=False)])
    assert c.post(DIRECT + '/claim', headers=live(w, 2)).status_code == 204
    read = c.post(url, headers=a, json=body).json()
    assert read['taskId'] == first['taskId'] and read['receipt']['error'] == 'JC_PRODUCT'
    report(c, w, 3, [dict(SHOPS[0], searchable=True)])
    assert c.post(url, headers=a, json=dict(body, requestId=str(uuid4()))).status_code == 202
    assert claim(c, live(w, 3))['local_shops'][0]['platform_shop_id'] == SHOP


def test_catalog_becomes_empty_after_claim_single_handoff_and_same_ledger(site):
    c, url, a, w, body, sessions = setup(site)
    report(c, w, 1, [*SHOPS[:2], dict(SHOPS[2], searchable=False)])
    original = c.post(url, headers=a, json=body).json()
    image = claim(c, live(w, 1))
    assert image['local_shops'][0]['platform_shop_id'] == SHOP
    report(c, w, 2, [dict(SHOPS[0], searchable=False), SHOPS[1], dict(SHOPS[2], searchable=False)])
    reject = dict(status='failed', error_code='JC_PRODUCT', error_message='暂无可用商品')
    for _ in range(2):
        assert send(c, w, image, reject).status_code == 200
    nxt = c.post(url, headers=a, json=body).json()['receipt']['nextTaskId']
    moved = claim(c, live(w, 2))
    assert moved['task_id'] == nxt and moved['input']['img'] == image['input']['img']
    assert moved['local_shops'][0]['platform_shop_id'] == SHOPS[1]['platform']
    for _ in range(2):
        assert send(c, w, moved, reject).status_code == 200
    assert c.post(DIRECT + '/claim', headers=live(w, 2)).status_code == 204
    with sessions.begin() as s:
        assert s.query(Task).filter_by(kind='sourcing').count() == 1
        ledger = s.get(Task, original['ledgerTaskId'])
        assert not ledger.detail['openReads'] and ledger.state not in ('completed', 'failed')
        assert s.query(RpaTask).filter_by(kind='jiancent').count() == 2
