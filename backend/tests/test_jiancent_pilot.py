import json
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import select
from app.rpa_queue.models import RpaTask
from app.selection.models import CapturedProduct
from app.sourcing.models import SourcingJob
from app.task_ledger import Task
from test_jiancent import DIRECT, IMAGE, OFFER, QUOTE, SEARCH, SHOP, SKU, send, site
from test_sourcing_postgres import sourcing_database_url

YES = dict(match=True, sameProduct=True, sameSpec=True, basis='image_and_spec', offerId=OFFER, skuId=SKU)
FOUND = dict(SEARCH, dataOnly=True, productId='789456', poolSize=2, offers=[
    dict(SEARCH['offers'][0], supportsDs=True, supportsDouyin=True, supportsEncryptedOrder=True,
         skus=[dict(SEARCH['offers'][0]['skus'][0], itemId=OFFER, stock=1)])])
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
    headers = {**worker, 'X-Jiancent-Shadow-Shop':'pool-v1', 'X-Jiancent-Results':'page-v1'}
    return client, prefix+'/pilot', admin, headers, dict(body,imageUrl=IMAGE), sessions


def claim(client, worker):
    r = client.post(DIRECT+'/claim', headers=worker)
    assert r.status_code == 200
    return r.json()


def elapsed(sessions):
    with sessions.begin() as s:
        for r in s.scalars(select(RpaTask).where(RpaTask.state=='done')):
            r.finished_at = 1


def test_ai_requests_search_and_preview_without_software_decision(site):
    c, url, admin, w, body, sessions = configure(site)
    def post(**kw):
        return c.post(url,headers=admin,json={**body,**kw})
    assert post(skuId='blue').status_code == 409
    assert post(imageUrl=None).status_code == 422
    assert post(imageUrl=IMAGE+'-unrelated').status_code == 409
    first = post()
    assert first.status_code == 202
    ledger = first.json()['ledgerTaskId']
    assert ledger and post().json() == first.json()
    assert post(requestId=str(uuid4())).status_code==409
    assert post(skuId='blue').status_code == 409
    assert c.post(DIRECT+'/claim',headers=site[3]).status_code == 204
    assert c.post(DIRECT+'/claim',headers={**site[3], 'X-Jiancent-Shadow-Shop':'pool-v1'}).status_code==204
    task=claim(c,w)
    assert task['input']['rotation']==0 and task['input']['img']==IMAGE
    assert send(c,w,task,dict(status='success',result=FOUND)).status_code==200
    d=url+'/'+task['task_id']+'/decision'
    assert c.post(d,headers=admin,json=dict(YES,requestId=str(uuid4()))).status_code==409
    assert c.post(DIRECT+'/claim',headers=w).status_code==204
    source=c.get(url+'/'+task['task_id'],headers=admin).json()
    assert source['receipt']['offers']==FOUND['offers'] and source['ledgerTaskId']==ledger
    preview=dict(operation='preview',requestId=str(uuid4()),searchId=task['task_id'],
                 offerId=OFFER,skuId=SKU,ledgerTaskId=ledger)
    for invalid in [dict(preview,skuId='55555'),dict(preview,ledgerTaskId=str(uuid4())),
                    dict(preview,searchId=str(uuid4())),dict(preview,offerId='123456')]:
        assert c.post(url,headers=admin,json=invalid).status_code in (404,409)
    out=c.post(url,headers=admin,json=preview)
    assert out.status_code==202
    assert c.post(url,headers=admin,json=preview).json()==out.json()
    assert c.post(url,headers=admin,json=dict(preview,skuId='55555')).status_code==409
    p=claim(c,w)
    assert p['task_id']==out.json()['taskId'] and p['input']['quotedBy']==SHOP
    for _ in range(2):
        assert send(c,w,p,dict(status='success',result=QUOTE)).status_code==200
    result=c.get(url+'/'+p['task_id'],headers=admin).json()
    assert result['ledgerTaskId']==ledger and result['receipt']==QUOTE
    with sessions.begin() as s:
        t=s.scalars(select(Task).where(Task.kind=='sourcing')).one()
        assert (t.id,t.state,t.step,t.closed_at)==(ledger,'pending','judgment',None)
        assert set(t.detail['sourceJobs'])=={task['task_id'],p['task_id']}
        assert s.query(RpaTask).count()==2
    draft=url.split('/jiancent')[0]+'/ai-draft'
    choice=dict(offerUrl=f'https://detail.1688.com/offer/{OFFER}.html', supplierSkuId=SKU, supplierSpec='白色',
                unitPrice='2.22', shipping='2.50', selected=True, quoteId=p['task_id'])
    def save(**changes):
        return c.put(draft,headers=admin,json=dict(captureVersion='a'*64,skus=[
            dict(skuId='white',status='matched',candidates=[dict(choice,**changes)]),
            dict(skuId='blue',status='uncertain')]))
    for change in [dict(unitPrice='0.01'),dict(shipping='0'),dict(supplierSpec='红色'),
                   dict(quoteId=task['task_id']),dict(supplierSkuId='111111')]:
        assert save(**change).status_code==409
    accepted=save(quantity=2)
    assert accepted.status_code==200,accepted.text
    row=accepted.json()['skus'][0]['candidates'][0]
    assert (row['goodsCost'],row['shipping'],row['totalCost'])==('4.44','2.50','6.94')
    assert 'jiancent_preview' in accepted.text and p['task_id'] in accepted.text


@pytest.mark.parametrize('code', ['JC_COOLDOWN','JC_TIMEOUT','JC_UNAVAILABLE','JC_IDENTITY','JC_AUTH'])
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
    elapsed(sessions)
    assert 'nextTaskId' not in out
    assert c.post(DIRECT+'/claim',headers=w).status_code==204
    with sessions.begin() as s:
        assert s.scalars(select(Task)).one().state=='review'
        assert s.query(RpaTask).count()==1


@pytest.mark.parametrize('again', [False, True])
def test_explicit_shop_limit_one_handoff_same_image_and_ledger(site, again):
    c,url,a,w,b,sessions=configure(site,both=True)
    receipt=c.post(url,headers=a,json=b).json()
    first=claim(c,w)
    reject=dict(status='failed', error_code='JC_SHOP_LIMIT', error_message='本店次数已达上限')
    for _ in range(2):
        assert send(c,w,first,reject).status_code==200
    next_id=c.get(url+'/'+first['task_id'],headers=a).json()['receipt']['nextTaskId']
    assert c.post(url,headers=a,json=b).json()['receipt']['nextTaskId']==next_id
    assert c.post(url,headers=a,json=dict(b,requestId=str(uuid4()))).status_code==409
    second=claim(c,w)
    assert second['task_id']==next_id
    assert second['input']['img']==first['input']['img']==IMAGE
    assert second['local_shops'][0]['platform_shop_id']=='200000'
    result=reject if again else dict(status='success',result=EMPTY)
    for _ in range(2):
        assert send(c,w,second,result).status_code==200
    read=c.get(url+'/'+next_id,headers=a).json()
    assert read['ledgerTaskId']==receipt['ledgerTaskId'] and 'nextTaskId' not in read['receipt']
    assert c.post(DIRECT+'/claim',headers=w).status_code==204
    with sessions.begin() as s:
        t=s.scalars(select(Task)).one()
        assert t.state==('review' if again else 'pending')
        assert set(t.detail['openReads'])==({next_id} if again else set())
        assert set(t.detail['sourceJobs'])=={first['task_id'],next_id}
        assert s.query(RpaTask).count()==2 and s.query(SourcingJob).count()==0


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


def test_only_ai_picks_the_image_even_when_empty(site):
    c,url,a,w,b,sessions=configure(site)
    imgs=['https://p3-item.ecombdimg.com/%d.jpg'%n for n in range(4)]
    with sessions.begin() as s:
        x=s.get(CapturedProduct,site[5])
        original=x.payload
        x.payload={**x.payload,'mainImages':imgs[1:3],'detailImages':imgs[3:],
                   'skus':[dict(skuId='white',image=imgs[0],specs=[dict(value='白色')])]}
    ledger=None
    for n in [2,0,3,1]:
        request=dict(b,imageUrl=imgs[n],requestId=str(uuid4()))
        reply=c.post(url,headers=a,json=request)
        assert reply.status_code==202
        ledger=ledger or reply.json()['ledgerTaskId']
        assert ledger==reply.json()['ledgerTaskId']
        t=claim(c,w)
        assert t['input']['img']==imgs[n]
        data=dict(status='success',result=EMPTY)
        for _ in range(2):
            assert send(c,w,t,data).status_code==200
        receipt=c.get(url+'/'+t['task_id'],headers=a).json()['receipt']
        assert receipt==EMPTY
        assert c.post(url,headers=a,json=request).json()['taskId']==t['task_id']
        assert c.post(url,headers=a,json=dict(request,imageUrl=imgs[(n+1)%4])).status_code==409
        assert c.post(DIRECT+'/claim',headers=w).status_code==204
    with sessions.begin() as s:
        assert s.query(SourcingJob).count()==0 and s.query(RpaTask).count()==4
        t=s.scalars(select(Task)).one()
        assert (t.state,t.step,t.reason,t.closed_at)==('pending','judgment',None,None)
        assert len(t.detail['sourceJobs'])==4
        s.get(CapturedProduct,site[5]).payload=original


def test_another_image_does_not_resolve_the_unconfirmed_read(site):
    c,url,a,w,b,sessions=configure(site)
    alternate='https://p3-item.ecombdimg.com/alternate.jpg'
    with sessions.begin() as s:
        record=s.get(CapturedProduct,site[5])
        record.payload={**record.payload,'mainImages':[IMAGE,alternate]}
    first=c.post(url,headers=a,json=b).json()
    original=claim(c,w)
    assert c.post(url,headers=a,json=dict(b,requestId=str(uuid4()))).status_code==409
    second=c.post(url,headers=a,json=dict(b,imageUrl=alternate,requestId=str(uuid4()))).json()
    assert second['ledgerTaskId']==first['ledgerTaskId']
    failure=dict(status='failed',error_code='JC_TIMEOUT',error_message='智能店长试算未确认')
    assert send(c,w,original,failure).status_code==200
    other=claim(c,w)
    assert other['task_id']==second['taskId']
    assert send(c,w,other,dict(status='success',result=FOUND)).status_code==200
    with sessions.begin() as s:
        row=s.scalars(select(Task)).one()
        assert row.state=='review' and row.reason=='unconfirmed'
        assert set(row.detail['openReads'])=={first['taskId']}
        assert s.query(RpaTask).count()==2 and not s.query(SourcingJob).count()
    assert c.post(url,headers=a,json=dict(b,requestId=str(uuid4()))).status_code==409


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


def test_ai_claim_and_ledger_event_keep_the_same_round(site):
    from test_ledger_batches import BATCHES, claim as reserve, enable, make_batch, ok, post
    from test_sourcing_ledger_logs import Recorder, install
    c,url,a,w,b,sessions=configure(site)
    enable(c.app)
    logs=Recorder()
    install(sessions,logs)
    parent=ok(c.post(BATCHES,headers=a,json=make_batch(site[6])))['taskId']
    ticket=reserve(c,a,parent)
    body=dict(b,ledgerTaskId=ticket['taskId'],attemptId=ticket['attemptId'])
    for bad in [b,dict(body,ledgerTaskId=str(uuid4())),dict(body,attemptId=str(uuid4()))]:
        assert c.post(url,headers=a,json=bad).status_code==409
    task=c.post(url,headers=a,json=body)
    assert task.status_code==202
    assert task.json()['ledgerTaskId']==ticket['taskId']
    job=claim(c,w)
    for _ in range(2):
        assert send(c,w,job,dict(status='success',result=EMPTY)).status_code==200
    with sessions.begin() as s:
        t=s.get(Task,ticket['taskId'])
        assert (t.origin,t.state,t.sequence,t.lease_until)==('external','running',ticket['sequence'],ticket['leaseUntil'])
        assert t.detail['sourceJobs']=={job['task_id']:'jiancent'}
        assert s.query(Task).count()==2 and s.query(RpaTask).count()==1
    assert any(x.get('ledger_task_id')==ticket['taskId'] and x.get('task_id')==job['task_id']
               and x.get('shop_id')==SHOP for _,_,x in logs.rows)
    assert post(c,a,ticket,outcome='rejected').status_code==200
    assert c.post(url,headers=a,json=body).json()['taskId']==job['task_id']
    assert c.post(url,headers=a,json=dict(body,requestId=str(uuid4()))).status_code==409
    with sessions.begin() as s:
        assert s.get(Task,ticket['taskId']).detail['outcome']=='rejected'
        assert s.query(Task).count()==2 and s.query(RpaTask).count()==1


def test_report_all_ranks_and_unknowns_do_not_guess_prices(site):
    c,url,a,w,b,sessions=configure(site)
    first=FOUND['offers'][0]
    partial=dict(first,rank=2,offerId=None,title=None,skus=None,supportsDs=None)
    rows=[dict(first,supportsDs=False,skus=[dict(first['skus'][0],stock=0)]),partial]
    raw=dict(FOUND,found=2,offers=rows)
    req=c.post(url,headers=a,json=b).json()
    job=claim(c,w)
    assert job['input']['dataOnly'] is True
    assert send(c,w,job,dict(status='success',result=raw)).status_code==200
    assert c.get(url+'/'+req['taskId'],headers=a).json()['receipt']==raw
    assert c.post(DIRECT+'/claim',headers=w).status_code==204


@pytest.mark.parametrize('bad',[SEARCH,dict(FOUND,found=2),dict(FOUND,dataOnly=False)])
def test_incomplete_page_is_not_an_empty_or_successful_match(site,bad):
    c,url,a,w,b,sessions=configure(site)
    task=c.post(url,headers=a,json=b).json()
    job=claim(c,w)
    assert send(c,w,job,dict(status='success',result=dict(bad,productId='789456',poolSize=2))).status_code==200
    receipt=c.get(url+'/'+task['taskId'],headers=a).json()['receipt']
    assert receipt['error']=='JC_RECEIPT_INVALID' and 'offers' not in receipt
    assert c.post(DIRECT+'/claim',headers=w).status_code==204
    with sessions.begin() as s:
        assert s.scalars(select(Task)).one().state=='review'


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
    assert c.post(url,headers=a,json=dict(b,requestId=str(uuid4()))).status_code==409
    assert send(c,w,t,dict(status='success',result=FOUND)).status_code==200
    assert c.post(DIRECT+'/claim',headers=w).status_code==204
    with sessions.begin() as s:
        assert s.scalars(select(Task)).one().step=='judgment'


def retry_body(first, body):
    return dict(body, requestId=str(uuid4()), confirmRetryOf=first['taskId'], ledgerTaskId=first['ledgerTaskId'])


def test_loss_needs_confirmation_and_only_replaces_one_read(site, monkeypatch):
    from types import SimpleNamespace
    from app.sourcing import jiancent_route
    c, url, a, w, b, sessions = configure(site, both=True, skus=['white','blue'])
    first = c.post(url, headers=a, json=b).json()
    retry = retry_body(first, b)
    def post(body):
        return c.post(url, headers=a, json=body)
    assert post(retry).status_code == 409
    original = claim(c, w)
    assert post(retry).status_code == 409
    with sessions.begin() as s:
        s.get(RpaTask,first['taskId']).lease_until=1
    assert c.post(DIRECT+'/claim', headers=w).status_code==204
    with sessions.begin() as s:
        at = s.get(RpaTask,first['taskId']).finished_at
    monkeypatch.setattr(jiancent_route,'time',SimpleNamespace(time=lambda: at+1799))
    assert post(retry).status_code == 409
    monkeypatch.setattr(jiancent_route,'time',SimpleNamespace(time=lambda: at+1800))
    for invalid in [dict(b, requestId=str(uuid4())), dict(retry, skuId='blue'),
                    dict(retry, confirmRetryOf=str(uuid4())), dict(retry, ledgerTaskId=None),
                    dict(retry, ledgerTaskId=str(uuid4())),dict(retry, requestId=b['requestId'])]:
        assert post(invalid).status_code==409
    replacement = post(retry)
    assert replacement.status_code==202
    assert post(retry).json()==replacement.json()
    assert post(dict(retry,requestId=str(uuid4()))).status_code==409
    other = claim(c, w)
    assert other['task_id']==replacement.json()['taskId']!=first['taskId']
    assert send(c,w,original,dict(status='failed',error_code='JC_SHOP_LIMIT',error_message='原任务迟到')).status_code==200
    with sessions.begin() as s:
        t=s.scalars(select(Task)).one()
        assert t.id==replacement.json()['ledgerTaskId']==first['ledgerTaskId']
        assert set(t.detail['openReads'])=={other['task_id']}
        assert t.detail['readRetries'][first['taskId']]==dict(reason='no_result',at=at+1800,replacement=other['task_id'])
    for _ in range(2):
        assert send(c,w,other,dict(status='success',result=EMPTY)).status_code==200
    with sessions.begin() as s:
        t=s.scalars(select(Task)).one()
        assert not t.detail['openReads'] and t.step=='judgment'
        assert t.closed_at is None and s.query(RpaTask).count()==2 and not s.query(SourcingJob).count()


@pytest.mark.parametrize('legacy',[False,True])
def test_missing_original_requires_age_and_confirmation(site,legacy):
    c,url,a,w,b,sessions=configure(site)
    first=c.post(url,headers=a,json=b).json()
    job=claim(c,w)
    assert send(c,w,job,dict(status='failed',error_code='JC_TIMEOUT',error_message='未确认')).status_code==200
    retry=retry_body(first,b)
    with sessions.begin() as s:
        s.delete(s.get(RpaTask,first['taskId']))
        if legacy:
            t=s.get(Task,first['ledgerTaskId'])
            entry=dict(t.detail['openReads'][first['taskId']])
            entry.pop('since')
            t.detail={**t.detail,'openReads':{first['taskId']:entry}}
    assert c.post(url,headers=a,json=retry).status_code==409
    with sessions.begin() as s:
        t=s.get(Task,first['ledgerTaskId'])
        entry=t.detail['openReads'][first['taskId']]
        assert entry['since']>1
        t.detail={**t.detail,'openReads':{first['taskId']:dict(entry,since=1)}}
    assert c.post(url,headers=a,json=dict(b,requestId=str(uuid4()))).status_code==409
    for _ in range(2):
        assert c.post(url,headers=a,json=retry).status_code==202
    with sessions.begin() as s:
        t=s.scalars(select(Task)).one()
        assert t.detail['readRetries'][first['taskId']]['reason']=='task_missing'
        assert s.query(RpaTask).count()==1


def test_recheck_live_row_even_if_ledger_still_says_unknown(site):
    c,url,a,w,b,sessions=configure(site)
    first=c.post(url,headers=a,json=b).json()
    original=claim(c,w)
    with sessions.begin() as s:
        s.get(RpaTask,first['taskId']).lease_until=1
    assert c.post(DIRECT+'/claim',headers=w).status_code==204
    with sessions.begin() as s:
        stale=s.get(Task,first['ledgerTaskId']).detail
    assert send(c,w,original,dict(status='success',result=EMPTY)).status_code==200
    elapsed(sessions)
    with sessions.begin() as s:
        s.get(Task,first['ledgerTaskId']).detail=stale
    assert c.post(url,headers=a,json=retry_body(first,b)).status_code==409
    with sessions.begin() as s:
        assert s.query(RpaTask).count()==1
        assert 'readRetries' not in s.get(Task,first['ledgerTaskId']).detail


def test_confirmed_price_reread_keeps_claim_shop_and_original_ledger(site):
    from test_ledger_batches import BATCHES, claim as reserve, enable, make_batch, ok
    c,url,a,w,b,sessions=configure(site,both=True)
    enable(c.app)
    parent=ok(c.post(BATCHES,headers=a,json=make_batch(site[6])))['taskId']
    claim_info=reserve(c,a,parent)
    ids=dict(ledgerTaskId=claim_info['taskId'],attemptId=claim_info['attemptId'])
    assert c.post(url,headers=a,json=dict(b,**ids)).status_code==202
    search=claim(c,w)
    assert send(c,w,search,dict(status='success',result=FOUND)).status_code==200
    price=dict(operation='preview',requestId=str(uuid4()),searchId=search['task_id'],offerId=OFFER,skuId=SKU,**ids)
    first=c.post(url,headers=a,json=price).json()
    job=claim(c,w)
    assert send(c,w,job,dict(status='failed',error_code='JC_TIMEOUT',error_message='未确认')).status_code==200
    elapsed(sessions)
    retry=retry_body(first,price)
    assert c.post(url,headers=a,json=dict(retry,attemptId=str(uuid4()))).status_code==409
    assert c.post(url,headers=a,json=retry).status_code==202
    again=claim(c,w)
    assert again['local_shops']==job['local_shops']
    assert send(c,w,again,dict(status='success',result=QUOTE)).status_code==200
    with sessions.begin() as s:
        child=s.get(Task,claim_info['taskId'])
        assert child.batch_id==parent and child.state=='running' and child.sequence==claim_info['sequence']
        assert child.detail['openReads']=={} and len(child.detail['sourceJobs'])==3
        assert s.query(Task).count()==2 and s.query(RpaTask).count()==3 and not s.query(SourcingJob).count()


def test_optional_limits_report_both_counts_and_keep_item_scope(site):
    c,url,a,w,b,sessions=configure(site)
    cfg=c.app.state.settings
    pool=json.loads(cfg.jiancent_pilot)
    for i in range(32):
        pool['shops'].append(dict(local=f'shop{i}',platform=str(200000+i)))
        pool['items'][str(uuid4())]=dict(version='a'*64,skus=['white'])
    def install(**limits):
        c.app.state.settings=replace(cfg,jiancent_pilot=json.dumps(dict(pool,**limits)))
    install(maxItems=30,maxShops=31)
    err=c.post(url,headers=a,json=b)
    assert err.status_code==503 and '商品共 33，上限 30，超出 3' in err.text
    assert '店铺共 33，上限 31，超出 2' in err.text
    assert c.post(DIRECT+'/claim',headers=w).status_code==204
    for invalid in [0,-1,True,'33']:
        install(maxItems=invalid)
        assert c.post(url,headers=a,json=b).status_code==503
    install(maxItems=33,maxShops=33)
    assert c.post(url,headers=a,json=dict(b,skuId='blue')).status_code==409
    first=c.post(url,headers=a,json=b)
    assert first.status_code==202
    install()
    assert c.post(url,headers=a,json=b).json()==first.json()
    del pool['items'][site[5]]
    install()
    assert c.post(url,headers=a,json=b).status_code==403
    with sessions.begin() as s:
        assert s.query(RpaTask).count()==1


def more_captures(c, admin, sessions, seed, group, count):
    from app.selection.models import NativeCollectionJob
    for i in range(count):
        pid, sub = str(123456790+i), str(uuid4())
        cid = c.post('/api/v1/candidates', headers=admin, json=dict(productId=pid,groupId=group)).json()['candidateId']
        with sessions.begin() as s:
            s.add(NativeCollectionJob(id=sub, candidate_id=cid, task_id=uuid4().hex, state='completed',
                                      item_status='saved', created_at=1, updated_at=1))
            s.flush()
            s.add(CapturedProduct(candidate_id=cid, submission_id=sub, payload_sha256='a'*64,
                captured_at=1, payload=dict(s.get(CapturedProduct,seed).payload,productId=pid)))
        yield cid


def test_existing_30_item_config_replays_on_one_ledger_per_candidate(site):
    c, url, a, w, b, sessions = configure(site)
    cfg = c.app.state.settings
    pool = json.loads(cfg.jiancent_pilot)
    for cid in more_captures(c, a, sessions, site[5], site[6], 29):
        pool['items'][cid]=pool['items'][site[5]]
    c.app.state.settings=replace(cfg,jiancent_pilot=json.dumps(pool))
    seen = set()
    for cid in pool['items']:
        link = url.replace(site[5],cid)
        body = dict(b,requestId=str(uuid4()))
        first = c.post(link,headers=a,json=body)
        assert first.status_code==202
        assert c.post(link,headers=a,json=body).json()==first.json()
        seen.add(first.json()['ledgerTaskId'])
        task = claim(c,w)
        assert task['task_id']==first.json()['taskId']
        for _ in range(2):
            assert send(c,w,task,dict(status='success',result=EMPTY)).status_code==200
    with sessions.begin() as s:
        rows=s.scalars(select(Task).where(Task.kind=='sourcing')).all()
        assert len(rows)==len(seen)==len({t.object_id for t in rows})==s.query(RpaTask).count()==30
        assert all(t.id in seen and t.step=='judgment' and t.closed_at is None for t in rows)
        assert s.query(SourcingJob).count()==0


def use_authorized(c):
    cfg = c.app.state.settings
    pool = json.loads(cfg.jiancent_pilot)
    del pool['items']
    c.app.state.settings = replace(cfg, jiancent_pilot=json.dumps(dict(pool, scope='authorized')))


@pytest.mark.parametrize('two_shops', [False, True])
def test_ready_on_receipt_and_only_busy_shop_waits(site, monkeypatch, two_shops):
    from types import SimpleNamespace
    from app.rpa_queue import api, service
    clock = SimpleNamespace(time=lambda: 1_900_000_000)
    monkeypatch.setattr(api, 'time', clock)
    monkeypatch.setattr(service, 'time', clock)
    c, url, admin, w, body, sessions = configure(site, both=two_shops)
    use_authorized(c)
    ids = [site[5], *more_captures(c, admin, sessions, site[5], site[6], 2)]
    requests = []
    for cid in ids:
        response = c.post(url.replace(site[5], cid), headers=admin, json=dict(body, requestId=str(uuid4())))
        assert response.status_code == 202
        requests.append(response.json()['taskId'])
    first = claim(c, w)
    if two_shops:
        second = claim(c, w)
        assert first['local_shops'] != second['local_shops']
    assert c.post(DIRECT + '/claim', headers=w).status_code == 204
    success = dict(status='success', result=EMPTY)
    assert send(c, w, first, success).status_code == 200
    again = claim(c, w)
    assert again['local_shops'] == first['local_shops']
    assert again['input']['rotation'] == 1
    assert send(c, w, first, success).status_code == 200
    assert c.post(DIRECT + '/claim', headers=w).status_code == 204
    assert send(c, w, again, success).status_code == 200
    if not two_shops:
        second = claim(c, w)
    assert send(c, w, second, success).status_code == 200
    assert {first['task_id'], second['task_id'], again['task_id']} == set(requests)
    with sessions.begin() as s:
        assert s.query(RpaTask).filter_by(state='done', attempt=1, finished_at=clock.time()).count() == 3
        assert s.query(Task).filter_by(kind='sourcing').count() == 3


def test_direct_reads_share_four_shops_without_restricting_ai(site):
    c, url, admin, w, body, sessions = configure(site, both=True)
    use_authorized(c)
    cfg = c.app.state.settings
    pool = json.loads(cfg.jiancent_pilot)
    pool['shops'].extend([{'local':'third', 'platform':'300000'}, {'local':'fourth', 'platform':'400000'}])
    c.app.state.settings = replace(cfg, jiancent_pilot=json.dumps(pool))
    ids = [site[5], *more_captures(c, admin, sessions, site[5], site[6], 11)]
    requests = []
    for cid in ids:
        request = dict(body, requestId=str(uuid4()))
        result = c.post(url.replace(site[5], cid), headers=admin, json=request)
        assert result.status_code == 202
        assert c.post(url.replace(site[5], cid), headers=admin, json=request).json() == result.json()
        requests.append(result.json())
    direct = {**w, 'X-Jiancent-Mode':'direct-v1'}
    claimed = [claim(c, direct) for _ in ids]
    assert len({t['task_id'] for t in claimed}) == len(ids)
    assert len({t['local_shops'][0]['platform_shop_id'] for t in claimed[:4]}) == 4
    assert sorted([sum(t['local_shops'][0]['platform_shop_id'] == shop for t in claimed)
                   for shop in (SHOP,'200000','300000','400000')]) == [3,3,3,3]
    assert c.get(POOL, headers=admin).json()['readyCount'] == 4
    for task in claimed:
        terminal = dict(status='success', result=EMPTY)
        assert send(c, direct, task, terminal).status_code == 200
        assert send(c, direct, task, terminal).status_code == 200
    with sessions.begin() as s:
        assert s.query(Task).filter_by(kind='sourcing').count() == len(ids)
        assert s.query(RpaTask).filter_by(kind='jiancent', state='done', attempt=1).count() == len(ids)
        assert len({r['ledgerTaskId'] for r in requests}) == len(ids)


def test_zero_supplier_cost_is_reported_as_a_fact():
    from app.sourcing.jiancent import Quote
    value = Quote(operation='preview', offerId=OFFER, skuId=SKU, specId='a01', region='445202',
                  quantity=1, unitFen=0, shippingFen=250, totalFen=250, priceChanged=False)
    assert value.unitFen == 0 and value.shippingFen == 250


@pytest.mark.parametrize('error, ready', [('JC_IDENTITY', 2), ('JC_AUTH', 2),
                                          ('JC_SHOP_LIMIT', 2), ('JC_COOLDOWN', 2)])
def test_direct_recovery_does_not_pause_unrelated_shops(site, error, ready):
    c, url, admin, w, body, sessions = configure(site, both=True)
    use_authorized(c)
    assert c.post(url, headers=admin, json=body).status_code == 202
    direct = {**w, 'X-Jiancent-Mode':'direct-v1'}
    task = claim(c, direct)
    assert send(c, direct, task, dict(status='failed', error_code=error, error_message='')).status_code == 200
    pool = c.get(POOL, headers=admin).json()
    assert pool['readyCount'] == ready
    assert pool['shops'][1]['state'] == 'ready'


def test_device_cooldown_still_blocks_pending_search(site):
    c, url, admin, w, body, sessions = configure(site, both=True)
    use_authorized(c)
    assert c.post(url, headers=admin, json=body).status_code == 202
    task = claim(c, w)
    cid = next(more_captures(c, admin, sessions, site[5], site[6], 1))
    pending = c.post(url.replace(site[5], cid), headers=admin, json=dict(body, requestId=str(uuid4())))
    assert pending.status_code == 202
    failure = dict(status='failed', error_code='JC_COOLDOWN', error_message='需要验证')
    assert send(c, w, task, failure).status_code == 200
    assert c.post(DIRECT + '/claim', headers=w).status_code == 204
    elapsed(sessions)
    assert claim(c, w)['task_id'] == pending.json()['taskId']


def test_resume_60_without_manifest_including_first_unsent_review(site):
    import time
    from test_ledger_batches import BATCHES, URL, claim as reserve, enable, make_batch, ok, post
    from test_ledger_options import AI, access, group
    c, url, admin, w, b, sessions = configure(site)
    enable(c.app)
    gid = group(c, admin, 'AI 新选的商品')
    bot = access(c, admin, [gid], AI + ['candidate.source', 'collection.read'])
    ids = set(more_captures(c, admin, sessions, site[5], gid, 60))
    parent = ok(c.post(BATCHES, headers=bot, json=make_batch(gid, 60, objectIds=sorted(ids))))['taskId']
    seen = set()
    for i in range(60):
        item = reserve(c, bot, parent)
        cid = item['objectId']
        link = url.replace(site[5], cid)
        body = dict(b, skuId='blue', requestId=str(uuid4()), ledgerTaskId=item['taskId'], attemptId=item['attemptId'])
        if i == 0:
            assert c.post(link, headers=bot, json=body).status_code == 403
            review = dict(eventId='refused', taskId=item['taskId'], attemptId=item['attemptId'],
                          sequence=item['sequence'] + 1, observedAt=int(time.time()), step='search',
                          state='review', reason='unconfirmed')
            item['sequence'] = ok(c.post(URL+'/events', headers=bot, json=review))['sequence']
            assert c.post(DIRECT+'/claim', headers=w).status_code == 204
            use_authorized(c)
            assert c.post(url, headers=bot, json=b).status_code == 404
            other = access(c, admin, [gid], AI + ['candidate.source', 'collection.read'])
            assert c.post(link, headers=other, json=body).status_code == 409
        first = c.post(link, headers=bot, json=body)
        assert first.status_code == 202 and first.json()['ledgerTaskId'] == item['taskId']
        assert c.post(link, headers=bot, json=body).json() == first.json()
        job = claim(c, w)
        assert job['task_id'] == first.json()['taskId']
        for _ in range(2):
            assert send(c, w, job, dict(status='success', result=EMPTY)).status_code == 200
        assert c.get(link+'/'+job['task_id'], headers=bot).json()['receipt']['offers'] == []
        assert post(c, bot, item, outcome='no_source').status_code == 200
        seen.add(cid)
    assert seen == ids and ok(c.get(BATCHES+'/'+parent, headers=bot))['finished'] == 60
    with sessions.begin() as s:
        assert s.query(Task).filter_by(kind='sourcing', object_type='candidate').count() == 60
        assert s.query(RpaTask).count() == 60 and s.query(SourcingJob).count() == 0


def test_authorized_skill_keeps_old_reads_checks_current_snapshot_and_reopens_new_round(site):
    c, url, admin, w, b, sessions = configure(site)
    first = c.post(url, headers=admin, json=b).json()
    use_authorized(c)
    job = claim(c, w)
    assert send(c, w, job, dict(status='success', result=FOUND)).status_code == 200
    with sessions.begin() as s:
        s.get(CapturedProduct, site[5]).payload_sha256 = 'c'*64
    assert c.post(url, headers=admin, json=b).json()['taskId'] == first['taskId']
    preview = dict(operation='preview', requestId=str(uuid4()), searchId=job['task_id'], offerId=OFFER, skuId=SKU)
    assert c.post(url, headers=admin, json=preview).status_code == 409
    for change in [dict(imageUrl=IMAGE+'-unrelated'), dict(skuId='not-captured')]:
        assert c.post(url, headers=admin, json=dict(b, requestId=str(uuid4()), **change)).status_code == 409
    with sessions.begin() as s:
        closed = s.get(Task, first['ledgerTaskId'])
        closed.state, closed.closed_at = 'completed', closed.created_at
    second = c.post(url, headers=admin, json=dict(b, skuId='blue', requestId=str(uuid4()))).json()
    assert second['captureVersion'] == 'c'*64 and second['ledgerTaskId'] not in (None, first['ledgerTaskId'])
    assert c.post(url, headers=admin, json=b).json()['taskId'] == first['taskId']
    with sessions.begin() as s:
        assert s.query(RpaTask).count() == s.query(Task).count() == 2


def test_authorized_skill_requires_real_permissions_and_explicit_config(site):
    from test_ledger_options import access
    c, url, a, w, b, sessions = configure(site)
    cfg = c.app.state.settings
    pool = json.loads(cfg.jiancent_pilot)
    c.app.state.settings = replace(cfg, jiancent_pilot=json.dumps(dict(pool, scope='authorized')))
    assert c.post(url, headers=a, json=b).status_code == 503
    assert c.post(DIRECT+'/claim', headers=w).status_code == 204
    del pool['items']
    c.app.state.settings = replace(cfg, jiancent_pilot=json.dumps(pool))
    assert c.post(url, headers=a, json=b).status_code == 404
    c.app.state.settings = cfg
    use_authorized(c)
    for permissions in (['collection.read'], ['candidate.source']):
        bot = access(c, a, [site[6]], permissions)
        assert c.post(url, headers=bot, json=b).status_code == 403
    with sessions.begin() as s:
        assert not s.scalar(select(RpaTask.id))
    bot = access(c, a, [site[6]], ['candidate.source', 'collection.read'])
    response = c.post(url, headers=bot, json=b)
    assert response.status_code == 202
    link = url+'/'+response.json()['taskId']
    cfg = c.app.state.settings
    for changes in [dict(device=str(uuid4())), dict(batch=str(uuid4()))]:
        c.app.state.settings = replace(cfg, jiancent_pilot=json.dumps(dict(pool, scope='authorized', **changes)))
        assert c.get(link, headers=bot).status_code == 404


def test_postgres_one_claim_wave_fills_distinct_idle_shops(sourcing_database_url):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.rpa_queue.service import claim as take
    from app.sourcing.jiancent_pool import Pilot
    from app.sourcing.jiancent_route import _queue

    engine = create_engine(sourcing_database_url)
    scope = Pilot(str(uuid4()), (('one', SHOP), ('two', '200000')), str(uuid4()), None, True)
    start = Barrier(4)

    def request(_):
        with Session(engine) as s, s.begin():
            s.connection()
            start.wait(timeout=10)
            return take(s, scope.device, 'a' * 64, now=2000, workstation=True, jiancent_shop=scope)

    try:
        with Session(engine) as s, s.begin():
            for _ in range(4):
                _queue(s, scope, str(uuid4()), dict(protocol='pool-v1', batch=scope.batch,
                       operation='search', dataOnly=True, candidateId=str(uuid4())))
        with ThreadPoolExecutor(max_workers=4) as pool:
            tasks = [t for t in pool.map(request, range(4)) if t]
        assert len(tasks) == len({t['task_id'] for t in tasks}) == 2
        assert {t['local_shops'][0]['platform_shop_id'] for t in tasks} == {SHOP, '200000'}
    finally:
        engine.dispose()


def test_postgres_direct_wave_balances_without_duplicate_claims(sourcing_database_url):
    from collections import Counter
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.rpa_queue.service import claim as take
    from app.sourcing.jiancent_pool import Pilot
    from app.sourcing.jiancent_route import _queue

    engine = create_engine(sourcing_database_url, pool_size=12, max_overflow=0)
    scope = Pilot(str(uuid4()), (('one', SHOP), ('two', '200000'), ('three', '300000'), ('four', '400000')),
                  str(uuid4()), None, True)
    start = Barrier(12)

    def request(_):
        with Session(engine) as s, s.begin():
            s.connection()
            start.wait(timeout=15)
            return take(s, scope.device, 'a' * 64, now=2000, workstation=True,
                        jiancent_shop=scope, jiancent_direct=True)

    try:
        with Session(engine) as s, s.begin():
            for _ in range(12):
                _queue(s, scope, str(uuid4()), dict(protocol='pool-v1', batch=scope.batch,
                       operation='search', dataOnly=True, candidateId=str(uuid4())))
        with ThreadPoolExecutor(max_workers=12) as pool:
            tasks = list(pool.map(request, range(12)))
        assert all(tasks) and len({t['task_id'] for t in tasks}) == 12
        assert sorted(Counter(t['local_shops'][0]['platform_shop_id'] for t in tasks).values()) == [3,3,3,3]
        for shop in (SHOP, '200000', '300000', '400000'):
            assert sorted(t['input']['rotation'] for t in tasks
                          if t['local_shops'][0]['platform_shop_id'] == shop) == [0,1,2]
    finally:
        engine.dispose()


def test_postgres_direct_pool_indexes_with_history(sourcing_database_url):
    import json
    from sqlalchemy import create_engine, text

    engine = create_engine(sourcing_database_url)
    device = str(uuid4())

    def nodes(plan):
        yield plan
        for child in plan.get('Plans', []):
            yield from nodes(child)

    try:
        with engine.begin() as connection:
            connection.execute(text("""INSERT INTO ops_rpa_tasks
                (id,kind,dispatch_id,device_id,local_shop_id,platform_shop_id,skill_id,request,
                 state,attempt,created_at,updated_at,finished_at,page_key)
                SELECT md5('id'||g), 'jiancent', md5('dispatch'||g), :device, 'local',
                       CASE g%4 WHEN 0 THEN '100001' WHEN 1 THEN '200000' WHEN 2 THEN '300000' ELSE '400000' END,
                       'douyin.jiancent', '{}', 'done', 1, g, g, g, g
                FROM generate_series(1,100000) g"""), {'device':device})
            connection.execute(text('ANALYZE ops_rpa_tasks'))
            queries = {
                'last': ("SELECT finished_at FROM ops_rpa_tasks WHERE platform_shop_id=:shop AND state='done' "
                         "AND attempt>0 AND finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT 1"),
                'active': ("SELECT count(*) FROM ops_rpa_tasks WHERE device_id=:device AND kind='jiancent' "
                           "AND platform_shop_id=:shop AND state='running'"),
                'rotation': ("SELECT page_key FROM ops_rpa_tasks WHERE device_id=:device AND kind='jiancent' "
                             "AND platform_shop_id=:shop AND page_key IS NOT NULL ORDER BY page_key DESC LIMIT 1"),
                'cooldown': ("SELECT platform_shop_id FROM ops_rpa_tasks WHERE device_id=:device AND kind='jiancent' "
                             "AND state='done' AND attempt>0 AND finished_at>198200"),
            }
            for label, query in queries.items():
                document = connection.execute(text('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' + query),
                                              {'device':device, 'shop':SHOP}).scalar_one()
                if isinstance(document, str):
                    document = json.loads(document)
                plan = document[0]['Plan']
                all_nodes = list(nodes(plan))
                assert not any(n['Node Type'] == 'Seq Scan' and n.get('Relation Name') == 'ops_rpa_tasks'
                               for n in all_nodes), (label, plan)
                print('DIRECT_PLAN', label, 'ms', round(document[0]['Execution Time'], 3),
                      'rows', plan['Actual Rows'], 'indexes',
                      [n['Index Name'] for n in all_nodes if 'Index Name' in n])
    finally:
        engine.dispose()


def test_postgres_busy_receipt_and_queue_beyond_30(sourcing_database_url):
    from types import SimpleNamespace
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.selection.service import DomainError
    from app.sourcing.jiancent_pool import Pilot, assign
    from app.sourcing.jiancent_route import _confirmed_retry, _queue
    engine = create_engine(sourcing_database_url)
    cid, ledger, query = (str(uuid4()) for _ in range(3))
    scope = Pilot(str(uuid4()), (('local',SHOP),), str(uuid4()), {cid:dict(version='a'*64,skus=['white'])},True)
    data = dict(protocol='pool-v1',batch=scope.batch, dataOnly=True, candidateId=cid, candidateSkuId='white',
                captureVersion='a'*64, ledgerTaskId=ledger, readKey=query, operation='search')
    try:
        with Session(engine) as s, s.begin():
            for i in range(40):
                row=_queue(s,scope,str(uuid4()),dict(data,operation='preview',quotedBy='200000'))
                row.created_at=1
            wanted=_queue(s,scope,str(uuid4()),data).id
        with Session(engine) as s, s.begin():
            row=assign(s,scope,2000)
            assert row.id==wanted
            row.state, row.finished_at, row.shadow_result='done',1,dict(error='JC_LEASE_EXPIRED')
        body=SimpleNamespace(ledgerTaskId=ledger,confirmRetryOf=wanted,requestId=str(uuid4()))
        active=SimpleNamespace(id=ledger,object_id=cid,detail=dict(openReads={wanted:dict(query=query,reason='unconfirmed')}))
        with Session(engine) as other, other.begin():
            other.get(RpaTask,wanted,with_for_update=True)
            with Session(engine) as s, pytest.raises(DomainError) as err:
                _confirmed_retry(SimpleNamespace(session=s),scope,active,body,query,2000)
            assert err.value.status==409 and '正在更新' in err.value.message
        with Session(engine) as s:
            assert _confirmed_retry(SimpleNamespace(session=s),scope,active,body,query,2000)=='no_result'
    finally:
        engine.dispose()


POOL = '/api/v1/sourcing/jiancent/pool'


def test_pool_readonly_four_shops_and_scoped_reader(site):
    from test_ledger_options import access
    from sqlalchemy import event

    c, url, a, w, b, sessions = configure(site, both=True)
    use_authorized(c)
    cfg = c.app.state.settings
    data = json.loads(cfg.jiancent_pilot)
    data['shops'] += [dict(local='third', platform='300003'), dict(local='fourth', platform='400004')]
    c.app.state.settings = replace(cfg, jiancent_pilot=json.dumps(data))
    assert c.get(POOL).status_code == 401
    for perms in (['collection.read'], ['candidate.source']):
        assert c.get(POOL, headers=access(c, a, [site[6]], perms)).status_code == 403
    bot = access(c, a, [site[6]], ['candidate.source', 'collection.read'])
    sql = []

    def observe_sql(_, __, statement, *args):
        sql.append(statement.strip().upper())

    bind = sessions.kw['bind']
    event.listen(bind, 'before_cursor_execute', observe_sql)
    try:
        for _ in range(2):
            r = c.get(POOL, headers=bot)
            assert r.status_code == 200 and r.headers['cache-control'] == 'no-store'
            result = r.json()
            assert result == dict(asOf=result['asOf'], shopCount=4, readyCount=4,
                                  shops=[dict(slot=i, state='ready', cooldownUntil=None) for i in range(1, 5)])
    finally:
        event.remove(bind, 'before_cursor_execute', observe_sql)
    # Each call adds one device primary-key lookup, never one query per shop.
    assert len(sql) == 6
    assert sum('FROM OPS_JIANCENT_POOL' in q and 'WHERE OPS_JIANCENT_POOL.DEVICE_ID =' in q for q in sql) == 2
    assert all(q.startswith('SELECT') and 'FOR UPDATE' not in q and 'ADVISORY' not in q for q in sql)
    with sessions.begin() as s:
        assert s.query(Task).count() == s.query(RpaTask).count() == 0
    for val in ('', '{', json.dumps(dict(data, shops=data['shops']*2))):
        c.app.state.settings = replace(cfg, jiancent_pilot=val)
        assert c.get(POOL, headers=bot).status_code == 503


@pytest.mark.parametrize('failure,ready', [('JC_IDENTITY', 1), ('JC_COOLDOWN', 0), ('JC_BUSY', 2)])
def test_pool_agrees_with_allocator_and_cooldown_expiry(site, failure, ready):
    c, url, a, w, b, sessions = configure(site, both=True)
    use_authorized(c)
    assert c.post(url, headers=a, json=b).status_code == 202
    assert c.get(POOL, headers=a).json()['readyCount'] == 2
    running = claim(c, w)
    live = c.get(POOL, headers=a).json()
    assert live['readyCount'] == 1 and live['shops'][0]['state'] == 'busy'
    assert send(c, w, running, dict(status='failed', error_code=failure, error_message='')).status_code == 200
    snap = c.get(POOL, headers=a).json()
    assert snap['readyCount'] == ready
    assert sum(s['state'] == 'cooldown' and s['cooldownUntil'] > snap['asOf'] for s in snap['shops']) == 2-ready
    cid, = more_captures(c, a, sessions, site[5], site[6], 1)
    assert c.post(url.replace(site[5], cid), headers=a, json=dict(b, requestId=str(uuid4()))).status_code == 202
    response = c.post(DIRECT+'/claim', headers=w)
    assert response.status_code == (200 if ready else 204)
    if ready:
        assert response.json()['local_shops'][0]['platform_shop_id'] == '200000'
    elapsed(sessions)
    assert c.get(POOL, headers=a).json()['readyCount'] == (1 if ready else 2)


def test_postgres_snapshot_pages_and_retry_same_receipt(tmp_path, sourcing_database_url, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import secrets
    import httpx
    from fastapi.testclient import TestClient
    from sqlalchemy import text
    from app.config import Settings
    from app.main import create_app
    from app.security.scoped_tokens import MASTER
    from app.selection.models import Candidate, Group, NativeCollectionJob
    from app.selection.service import SelectionService
    from app.sourcing import ai_draft, jiancent_route, product_pricing, service
    from test_ledger_options import access

    settings = Settings(database_url=sourcing_database_url, state_dir=tmp_path,
                        admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40))
    app = create_app(settings)
    device, cid = str(uuid4()), str(uuid4())
    app.state.center_transport = httpx.MockTransport(lambda _: httpx.Response(
        200, headers={'cache-control':'no-store'}, json={'device_id':device, 'device_enabled':True}))
    with TestClient(app) as c:
        app.state.settings = replace(settings, native_workstation_operations_enabled=True,
                                     direct_rpa_enabled=True, center_origin='https://center.test')
        admin = {'Authorization':'Bearer '+settings.admin_token}
        worker = {'X-Device-ID':device, 'Authorization':'Bearer '+secrets.token_urlsafe(40),
                  'X-Executor-Kind':'workstation', 'X-Workstation-Instance':str(uuid4()),
                  'X-Workstation-Generation':'1'}
        sessions = app.state.database.sessions
        with sessions.begin() as s:
            group = s.scalar(select(Group.id))
            s.add(Candidate(id=cid, platform='douyin', product_id='123456789', category_path=[],
                            group_id=group, selected_at=1, updated_at=1))
            s.flush()
            sub = str(uuid4())
            s.add(NativeCollectionJob(id=sub, candidate_id=cid, task_id=uuid4().hex,
                state='completed', item_status='saved', created_at=1, updated_at=1))
            s.flush()
            s.add(CapturedProduct(candidate_id=cid, submission_id=sub, payload_sha256='a'*64,
                  captured_at=1, payload={'productId':'123456789','title':'测试','mainImages':[IMAGE],
                  'skus':[{'skuId':'white','specs':[{'value':'白色'}]}]}))
        prefix = f'/api/v1/candidates/{cid}/sourcing/jiancent'
        c, url, a, w, body, _ = configure((c, prefix, admin, worker, dict(operation='search',
            skuId='white', requestId=str(uuid4())), cid, group))
        use_authorized(c)
        bot = access(c, a, [group], ['candidate.source', 'collection.read'])
        ledger = c.post(url, headers=bot, json=body).json()['ledgerTaskId']
        first = claim(c, w)
        assert send(c, w, first, dict(status='success', result=FOUND)).status_code == 200
        data = dict(operation='preview', requestId=str(uuid4()), searchId=first['task_id'],
                    offerId=OFFER, skuId=SKU, ledgerTaskId=ledger)
        rid = c.post(url, headers=bot, json=data).json()['taskId']
        job = claim(c, w)
        assert job['task_id'] == rid
        for page in (service.workspace, ai_draft.read, product_pricing.read):
            with sessions() as reader, sessions.begin() as writer:
                page(SelectionService(reader), MASTER, cid)
                assert reader.scalar(text('SHOW transaction_read_only')) == 'on'
                assert writer.get(Candidate, cid, with_for_update={'nowait':True})
        receipt = dict(status='success', result=QUOTE)
        waiting = Event()
        original = jiancent_route.received

        def signal(*args):
            waiting.set()
            return original(*args)

        monkeypatch.setattr(jiancent_route, 'received', signal)
        with ThreadPoolExecutor(max_workers=2) as pool, sessions.begin() as busy:
            busy.get(Candidate, cid, with_for_update=True)
            pending = pool.submit(send, c, w, job, receipt)
            assert waiting.wait(3)
            assert pool.submit(c.get, '/health').result(timeout=3).status_code == 200
            assert not pending.done()
            assert pending.result(timeout=8).status_code == 503
            assert busy.get(RpaTask, rid).state == 'running'
        with sessions() as reader:
            request = type('Request', (), {'app':app})()
            read = lambda: jiancent_route.read(cid, rid, request, SelectionService(reader), MASTER)
            assert read()['state'] == 'running'
            assert send(c, w, job, receipt).status_code == 200
            assert read()['state'] == 'running'
        assert send(c, w, job, receipt).status_code == 200
        assert c.get(url+'/'+rid, headers=bot).json()['receipt'] == QUOTE
        assert c.post(url, headers=bot, json=data).json()['taskId'] == rid
        with sessions.begin() as s:
            assert s.get(RpaTask, rid).attempt == 1 and s.query(RpaTask).count() == 2
            assert s.query(Task).count() == 1 and s.get(Task, ledger).detail['openReads'] == {}
            other = str(uuid4())
            s.add(Group(id=other, name='其他', name_key='其他', purpose='custom', created_at=1))
            s.flush()
            s.get(Candidate, cid).group_id = other
        assert c.get(url+'/'+rid, headers=bot).status_code == 404
