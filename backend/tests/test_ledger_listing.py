"""Stage 08: linked through the existing ledger, never a platform command."""
from concurrent.futures import ThreadPoolExecutor
import json
import secrets
from threading import Barrier
import time
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.config import Settings
from app.main import create_app
from app.reporting.events import digest
from app.selection.models import SOURCE_GROUP_ID
from app.store_products.models import StoreProduct
from test_ledger_actions import save_evidence, turn_on
from test_ledger_scopes import issue
from test_shared_ledger import configure, registration, URL
from test_sourcing import setup_app
from test_sourcing_ledger_logs import Recorder
from test_sourcing_postgres import sourcing_database_url

PATH = URL + '/listing-receipts'
WORKER = 'f'*32
SKU = dict(librarySkuId='sku-01', specIds=['spec-1'], platformSkuId='8417299999999999999')


def receipt(shop='121', **extra):
    now = int(time.time())
    body = dict(receiptId=digest(uuid4().hex), attemptId=str(uuid4()), workerId=WORKER, source='pdc',
        objectId='manual:987654321', groupId=SOURCE_GROUP_ID, shopId=shop, goal='warehouse_saved',
        status='vendor_success', startedAt=now-8, observedAt=now-6, versionMatched=True,
        evidenceSha256=digest(uuid4().hex), vendorProductId='8800000000000000'+shop,
        verifiedShopId='91'+shop, confirmedAt=now-3, skuCount=1, skuLinks=[SKU])
    return refresh(body, **extra)


def refresh(body, **extra):
    data = dict(body, **extra)
    return dict(data, eventId=digest(data))


def activate(app, tmp_path, *, reporter='master', **extra):
    configure(app, tmp_path)
    turn_on(app)
    grant = dict(principal=reporter, source='pdc', kind='listing',
                 groups=[], allGroups=True, shops=['121','122','123'])
    policy = dict(listingReporter=reporter, listingSince=int(time.time())-100, grants=[dict(grant, **extra)])
    app.state.settings.ledger_policy_file.write_text(json.dumps(policy), encoding='utf8')


def post(client, admin, row, code=200):
    reply = client.post(PATH, headers=admin, json=row)
    assert reply.status_code == code, reply.text
    return reply.json()


def read(client, auth, **filters):
    reply = client.get(URL, headers=auth, params=filters)
    assert reply.is_success
    return reply.json()['items']


def intent(row):
    return dict(registration(), objectId=row['objectId'], groupId=row['groupId'],
                shopId=row['shopId'], goal=row['goal'], observedAt=row['startedAt'])


def test_three_shops_ai_joins_late_outage_replay(tmp_path):
    app, admin, calls = setup_app(tmp_path)
    app.state.log_agent = Recorder()
    with TestClient(app) as c:
        activate(app, tmp_path)
        first = receipt()
        second = receipt('122', status='failed', vendorProductId=None, confirmedAt=None, skuLinks=[])
        pending = receipt('123', goal='published', confirmedAt=None, skuLinks=[], verifiedShopId=None)
        start = intent(first)
        before = c.post(URL+'/register', headers=admin, json=start).json()
        with app.state.database.sessions.begin() as db:
            db.execute(text("CREATE TRIGGER listing_failure BEFORE UPDATE ON ops_task_ledger "
                            "WHEN NEW.kind='listing' BEGIN SELECT RAISE(ABORT,'temporary'); END"))
        post(c,admin,first,409)
        assert read(c, admin)[0]['state']=='pending'
        with app.state.database.sessions.begin() as db:
            db.execute(text("DROP TRIGGER listing_failure"))
        one = post(c,admin,dict(first,groupId=str(uuid4())))
        assert one['taskId'] == before['taskId']
        assert read(c,admin,taskId=one['taskId'])[0]['groupId'] != start['groupId']
        assert post(c,admin,second)['state']=='failed'
        third = post(c,admin,pending)
        assert third['state']=='review'
        confirmed = refresh(pending, verifiedShopId='91123', confirmedAt=int(time.time()), skuLinks=[SKU])
        assert post(c,admin,confirmed)['taskId']==third['taskId']
        assert post(c,admin,pending)==third
        assert post(c,admin,confirmed)['state']=='completed'
        post(c,admin,dict(confirmed,shopId='121'),409)
        post(c,admin,refresh(confirmed, workerId='e'*32),409)
        again = c.post(URL+'/register', headers=admin, json=intent(confirmed))
        assert again.json()['taskId'] == third['taskId']
        current = read(c,admin,productLibraryId=first['objectId'])
        assert len(current)==3 and {i['shopId']:i['outcome'] for i in current} == {
            '121':'warehouse_saved', '122':None, '123':'published'}
        # Filter all three branches before paging, even when timestamps tie.
        paged = [read(c,admin,productLibraryId=first['objectId'],offset=i,limit=1)[0] for i in range(3)]
        assert paged == current == sorted(current,key=lambda x:(x['createdAt'],x['taskId']),reverse=True)
        assert read(c,admin,productLibraryId=first['objectId'],state='failed') == [
            item for item in current if item['shopId']=='122']
        assert not read(c,admin,productLibraryId='manual:101000000001',shopId='121')
        linked = {ctx['ledger_task_id'] for _,action,ctx in app.state.log_agent.rows if action=='ledger.observe'}
        assert linked == {item['taskId'] for item in current}
        by_platform = read(c,admin,platformProductId=confirmed['vendorProductId'], platformShopId='91123')
        assert [i['taskId'] for i in by_platform]==[third['taskId']] and by_platform[0]['skuLinks']==[SKU]
        assert not read(c,admin,platformProductId=confirmed['vendorProductId'],platformShopId='91121')
        save_evidence('listing-08',tasks=len(current), logs=len(linked), duplicates=0, recovered=1,
                      receipts=[i['taskId'] for i in current])
        assert not calls


def test_store_proof_partial_sku_and_new_account_cannot_replace_shop(tmp_path):
    app, admin, calls = setup_app(tmp_path)
    with TestClient(app) as client:
        activate(app,tmp_path)
        item = receipt(confirmedAt=None, verifiedShopId=None, skuLinks=[], goal='published')
        original = post(client,admin,item)
        with app.state.database.sessions.begin() as db:
            db.add(StoreProduct(platform_shop_id='91121',product_id=item['vendorProductId'],
                                state='on_sale', name='同名', visible=True, fetched_at=int(time.time())))
        assert post(client,admin,item)==original
        row, = read(client,admin)
        assert row['linkState']=='partial' and row['state']=='completed' and row['platformShopId']=='91121'
        enriched = refresh(item,confirmedAt=int(time.time()), verifiedShopId='91121',skuLinks=[SKU])
        assert post(client,admin,enriched)['linkState']=='verified'
        post(client, admin,refresh(enriched,skuLinks=[SKU,SKU],skuCount=2),422)
        other = receipt(objectId='manual:123456789', vendorProductId='7777777', workerId='e'*32,
                        verifiedShopId=None, confirmedAt=None, skuLinks=[], goal='published')
        account = post(client,admin,other)
        reused, = read(client,admin,taskId=account['taskId'])
        assert reused['platformShopId']=='91121' and reused['state']=='review'
        assert 'platformProductId' not in reused
        verified = refresh(other, verifiedShopId='91121', confirmedAt=int(time.time()), skuLinks=[SKU])
        assert post(client,admin,verified)['linkState']=='verified'
        mismatch = receipt(objectId='manual:222222222',vendorProductId='7777778',verifiedShopId='91555')
        assert post(client,admin,mismatch)['state']=='review'
        assert not read(client,admin,platformProductId='7777778',platformShopId='91555')
        assert not calls


def test_reporter_isolation_and_cutover(tmp_path):
    app,admin,_ = setup_app(tmp_path)
    with TestClient(app) as c:
        configure(app,tmp_path)
        row = receipt()
        post(c,admin,row,403)
        uid,bot = issue(c,admin,groups=[SOURCE_GROUP_ID])
        activate(app,tmp_path,reporter=uid,windowId=WORKER)
        post(c,admin,row,403)
        post(c,bot,refresh(row,startedAt=int(time.time())-200),409)
        post(c,bot,refresh(row,groupId=str(uuid4())),403)
        post(c,bot,refresh(row,workerId='b'*32),403)
        post(c,bot,receipt('129'),403)
        assert post(c,bot,row)['state']=='completed'
        assert len(read(c,bot))==1
        activate(app,tmp_path,reporter=uid,windowId='1'*32)
        assert not read(c,bot)
        post(c,bot,row,403)


def test_new_round_late_result_only_enriches_original(tmp_path):
    app,admin,_ = setup_app(tmp_path)
    with TestClient(app) as c:
        activate(app,tmp_path)
        row = receipt(skuLinks=[])
        first = post(c,admin,row)
        post(c,admin,receipt(startedAt=row['observedAt'],observedAt=row['observedAt']),409)
        new = receipt(startedAt=int(time.time())-3, observedAt=int(time.time())-2,
                      confirmedAt=int(time.time()),vendorProductId='89111111')
        second=post(c,admin,new)
        assert first['taskId']!=second['taskId']
        assert post(c,admin,refresh(row,skuLinks=[SKU]))['taskId']==first['taskId']
        assert len(read(c,admin))==2
        assert read(c,admin,taskId=second['taskId'])[0]['platformProductId']=='89111111'
        post(c,admin,receipt(startedAt=int(time.time())-15),409)
        assert len(read(c,admin))==2


def test_postgres_race_and_concurrent_shop_isolation(tmp_path, sourcing_database_url):
    settings = Settings(sourcing_database_url, tmp_path, secrets.token_urlsafe(40), secrets.token_urlsafe(40))
    app = create_app(settings)
    headers = {'Authorization':'Bearer '+settings.admin_token}
    with TestClient(app) as c:
        activate(app,tmp_path)
        barrier = Barrier(8)
        rows = [receipt(), receipt('122',goal='draft_saved')]
        def submit(i):
            body = rows[i%2]
            barrier.wait(timeout=30)
            if i<4:
                res = c.post(URL+'/register',headers=headers,json=intent(body))
                assert res.status_code == 200, res.text
                return res.json()['taskId']
            return post(c,headers,body)['taskId']
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(submit,range(8)))
        assert len(set(results)) == 2
        for i,body in enumerate(rows):
            assert len(set(results[i::2]))==1
            task, = read(c,headers,platformProductId=body['vendorProductId'], platformShopId=body['verifiedShopId'])
            assert task['taskId']==results[i] and task['outcome']==body['goal']
        assert len(read(c,headers,productLibraryId=rows[0]['objectId']))==2


def test_unconfirmed_then_success_never_downgrades_and_ambiguous_shop_isolated(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        activate(app,tmp_path)
        item = receipt()
        pending = refresh(item,status='unconfirmed',vendorProductId=None,confirmedAt=None,skuLinks=[])
        start = post(client,admin,pending)
        assert start['state']=='review'
        assert post(client,admin,item)['taskId']==start['taskId']
        assert post(client,admin,pending)==start
        assert read(client,admin)[0]['state']=='completed'
        other = receipt('122',confirmedAt=None,verifiedShopId=None,skuLinks=[],goal='published')
        with app.state.database.sessions.begin() as db:
            for owner in ('101','102'):
                db.add(StoreProduct(platform_shop_id=owner, product_id=other['vendorProductId'],
                                    state='on_sale',name='同一店名',fetched_at=int(time.time())))
        assert post(client,admin,other)['state']=='review'
        assert 'platformProductId' not in read(client,admin,shopId='122')[0]
        assert read(client,admin,shopId='121')[0]['state']=='completed'
