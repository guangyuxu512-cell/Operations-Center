"""AI picks both mappings from a single search. No legacy job, live shop or library."""
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from app.rpa_queue.models import RpaTask
from app.selection.models import CapturedProduct
from app.sourcing.models import SourceMatch, SourcingDraft, SourcingTransfer
from app.task_ledger import Task
from test_jiancent import OFFER, QUOTE, SKU, send, site
from test_sourcing_postgres import sourcing_database_url
from test_jiancent_pilot import FOUND, claim, configure

URL = f'https://detail.1688.com/offer/{OFFER}.html'
BLUE = dict(QUOTE, skuId='5556667779', specId='xyz', shippingFen=0, totalFen=222)


@pytest.fixture
def dual(site):
    c, url, auth, w, search, sessions = configure(site, skus=['white', 'blue'])
    cid = site[5]
    sessions.configure(info={**sessions.kw['info'], 'ledger_candidate_actions':True})
    with sessions.begin() as s:
        cap = s.get(CapturedProduct, cid)
        original = cap.payload
        cap.payload = dict(original, skus=[dict(row, stock=20, specs=[dict(row['specs'][0], name='颜色')])
                                           for row in original['skus']])
    try:
        first = c.post(url, headers=auth, json=search)
        assert first.status_code == 202
        ledger = first.json()['ledgerTaskId']
        image = claim(c, w)
        page = deepcopy(FOUND)
        items = page['offers'][0]['skus']
        items.append(dict(items[0], skuId=BLUE['skuId'], specId=BLUE['specId'], spec='蓝色'))
        assert send(c, w, image, dict(status='success', result=page)).status_code == 200
        ids = []
        for q in (QUOTE, BLUE):
            preview = dict(operation='preview', requestId=str(uuid4()), searchId=image['task_id'],
                           offerId=OFFER, skuId=q['skuId'], ledgerTaskId=ledger)
            r = c.post(url, headers=auth, json=preview)
            assert r.status_code == 202, r.text
            job = claim(c, w)
            ids.append(job['task_id'])
            assert send(c, w, job, dict(status='success', result=q)).status_code == 200
        draft = dict(captureVersion='a'*64, offerUrl=URL, skus=[
            dict(skuId='white', status='matched', supplierSkuId=SKU, supplierSpec='白色',
                 unitPrice='2.22', shipping='2.50', salePrice='20.00'),
            dict(skuId='blue', status='matched', supplierSkuId=BLUE['skuId'], supplierSpec='蓝色',
                 unitPrice='2.22', quoteId=ids[1], salePrice='21.00')])
        yield c, url.split('/jiancent')[0], auth, sessions, cid, draft, ids
    finally:
        with sessions.begin() as s:
            s.get(CapturedProduct, cid).payload = original


def test_invalid_evidence_does_not_replace_the_decision(dual):
    c, base, auth, sessions, cid, draft, ids = dual
    path = base + '/ai-draft'
    def save(body):
        return c.put(path, headers=auth, json=body)
    for change in [dict(supplierSkuId='98765'), dict(supplierSpec='蓝色'), dict(unitPrice='1.22'),
                   dict(shipping='0'), dict(quoteId=ids[1]), dict(quoteId=str(uuid4()))]:
        bad = deepcopy(draft)
        bad['skus'][0].update(change)
        assert save(bad).status_code == 409
    for change in [dict(captureVersion='b'*64), dict(offerUrl=URL.replace(OFFER,'999999')),
                   dict(skus=draft['skus'][:1])]:
        assert save(dict(draft, **change)).status_code == 409
    with sessions.begin() as s:
        task = s.get(RpaTask, ids[0])
        data = task.request
    for field, value in [('candidateId',str(uuid4())), ('ledgerTaskId',str(uuid4())),
                         ('quotedBy','wrong'), ('captureVersion','f'*64)]:
        with sessions.begin() as s:
            s.get(RpaTask, ids[0]).request = {**data, field:value}
        assert save(draft).status_code == 409
    with sessions.begin() as s:
        s.get(RpaTask, ids[0]).request = data
    for invalid in [None, {'error':'JC_TIMEOUT'}, dict(QUOTE, review='POOL_CHANGED'),
                    dict(QUOTE, totalFen=9), dict(QUOTE, offerId='987654'),
                    dict(QUOTE, unitFen=333, totalFen=583, priceChanged=True),
                    {k:v for k,v in QUOTE.items() if k != 'shippingFen'}]:
        with sessions.begin() as s:
            s.get(RpaTask, ids[0]).shadow_result = invalid
        assert save(draft).status_code == 409
    with sessions.begin() as s:
        assert s.get(SourcingDraft, cid) is None and not s.query(SourceMatch).count()
        s.get(RpaTask, ids[0]).shadow_result = QUOTE
    ok = save(draft)
    assert ok.status_code == 200, ok.text
    assert save(dict(draft, offerUrl=URL.replace(OFFER,'987654'))).status_code == 409
    assert c.get(path, headers=auth).json() == ok.json()


@pytest.mark.parametrize('nested', [True, False])
def test_purchase_quantity_scales_only_goods_and_preserves_quoted_shipping(dual, nested):
    c, base, auth, sessions, cid, draft, ids = dual
    path = base + '/ai-draft'
    white = draft['skus'][0]
    if nested:
        choice = {k:white.pop(k) for k in ('supplierSkuId', 'supplierSpec', 'unitPrice', 'shipping')}
        white['candidates'] = [dict(choice, offerUrl=URL, selected=True, quantity=6, quoteId=ids[0])]
        choice = white['candidates'][0]
    else:
        choice = white
        choice.update(quantity=6)
    for field, value, code in [('quantity',0,422), ('quantity',True,422),
                               ('unitPrice','13.32',409), ('shipping','15.00',409)]:
        bad = deepcopy(draft)
        target = bad['skus'][0]
        (target['candidates'][0] if nested else target)[field] = value
        assert c.put(path, headers=auth, json=bad).status_code == code
    if nested:
        white['quantity'] = 3
        assert c.put(path, headers=auth, json=draft).status_code == 422
        del white['quantity']
    # With or without a repeated shipping field, use the original quote once.
    saved = c.put(path, headers=auth, json=draft)
    assert saved.status_code == 200, saved.text
    result = saved.json()['skus'][0]['candidates'][0]
    assert (result['quantity'], result['unitPrice'], result['shipping']) == (6, '2.22', '2.50')
    assert (result['goodsCost'], result['totalCost']) == ('13.32', '15.82')
    del choice['shipping']
    assert c.put(path, headers=auth, json=draft).json() == saved.json() == c.get(path, headers=auth).json()
    with sessions.begin() as s:
        assert s.get(RpaTask, ids[0]).shadow_result == QUOTE
        assert s.query(RpaTask).count() == 3
        assert s.query(Task).filter_by(object_id=cid, kind='sourcing').count() == 1


def test_original_request_and_receipt_must_still_match(dual):
    c, base, auth, sessions, cid, draft, ids = dual
    path = base + '/ai-draft'
    choice = draft['skus'][0]
    choice.update(quantity=6, quoteId=ids[0])
    del choice['shipping']
    pack = dict(QUOTE, quantity=6, shippingFen=425, totalFen=1757)
    with sessions.begin() as s:
        request = s.get(RpaTask, ids[0]).request
    for data, receipt in [
        (request, pack),
        (dict(request, quantity=6), QUOTE),
        (dict(request, quantity=6), dict(pack, totalFen=647)),
        (dict(request, quantity=6), dict(pack, shippingFen=None)),
        (dict(request, quantity=6), {k:v for k,v in pack.items() if k != 'shippingFen'}),
    ]:
        with sessions.begin() as s:
            row = s.get(RpaTask, ids[0])
            row.request, row.shadow_result = data, receipt
        assert c.put(path, headers=auth, json=draft).status_code == 409
    with sessions.begin() as s:
        row = s.get(RpaTask, ids[0])
        row.request, row.shadow_result = dict(request, quantity=6), pack
        assert not s.query(SourceMatch).filter_by(candidate_id=cid).count()
    choice['shipping'] = '2.50'
    assert c.put(path, headers=auth, json=draft).status_code == 409
    del choice['shipping']
    saved = c.put(path, headers=auth, json=draft)
    assert saved.status_code == 200
    assert saved.json() == c.get(path, headers=auth).json() == c.put(path, headers=auth, json=draft).json()
    result = saved.json()['skus'][0]['candidates'][0]
    assert (result['quoteId'], result['quantity'], result['unitPrice'], result['shipping']) == (ids[0], 6, '2.22', '4.25')
    assert (result['goodsCost'], result['totalCost']) == ('13.32', '17.57')
    assert saved.json()['skus'][0]['quantity'] == 6
    assert 'salePrice' not in saved.json()['skus'][0]
    with sessions.begin() as s:
        assert s.get(RpaTask, ids[0]).shadow_result == pack
        assert s.query(SourceMatch).filter_by(candidate_id=cid, sku_id='white', selected=True).count() == 1
        assert s.query(Task).filter_by(object_id=cid, kind='sourcing').count() == 1


def test_ambiguous_data_and_identical_requotes(dual):
    c, base, auth, sessions, cid, draft, ids = dual
    other = str(uuid4())
    with sessions.begin() as s:
        old = s.get(RpaTask, ids[0])
        t = s.scalar(select(Task).where(Task.kind=='sourcing'))
        t.detail = {**t.detail, 'sourceJobs':{**t.detail['sourceJobs'], other:'jiancent'}}
        s.add(RpaTask(id=other, dispatch_id=other, device_id=old.device_id, platform_shop_id=old.platform_shop_id,
                      local_shop_id=old.local_shop_id, skill_id=old.skill_id, kind='jiancent', request=old.request,
                      state='done', created_at=1, updated_at=1, finished_at=1,
                      shadow_result=dict(QUOTE, shippingFen=350, totalFen=572)))
    del draft['skus'][0]['shipping']
    path = base + '/ai-draft'
    result = c.put(path, headers=auth, json=draft)
    assert result.status_code == 409 and 'quoteId' in result.text
    with sessions.begin() as s:
        s.get(RpaTask, other).shadow_result = QUOTE
    assert c.put(path, headers=auth, json=draft).json()['skus'][0]['shipping'] == '2.50'
    # If two unambiguous old receipts exist, keep the original exact match
    # unless the caller selected the other receipt explicitly.
    with sessions.begin() as s:
        row = s.get(RpaTask, other)
        row.request = dict(row.request, quantity=6)
        row.shadow_result = dict(QUOTE, quantity=6, shippingFen=425, totalFen=1757)
    draft['skus'][0]['quantity'] = 6
    assert c.put(path, headers=auth, json=draft).json()['skus'][0]['shipping'] == '4.25'
    draft['skus'][0]['quoteId'] = ids[0]
    assert c.put(path, headers=auth, json=draft).json()['skus'][0]['shipping'] == '2.50'


def test_confirmed_updated_unit_price_requires_original_quote(dual):
    c, base, auth, sessions, cid, draft, ids = dual
    with sessions.begin() as s:
        s.get(RpaTask, ids[0]).shadow_result = dict(QUOTE, unitFen=300, priceChanged=True, totalFen=550)
    path = base + '/ai-draft'
    draft['skus'][0]['quoteId'] = ids[0]
    assert c.put(path, headers=auth, json=draft).status_code == 409
    draft['skus'][0]['unitPrice'] = '3.00'
    assert c.put(path, headers=auth, json=draft).json()['skus'][0]['unitPrice'] == '3.00'


@pytest.mark.parametrize('site,fault', [(None, f) for f in
    ('ok', 'lost_ack', 'missing', 'wrong_product', 'conflict','stale')] + [('postgres','concurrent')], indirect=['site'])
def test_replay_after_transfer_reads_one_verified_product(dual, tmp_path, fault):
    c, base, auth, sessions, cid, draft, ids = dual
    draft['skus'][0]['quantity'] = 6
    draft['skus'][1]['quantity'] = 2
    token = tmp_path / 'mock-write.token'
    token.write_text('synthetic-only', encoding='utf-8')
    token.chmod(0o600)
    c.app.state.settings = replace(c.app.state.settings, product_library_write_token_file=token)
    products = []
    pid = 'manual:987654321'
    def library(request):
        if request.method == 'POST':
            products.append(json.loads(request.content))
            if fault == 'lost_ack':
                raise httpx.ReadTimeout('response lost')
            return httpx.Response(200, json={'productId':pid if fault != 'wrong_product' else 'manual:11111111'})
        if request.url.path == '/api/v1/products':
            items = [] if not products or fault == 'missing' else [
                dict(product_id=pid, source_platform='douyin', source_product_id='123456789')]
            return httpx.Response(200, json={'items':items})
        assert request.url.path.endswith('/' + pid)
        ref = products[0]['transferRef']
        if fault == 'conflict':
            ref = dict(ref, draftHash='f'*64)
        if fault == 'stale':
            ref = dict(ref, captureVersion='e'*64)
        return httpx.Response(200, json={'transferRef':ref})
    c.app.state.product_library_transport = httpx.MockTransport(library)
    def save():
        return c.put(base+'/ai-draft', headers=auth, json=draft)
    def invoke(action):
        if fault != 'concurrent':
            return action()
        barrier = Barrier(2)
        def simultaneous(_):
            barrier.wait(timeout=10)
            return action()
        with ThreadPoolExecutor(max_workers=2) as workers:
            first, second = workers.map(simultaneous, range(2))
        assert second.status_code == 200 and first.json() == second.json()
        return first
    saved = invoke(save)
    assert saved.status_code == 200, saved.text
    view = saved.json()
    assert view['ready'] and [s['shipping'] for s in view['skus']] == ['2.50','0.00']
    assert [s['candidates'][0]['quoteId'] for s in view['skus']] == ids
    assert save().json() == view == c.get(base+'/ai-draft', headers=auth).json()
    def transfer():
        return c.post(base+'/transfer', headers=auth, json={})
    response = invoke(transfer)
    if fault not in ('ok', 'concurrent'):
        assert response.status_code == (409 if fault in ('conflict','stale') else 503), response.text
        with sessions.begin() as s:
            assert s.get(SourcingTransfer, cid).product_id is None
            assert s.scalar(select(Task).where(Task.kind=='transfer')).state == 'review'
        if fault == 'missing':
            assert transfer().status_code == 503 and len(products) == 1
        fault = 'ok'
        response = transfer()
    assert response.status_code == 200, response.text
    assert response.json()['productId'] == pid
    assert save().json() == view
    assert transfer().json() == response.json()
    assert len(products) == 1 and '1688.com' not in json.dumps(products)
    assert [sku['price'] for sku in products[0]['edit']['specStructure']['skus']] == ['','']
    with sessions.begin() as s:
        assert s.query(SourceMatch).count() == 2 and s.query(RpaTask).count() == 3
        tasks = list(s.scalars(select(Task)))
        assert sorted(t.kind for t in tasks) == ['sourcing','transfer']
        assert all(t.state == 'completed' for t in tasks if t.kind != 'pricing')
        transfer_row = s.get(SourcingTransfer, cid)
        assert transfer_row.product_id == pid
        assert sorted((v['quantity'], v['goodsCost'], v['shipping']) for v in transfer_row.cost_snapshot.values()) == [
            (2, '4.44', '0.00'), (6, '13.32', '2.50')]
