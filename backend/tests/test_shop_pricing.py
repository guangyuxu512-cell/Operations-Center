"""Isolated workstations, real draft/transfer, quote and receipt handlers. No external requests."""
from dataclasses import replace
from decimal import Decimal
import json
import time
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.marketing.shop_pricing import Terms, calculator
from app.selection.center_client import CenterClient, MappedShop
from app.selection.service import DomainError
from app.task_ledger import Task
from test_ledger_listing import activate, issue, receipt, post, read, URL
from test_sourcing import candidate, setup_app
from test_product_pricing import candidate_phase
from test_sourcing_multi import seed_capture, body

PRICES = '/api/v1/marketing/shop-pricing'
TARGET = '（货款 + 固定加价）÷ 定价系数 + 实际运费 + 预留运费'
TERMS = dict(markup='3', coefficient='0.62', reserve='2', discountZhe='7',
             targetFormula=TARGET, listingFormula='成交价 ÷ 折扣',
             offers=[dict(type='新人礼金', content='5 元'), dict(type='商品优惠券', content='满 30 减 3')])
PLANS = [TERMS, dict(TERMS, markup='2', coefficient='0.70', reserve='0', discountZhe='8', offers=[]),
         dict(TERMS, markup='1', coefficient='0.80', reserve='1', discountZhe=None,
              offers=[dict(type='节日加赠', content='任选一份')])]


def settings(sid, terms, version=0):
    return dict(shops=[dict(platformShopId=sid, expectedVersion=version)], terms=terms)


@pytest.mark.parametrize('formula', ['价格+1','__import__("os")','货款**999','货款/','1e4','[货款]', '货款.__class__'])
def test_invalid_formula(formula):
    with pytest.raises(ValidationError):
        Terms(**dict(TERMS, targetFormula=formula))


def test_custom_formula_and_no_profit_floor():
    terms = Terms(**dict(TERMS, targetFormula='货款 × 0.5 + 实际运费', listingFormula='成交价 - 1'))
    assert calculator(terms)(Decimal(10), Decimal(0)) == dict(targetPrice='5.00', price='4.00')
    full_width = Terms(**dict(TERMS, targetFormula=' （货款＋实际运费－1）× 0.5 ', listingFormula='成交价'))
    assert calculator(full_width)(Decimal('10.01'), Decimal('2'))['price'] == '5.51'
    with pytest.raises(DomainError):
        calculator(Terms(**dict(TERMS, listingFormula='成交价 / 0')))(Decimal(1), Decimal(0))


def stores(app, monkeypatch):
    rows = []
    for i in (1, 2, 3):
        rows.append(MappedShop(str(uuid4()), str(i), '9112'+str(i), '同名测试店', True, None,
                               device_name='Mac', skill_version='3.1.0', executor_kind='workstation'))
    rows.append(MappedShop(str(uuid4()), 'old', '91121', '旧设备', False, None,
                           device_name='旧设备', skill_version='3.1.0', executor_kind='workstation'))

    async def mapped(_client, **options):
        return rows
    monkeypatch.setattr(CenterClient, 'mapped_shops', mapped)
    app.state.settings = replace(app.state.settings, center_origin='https://center.example.test', center_token='fixture')
    return rows


def test_dynamic_store_inventory_permissions_revisions_and_preview(tmp_path, monkeypatch):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as c:
        rows = stores(app, monkeypatch)
        only = c.get(PRICES, headers=admin).json()['shops']
        assert len(only) == 3 and all(item['available'] for item in only)
        rows.append(MappedShop(str(uuid4()), 'new', '9999', '新店', True, None, executor_kind='workstation'))
        assert len(c.get(PRICES, headers=admin).json()['shops']) == 4
        data = settings('9999', TERMS)
        for changed in [1, 0]:
            result = c.put(PRICES, headers=admin, json=data)
            assert result.status_code == 200 and result.json()['changed'] == changed, result.text
        for permission in ['warehouse.read', 'marketing.read']:
            _, actor = issue(c, admin, [permission])
            actual = c.get(PRICES, params=dict(platformShopId='9999'), headers=actor).json()
            assert not actual['canEdit'] and actual['shops'][0]['offers'][0]['content'] == '7折'
            assert c.put(PRICES, headers=actor, json=data).status_code == 403
        _, denied = issue(c, admin, ['group.read'])
        assert c.get(PRICES, headers=denied).status_code == 403
        assert c.put(PRICES, headers=admin, json=settings('9999', PLANS[1])).status_code == 409
        assert c.put(PRICES, headers=admin, json=settings('8888', TERMS)).status_code == 404
        assert c.put(PRICES, headers=admin, json=settings('9999', PLANS[1],1)).json()['changed'] == 1
        assert c.put(PRICES, headers=admin, json=settings('9999', None,2)).json()['shops'][0]['version'] == 3
        for terms, expected in zip(PLANS, ['37.10', '25.18', '17.75']):
            reply = c.post(PRICES+'/preview', headers=admin, json=dict(terms=terms,goodsCost='10',shipping='3'))
            assert reply.json()['price'] == expected
        assert c.post(PRICES+'/preview', headers=admin, json=dict(terms=TERMS,goodsCost='10')).status_code == 422


@pytest.mark.parametrize('added', [False, True])
def test_transfer_and_shop_receipts_once(tmp_path, monkeypatch, added):
    app, admin, _ = setup_app(tmp_path)
    key = tmp_path/'local'
    key.write_text('synthetic', encoding='utf8')
    key.chmod(0o600)
    packets = []
    pid = 'manual:987654321'
    def library(request):
        if request.method == 'POST':
            packets.append(json.loads(request.content))
            raise httpx.ReadTimeout('simulated lost receipt')
        if request.url.path == '/api/v1/products':
            return httpx.Response(200, json={'items':[dict(product_id=pid, source_platform='douyin',
                        source_product_id='123456789')] if packets else []})
        ref = packets[0]['transferRef']
        if added:
            ref = dict(ref, goodsCosts={**ref['goodsCosts'], 'extra': '4.40'}, addedShipping={'extra': '1.30'})
        return httpx.Response(200, json={'transferRef':ref})
    app.state.product_library_transport = httpx.MockTransport(library)
    with TestClient(app) as c:
        stores(app, monkeypatch)
        uid, reporter = issue(c, admin, ['ledger.read','ledger.report'])
        activate(app, tmp_path, reporter=uid)
        app.state.settings = replace(app.state.settings, product_library_write_token_file=key,
                                     ledger_shop_since=int(time.time()) - 200)
        cid, _ = candidate(c,admin,legacy=False)
        seed_capture(c,cid)
        base = f'/api/v1/candidates/{cid}/sourcing'
        data = body()
        for i, row in enumerate(data['skus']):
            row['candidates'][0].update(quantity=i+1, shipping=str(i))
        data['skus'][1]['candidates'][0]['shipping'] = None
        assert not c.put(base+'/ai-draft',headers=admin,json=data).json()['ready']
        assert candidate_phase(c, admin, cid)['processingStatus'] != 'ready_to_transfer'
        assert c.post(base+'/transfer',headers=admin,json={}).status_code == 409 and not packets
        data['skus'][1]['candidates'][0]['shipping'] = '3'
        draft = c.put(base+'/ai-draft',headers=admin,json=data).json()
        assert candidate_phase(c, admin, cid)['processingStatus'] == 'ready_to_transfer'
        assert draft['ready'] and all('salePrice' not in row for row in draft['skus'])
        assert c.get(base+'/pricing-plan',headers=admin).status_code == 404
        for expected in [503,200,200]:
            reply = c.post(base+'/transfer',headers=admin,json={})
            assert reply.status_code == expected, reply.text
        assert len(packets) == 1
        packet = packets[0]
        ref = packet['transferRef']
        assert not any(item['price'] for item in packet['edit']['specStructure']['skus'])
        assert 'shipping' not in json.dumps(packet)
        assert sorted(ref['goodsCosts'].values()) == sorted(['8.50','17.00','25.50','34.00','42.50'])
        path = URL+'/listing-quote'
        request = dict(source='pdc',productId=pid,**{k:ref[k] for k in ['candidateId','captureVersion','draftHash']})
        results = []
        for shop,terms in zip(['121','122','123'],PLANS):
            sid = '91'+shop
            payload = dict(request,jstShopId=shop,platformShopId=sid)
            assert c.post(path,headers=admin,json=payload).status_code == 403
            assert c.post(path,headers=reporter,json=payload).status_code == 409
            assert c.put(PRICES,headers=admin,json=settings(sid,terms)).is_success
            q = c.post(path,headers=reporter,json=payload)
            assert q.status_code == 200, q.text
            assert q.json() == c.post(path,headers=reporter,json=payload).json()
            assert c.post(path,headers=reporter,json=dict(payload,draftHash='0'*64)).status_code == 409
            result = next(item for item in q.json()['skus'] if item['quantity']==2)
            assert result['goodsCost']=='17.00' and result['shipping']=='3.00'
            results.append(result['price'])
            if added:
                extra = dict(addedSkus={'extra': dict(goodsCost='4.40', shipping='1.30')})
                response = c.post(path, headers=reporter, json={**payload, **extra})
                assert response.status_code == 200, response.text
                priced = response.json()
                assert 'addedSkus' not in priced
                assert priced['skus'][:-1] == q.json()['skus']
                assert priced['skus'][-1] == dict(merchantCode='extra', quantity=1, goodsCost='4.40',
                    shipping='1.30', targetPrice={'121':'15.24','122':'10.44','123':'9.05'}[shop],
                    price={'121':'21.77','122':'13.05','123':'9.05'}[shop])
                assert c.post(path, headers=reporter, json={**payload, **extra}).json() == priced
                assert c.post(path, headers=reporter, json=payload).json() == q.json()
                first = next(iter(ref['goodsCosts']))
                clash = dict(payload, addedSkus={first: dict(goodsCost='0', shipping='0')})
                assert c.post(path, headers=reporter, json=clash).status_code == 409
                for invalid in [dict(goodsCost='1'),dict(goodsCost='1',shipping=None),
                                dict(goodsCost='1',shipping='-1'),dict(goodsCost='0.001',shipping='0')]:
                    bad = dict(payload, addedSkus={'new':invalid})
                    assert c.post(path, headers=reporter, json=bad).status_code == 422
        assert results == ['53.23','37.68','26.50']
        with app.state.database.sessions() as db:
            kinds = [row.kind for row in db.scalars(select(Task))]
            assert kinds.count('transfer')==1 and 'pricing' not in kinds and 'listing' not in kinds, kinds
        for shop in ['121','122','123']:
            event = receipt(shop,objectId=pid)
            assert post(c,reporter,event)['taskId'] == post(c,reporter,event)['taskId']
        assert len(read(c,admin,productLibraryId=pid,kind='listing'))==3


def test_old_draft_read_and_separate_cleanup(tmp_path):
    from app.sourcing.retire_pricing import retire
    from app.sourcing.models import ProductPricingPlan, SourcingDraft, SourcingTransfer
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        cid, _ = candidate(client, admin, legacy=False)
        seed_capture(client,cid)
        path = f"/api/v1/candidates/{cid}/sourcing/ai-draft"
        data = body()
        for sku in data["skus"]:
            sku["candidates"][0]["shipping"] = "0.00"
        assert client.put(path,headers=admin,json=data).json()["ready"]
        with app.state.database.sessions.begin() as db:
            row = db.get(SourcingDraft, cid)
            row.payload = dict(schemaVersion=2, skus=[dict(x,salePrice="89.00") for x in row.payload["skus"]])
            db.add(ProductPricingPlan(candidate_id=cid, discount_zhe=7, stages=[],version=1,updated_at=1))
        fresh = client.get(path,headers=admin).json()
        assert fresh["ready"] and "salePrice" not in fresh["skus"][0]
        with app.state.database.sessions() as db:
            preview = retire(db)
            assert preview["changed"] == preview["drafts"] == preview["productPlans"] == 1
            assert db.get(SourcingDraft,cid).payload["schemaVersion"] == 2
            db.add(SourcingTransfer(candidate_id=cid,capture_sha256="a"*64,draft_sha256="d"*64,updated_at=1))
            db.commit()
            assert retire(db,apply=True)["retained"] == 1
            assert db.get(SourcingDraft,cid).payload["schemaVersion"] == 2
            db.delete(db.get(SourcingTransfer,cid))
            db.commit()
            assert retire(db,apply=True)==preview and retire(db,apply=True)["changed"]==0
            assert db.get(ProductPricingPlan,cid) is None
            assert db.get(SourcingDraft,cid).payload["schemaVersion"]==3
        assert client.get(path,headers=admin).json()==fresh
