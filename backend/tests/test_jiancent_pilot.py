import json
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import select
from app.rpa_queue.models import RpaTask
from app.selection.models import CapturedProduct
from app.sourcing.models import SourcingJob
from app.task_ledger import Task
from test_jiancent import DIRECT, OFFER, QUOTE, SEARCH, SHOP, SKU, send, site

YES = dict(match=True, sameProduct=True, sameSpec=True, basis='image_and_spec', offerId=OFFER, skuId=SKU)
NO = dict(match=False, sameProduct=False, sameSpec=False, basis='appearance_differs')
FOUND = dict(SEARCH, productId='789456', poolSize=2)
EMPTY = dict(FOUND, offers=[], found=0)


def configure(site, *, both=False, skus=('white',)):
    client, prefix, admin, worker, body, cid, group = site
    scopes = [{'local':'local','platform':SHOP}]
    if both:
        scopes.append({'local':'second','platform':'200000'})
    scope = dict(device=worker['X-Device-ID'], shops=scopes, batch=str(uuid4()),
                 items={cid:dict(version='a'*64, skus=list(skus))})
    app = client.app
    app.state.settings = replace(app.state.settings, jiancent_shadow_target='', jiancent_pilot=json.dumps(scope))
    sessions = app.state.database.sessions
    sessions.configure(info={**sessions.kw.get('info',{}),'shared_ledger':True})
    return client, prefix+'/pilot', admin, {**worker, 'X-Jiancent-Shadow-Shop':'pool-v1'}, body, sessions


def claim(client, worker):
    r = client.post(DIRECT+'/claim', headers=worker)
    assert r.status_code == 200
    return r.json()


def elapsed(sessions):
    with sessions.begin() as s:
        for r in s.scalars(select(RpaTask).where(RpaTask.state=='done')):
            r.finished_at = 1


def test_no_bare_price_no_duplicate_round(site):
    c, url, admin, w, body, sessions = configure(site)
    def post(**kw):
        return c.post(url,headers=admin,json={**body,**kw})
    assert post(skuId='blue').status_code == 409
    r = post()
    assert r.status_code == 202
    assert post(requestId=str(uuid4())).json() == r.json()
    assert c.post(DIRECT+'/claim',headers=site[3]).status_code == 204
    task = claim(c,w)
    assert task['input']['rotation']==0
    assert send(c,w,task,dict(status='success',result=FOUND)).status_code==200
    d = url+'/'+task['task_id']+'/decision'
    yes = dict(YES,requestId=str(uuid4()))
    for invalid in [dict(yes,skuId='55555'),dict(yes,sameProduct=False),dict(yes,sameSpec=False),dict(yes,basis='insufficient')]:
        assert c.post(d,headers=admin,json=invalid).status_code in (409,422)
    out = c.post(d,headers=admin,json=yes)
    assert out.status_code == 202
    assert c.post(d,headers=admin,json=yes).json()==out.json()
    assert c.post(d,headers=admin,json=dict(NO,requestId=str(uuid4()))).status_code==409
    assert c.post(DIRECT+'/claim',headers=w).status_code==204
    elapsed(sessions)
    p = claim(c,w)
    assert p['task_id']==out.json()['receipt']['nextTaskId']
    assert p['input']['quotedBy']==SHOP
    for _ in range(2):
        assert send(c,w,p,dict(status='success',result=QUOTE)).status_code==200
    with sessions.begin() as s:
        t=s.scalars(select(Task).where(Task.kind=='sourcing')).one()
        assert t.state=='completed' and t.closed_at and t.detail['quotes']['white']['status']=='quoted'
        assert s.query(RpaTask).count()==2
    draft=url.split('/jiancent')[0]+'/ai-draft'
    choice=dict(offerUrl=f'https://detail.1688.com/offer/{OFFER}.html', supplierSkuId=SKU, supplierSpec='白色',
                unitPrice='2.22', shipping='2.50', selected=True, quoteId=p['task_id'])
    def save(**changes):
        return c.put(draft,headers=admin,json=dict(captureVersion='a'*64,skus=[
            dict(skuId='white',status='matched',candidates=[dict(choice,**changes)]),
            dict(skuId='blue',status='uncertain')]))
    for change in [dict(unitPrice='0.01'),dict(shipping='0'),dict(supplierSpec='红色'),dict(quantity=2),
                   dict(quoteId=task['task_id']),dict(supplierSkuId='111111')]:
        assert save(**change).status_code==409
    accepted=save()
    assert accepted.status_code==200,accepted.text
    assert 'jiancent_preview' in accepted.text and p['task_id'] in accepted.text


@pytest.mark.parametrize('code', ['JC_SHOP_LIMIT','JC_COOLDOWN','JC_TIMEOUT','JC_UNAVAILABLE','JC_IDENTITY','JC_AUTH'])
def test_per_shop_limit_vs_ambiguous(site,code):
    c,url,a,w,b,sessions=configure(site,both=True,skus=['white','blue'])
    assert c.post(url,headers=a,json=b).status_code==202
    t=claim(c,w)
    failure=dict(status='failed',error_code=code,error_message=json.dumps(
        dict(reason='secret-not-allowed',productId='993333')))
    for _ in range(2):
        assert send(c,w,t,failure).status_code==200
    out=c.get(url+'/'+t['task_id'],headers=a).json()['receipt']
    assert 'secret' not in str(out)
    assert out['diagnostic']['shop']==SHOP and out['diagnostic']['taskId']==t['task_id']
    if code in ('JC_SHOP_LIMIT','JC_AUTH'):
        second=claim(c,w)
        assert second['local_shops'][0]['platform_shop_id']=='200000'
        assert send(c,w,second,failure).status_code==200
    assert c.post(DIRECT+'/claim',headers=w).status_code==204
    with sessions.begin() as s:
        assert s.scalars(select(Task)).one().state=='review'
        assert s.query(RpaTask).count()==(2 if code in ('JC_SHOP_LIMIT','JC_AUTH') else 1)


def test_other_active_round_untouched(site):
    from app.task_ledger import registration
    c, url, a, _, b, sessions = configure(site)
    with sessions.begin() as s:
        s.add(registration(kind='sourcing', window=None, object_type='candidate', object_id=site[5],
            group=site[6], origin='execution', now=1, step='search', event=str(uuid4())))
    assert c.post(url, headers=a, json=b).status_code == 409
    with sessions.begin() as s:
        assert not s.scalar(select(RpaTask.id))
        assert s.scalars(select(Task)).one().detail == {}


@pytest.mark.parametrize('last_found', [False, True], ids=['empty', 'declined'])
def test_image_order_stops_without_1688(site, last_found):
    c,url,a,w,b,sessions=configure(site)
    imgs=['https://p3-item.ecombdimg.com/%d.jpg'%n for n in range(4)]
    with sessions.begin() as s:
        x=s.get(CapturedProduct,site[5])
        original=x.payload
        x.payload={**x.payload,'mainImages':imgs[1:3],'detailImages':imgs[3:],
                   'skus':[dict(skuId='white',image=imgs[0],specs=[dict(value='白色')])]}
    first = c.post(url,headers=a,json=b)
    assert first.status_code == 202
    for n in range(3):
        t=claim(c,w)
        assert t['input']['img']==imgs[n] and t['input']['rotation']==n
        found = n == 1 or (n == 2 and last_found)
        data=dict(status='success',result=FOUND if found else EMPTY)
        for _ in range(2):
            assert send(c,w,t,data).status_code==200
        if found:
            receipt = c.get(url+'/'+t['task_id'],headers=a).json()['receipt']
            assert receipt['offers'] == FOUND['offers']
            assert 'decision' not in receipt and 'nextTaskId' not in receipt
            answer=dict(NO,requestId=str(uuid4()))
            for _ in range(2):
                assert c.post(url+'/'+t['task_id']+'/decision',headers=a,json=answer).status_code==202
        elapsed(sessions)
    last=c.get(url+'/'+t['task_id'],headers=a).json()['receipt']
    assert last['imagesExhausted'] is True
    assert 'fallbackJobId' not in last and 'nextTaskId' not in last
    assert last['offers'] == data['result']['offers']
    if last_found:
        assert last['decision'] == dict(answer, offerId=None, skuId=None)
    assert c.post(url,headers=a,json=dict(b,requestId=str(uuid4()))).json()['taskId']==first.json()['taskId']
    assert c.post(DIRECT+'/claim',headers=w).status_code==204
    with sessions.begin() as s:
        assert s.query(SourcingJob).count() == 0
        assert s.query(RpaTask).count() == 3
        task = s.scalars(select(Task)).one()
        assert (task.state,task.step,task.reason) == ('review','judgment','no_decision')
        s.get(CapturedProduct,site[5]).payload=original


def test_old_fallback_reference_is_read_only(site):
    c,url,a,w,b,sessions=configure(site)
    c.post(url,headers=a,json=b)
    t=claim(c,w)
    data=dict(status='success',result=FOUND)
    assert send(c,w,t,data).status_code==200
    old_id = str(uuid4())
    with sessions.begin() as s:
        row=s.get(RpaTask,t['task_id'])
        row.shadow_result = {**row.shadow_result, 'fallbackJobId':old_id}
    assert send(c,w,t,data).status_code==200
    receipt=c.get(url+'/'+t['task_id'],headers=a).json()['receipt']
    assert receipt['fallbackJobId']==old_id and 'imagesExhausted' not in receipt
    assert c.post(DIRECT+'/claim',headers=w).status_code==204


def test_ledger_outage_and_recovery(site,monkeypatch):
    from app.sourcing import jiancent_route
    from app.ledger_recovery import retry_deferred
    from app.sourcing.ledger_logs import install
    from test_sourcing_ledger_logs import Recorder
    import time
    c,url,a,w,b,sessions=configure(site)
    logs=Recorder()
    install(sessions,logs)
    with monkeypatch.context() as patch:
        def outage(*args):
            raise RuntimeError('ledger offline')
        patch.setattr(jiancent_route,'project_ledger',outage)
        assert c.post(url,headers=a,json=b).status_code==202
        task=claim(c,w)
        assert send(c,w,task,dict(status='success',result=FOUND)).status_code==200
    for _ in range(2):
        with sessions.begin() as s:
            retry_deferred(s,int(time.time())+10)
    with sessions.begin() as s:
        t=s.scalars(select(Task)).one()
        assert t.step=='judgment'
        assert any(v.get('ledger_task_id')==t.id and v.get('task_id')==task['task_id'] for _,_,v in logs.rows)
        assert s.query(RpaTask).count()==1


def test_lease_expiry_late_evidence(site):
    c,url,a,w,b,sessions=configure(site)
    c.post(url,headers=a,json=b)
    t=claim(c,w)
    with sessions.begin() as s:
        s.get(RpaTask,t['task_id']).lease_until=1
    assert c.post(DIRECT+'/claim',headers=w).status_code==204
    with sessions.begin() as s:
        assert s.scalars(select(Task)).one().state=='review'
    assert send(c,w,t,dict(status='success',result=FOUND)).status_code==200
    assert c.post(DIRECT+'/claim',headers=w).status_code==204
    with sessions.begin() as s:
        assert s.scalars(select(Task)).one().step=='judgment'
