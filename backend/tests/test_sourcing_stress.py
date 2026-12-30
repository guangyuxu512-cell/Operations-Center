"""Opt-in large, isolated PostgreSQL test; never points at production."""
import os
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text

from app.config import Settings
from app.main import create_app
from app.selection.models import Candidate, CapturedProduct, Group, NativeCollectionJob
from app.sourcing.models import SourceMatch, SourceOffer, SourcingDraft
from app.sourcing.sku_codes import merchant_code
from test_sourcing_postgres import sourcing_database_url  # fixture: creates/drops only a fresh isolated schema


pytestmark = pytest.mark.skipif(os.environ.get('OPS_RUN_100K_STRESS') != '1',
                                reason='100k isolated stress test is opt-in')


def test_100k_skus_parallel_write_crud_and_relationship_integrity(tmp_path, sourcing_database_url):
    count, per_product = 5000, 20
    started = time.monotonic()
    engine = create_engine(sourcing_database_url, pool_size=10, max_overflow=20)
    with engine.connect() as conn:
        group_id = conn.scalar(select(Group.id))
    targets = []
    for start in range(0, count, 100):
        candidates, jobs, captures, offers, matches, drafts = [], [], [], [], [], []
        for i in range(start, min(start + 100, count)):
            candidate_id, job_id, product_id = str(uuid4()), str(uuid4()), f'9{i:018d}'
            offer_ids = [str(uuid4()), str(uuid4())]
            urls = [f'https://pdd.example.test/{kind}/{i}' for kind in ('a','b')]
            candidates.append({'id':candidate_id, 'platform':'douyin', 'product_id':product_id,
                'category_path':['模拟类目'], 'group_id':group_id, 'source_status':'pending', 'selected_at':1, 'updated_at':1})
            jobs.append({'id':job_id, 'candidate_id':candidate_id, 'task_id':uuid4().hex,
                         'state':'completed', 'item_status':'saved', 'created_at':1, 'updated_at':1})
            skus, decisions, source_ids = [], [], []
            for j in range(per_product):
                sku_id = f'sku-{j:02d}'
                sku = {'skuId':sku_id, 'stock':999, 'image':'https://images.example.test/sku.jpg',
                       'specs':[{'name':'颜色','value':f'颜色{j}','image':None}]}
                code = merchant_code(SimpleNamespace(platform='douyin', product_id=product_id), sku)
                skus.append(sku)
                decisions.append({'skuId':sku_id,'status':'matched','salePrice':'20.00','reason':''})
                pair = []
                for n, kind in enumerate(('a','b')):
                    match_id = str(uuid4())
                    pair.append(match_id)
                    matches.append({'id':match_id, 'offer_id':offer_ids[n], 'candidate_id':candidate_id,
                        'library_product_id':'operations:'+candidate_id, 'sku_id':sku_id, 'merchant_code':code,
                        'sku_name':f'颜色{j}', 'source_spec':f'规格{j}', 'unit_price':'8.50', 'quantity':1,
                        'shipping':None, 'price_recorded_at':1, 'selected':n == 0,
                        'ai_info':{'supplierSkuId':f'{kind}-{sku_id}','aiScore':95-n,
                                   'reason':'模拟','captureVersion':'a'*64,'priceSource':'ai_supplied'},
                        'created_at':1, 'updated_at':1})
                source_ids.append((code, pair))
            captures.append({'candidate_id':candidate_id, 'submission_id':job_id, 'captured_at':1,
                'payload_sha256':'a'*64, 'payload':{'productId':product_id,'title':'模拟商品',
                    'mainImages':['https://images.example.test/main.jpg'], 'detailImages':[], 'skus':skus}})
            for n, kind in enumerate(('a','b')):
                from hashlib import sha256
                offers.append({'id':offer_ids[n], 'candidate_id':candidate_id, 'platform':'pinduoduo',
                    'url':urls[n], 'url_hash':sha256(urls[n].encode()).hexdigest(), 'title':kind,
                    'ai_info':{'aiScore':95-n}, 'created_at':1, 'updated_at':1})
            drafts.append({'candidate_id':candidate_id, 'capture_sha256':'a'*64, 'updated_at':1,
                           'payload':{'schemaVersion':2, 'skus':decisions}})
            if i < 50:
                targets.append({'id':candidate_id, 'urls':urls, 'offers':offer_ids, 'skus':source_ids})
        with engine.begin() as conn:
            conn.execute(Candidate.__table__.insert(), candidates)
            conn.execute(NativeCollectionJob.__table__.insert(), jobs)
            conn.execute(CapturedProduct.__table__.insert(), captures)
            conn.execute(SourceOffer.__table__.insert(), offers)
            conn.execute(SourceMatch.__table__.insert(), matches)
            conn.execute(SourcingDraft.__table__.insert(), drafts)
    def integrity(expected_skus, expected_matches):
        with engine.connect() as conn:
            counts = conn.execute(text("""SELECT count(*), count(DISTINCT merchant_code),
                count(*) FILTER (WHERE m.library_product_id <> 'operations:' || m.candidate_id
                    OR o.candidate_id <> m.candidate_id OR m.ai_info->>'supplierSkuId' <> o.title || '-' || m.sku_id)
                FROM ops_source_matches m JOIN ops_source_offers o ON o.id=m.offer_id""")).one()
            wrong = conn.scalar(text("""SELECT count(*) FROM (
                SELECT candidate_id, sku_id FROM ops_source_matches GROUP BY candidate_id, sku_id
                HAVING count(*) FILTER (WHERE selected) <> 1 OR count(DISTINCT merchant_code) <> 1
            ) q"""))
            assert counts == (expected_matches, expected_skus, 0) and wrong == 0
    integrity(100000, 200000)
    settings = Settings(legacy_candidate_pricing=True, database_url=sourcing_database_url, state_dir=tmp_path,
                        admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40))
    app = create_app(settings)
    headers = {'Authorization':'Bearer '+settings.admin_token}
    with TestClient(app) as client:
        def draft_for(target, preferred):
            return {'captureVersion':'a'*64,
                'offers':[{'platform':'pinduoduo','url':url,'title':kind,'aiScore':95-n}
                          for n,(url,kind) in enumerate(zip(target['urls'],('a','b')))],
                'skus':[{'skuId':f'sku-{j:02d}','status':'matched','salePrice':'20.00',
                    'candidates':[{'offerUrl':target['urls'][n], 'supplierSkuId':f'{kind}-sku-{j:02d}',
                        'supplierSpec':f'规格{j}','unitPrice':'8.50','aiScore':90-n,'selected':n == preferred}
                        for n,kind in enumerate(('a','b'))]} for j in range(per_product)]}
        gate = Barrier(12)
        def ai_write(index):
            target = targets[index % 4]
            preferred = (index // 4) % 2
            payload = draft_for(target, preferred)
            gate.wait(timeout=20)
            response = client.put('/api/v1/candidates/'+target['id']+'/sourcing/ai-draft', headers=headers, json=payload)
            return response.status_code, response.text
        with ThreadPoolExecutor(max_workers=12) as pool:
            responses = list(pool.map(ai_write, range(12)))
        assert all(code == 200 for code, _ in responses), [(code, text[:200]) for code,text in responses if code != 200]
        gate = Barrier(16)
        def switch(index):
            target = targets[(index // 2) % 4]
            match_id = target['skus'][0][1][index % 2]
            gate.wait(timeout=20)
            response = client.patch('/api/v1/candidates/'+target['id']+'/sourcing/matches/'+match_id+'/selection',
                                    headers=headers, json={'selected':True})
            return response.status_code, response.text
        with ThreadPoolExecutor(max_workers=16) as pool:
            responses = list(pool.map(switch, range(16)))
        assert all(code == 200 for code, _ in responses), [(code, text[:200]) for code,text in responses if code != 200]
        gate = Barrier(16)
        def mixed(index):
            target = targets[0]
            prefix = '/api/v1/candidates/'+target['id']+'/sourcing'
            gate.wait(timeout=20)
            if index % 4 == 0:
                response = client.put(prefix+'/ai-draft', headers=headers, json=draft_for(target, (index // 4) % 2))
                if response.status_code != 200: return (index, False, response.status_code, response.text[:200])
                data = response.json()
                incomplete = [(item['skuId'], item['status'], item['supplierSkuId'], item['unitPrice'], item['salePrice'])
                              for item in data['skus'] if item['status'] != 'matched' or item['unitPrice'] is None
                              or item['salePrice'] is None]
                return (index, len(data['skus']) == per_product and data['ready'], response.status_code,
                        f"draft count={len(data['skus'])} stale={data['stale']} incomplete={incomplete}")
            if index % 4 == 1:
                response = client.patch(prefix+'/matches/'+target['skus'][0][1][(index // 4) % 2]+'/selection',
                                        headers=headers, json={'selected':True})
                return (index, response.status_code == 200, response.status_code, response.text[:200])
            if index % 4 == 2:
                response = client.get(prefix, headers=headers)
                if response.status_code != 200: return (index, False, response.status_code, response.text[:200])
                data = response.json()
                ids = {item['offerId'] for item in data['offers']}
                return (index, len(data['matches']) == 40 and all(item['offerId'] in ids for item in data['matches']),
                        response.status_code, f"workspace matches={len(data['matches'])}")
            response = client.get('/api/v1/sourcing/sku/'+target['skus'][0][0], headers=headers)
            ok = (response.status_code == 200 and response.json()['candidateId'] == target['id']
                  and response.json()['selected'] is not None)
            return (index, ok, response.status_code, 'sku lookup')
        with ThreadPoolExecutor(max_workers=16) as pool:
            mixed_results = list(pool.map(mixed, range(16)))
            assert all(result[1] for result in mixed_results), [result for result in mixed_results if not result[1]]
        # Exercise sustained writes as well as a single simultaneous burst;
        # workers revisit the same products while other products are updated.
        def sustained_write(index):
            target = targets[index % len(targets)]
            response = client.put('/api/v1/candidates/'+target['id']+'/sourcing/ai-draft', headers=headers,
                                  json=draft_for(target, (index // len(targets)) % 2))
            return response.status_code, response.text[:200] if response.status_code != 200 else ''
        with ThreadPoolExecutor(max_workers=16) as pool:
            responses = list(pool.map(sustained_write, range(256)))
        assert all(status == 200 for status, _ in responses), [row for row in responses if row[0] != 200]
        integrity(100000, 200000)
        def lookup_sku(index):
            target, sku_index = targets[index // per_product], index % per_product
            response = client.get('/api/v1/sourcing/sku/'+target['skus'][sku_index][0], headers=headers)
            if response.status_code != 200:
                return False
            data = response.json()
            return (data['candidateId'] == target['id'] and data['skuId'] == f'sku-{sku_index:02d}'
                    and data['selected'] is not None and len(data['candidates']) == 2)
        with ThreadPoolExecutor(max_workers=16) as pool:
            assert all(pool.map(lookup_sku, range(1000)))
        target = targets[20]
        prefix = '/api/v1/candidates/'+target['id']+'/sourcing'
        # Create, read, update and delete a link and a SKU match through the real API.
        created = client.post(prefix+'/offers', headers=headers,
                              json={'platform':'pinduoduo','url':'https://pdd.example.test/crud','title':'CRUD'})
        assert created.status_code == 201
        offer_id = created.json()['offerId']
        duplicate = client.post(prefix+'/offers', headers=headers,
                                json={'platform':'pinduoduo','url':'https://pdd.example.test/crud','title':'重复'})
        assert duplicate.status_code == 409
        assert client.put(prefix+'/offers/'+offer_id, headers=headers,
                          json={'platform':'pinduoduo','url':'https://pdd.example.test/crud','title':'已修改','aiScore':88}).status_code == 200
        match = client.post(prefix+'/offers/'+offer_id+'/matches', headers=headers,
            json={'libraryProductId':'operations:'+target['id'], 'skuId':'sku-00','sourceSpec':'CRUD规格',
                  'unitPrice':'9.50','quantity':1,'shipping':None,'supplierSkuId':'crud-sku','aiScore':88})
        assert match.status_code == 201
        match_id = match.json()['matchId']
        assert client.put(prefix+'/matches/'+match_id, headers=headers,
            json={'sourceSpec':'更新规格','unitPrice':'9.80','quantity':1,'shipping':None,
                  'supplierSkuId':'crud-sku','aiScore':87}).status_code == 200
        assert client.patch(prefix+'/matches/'+match_id+'/selection', headers=headers, json={'selected':True}).status_code == 200
        lookup = client.get('/api/v1/sourcing/sku/'+target['skus'][0][0], headers=headers).json()
        assert lookup['selected']['matchId'] == match_id and lookup['selected']['offer']['title'] == '已修改'
        assert client.delete(prefix+'/matches/'+match_id, headers=headers).status_code == 204
        assert client.get('/api/v1/sourcing/sku/'+target['skus'][0][0], headers=headers).json()['selected'] is None
        assert client.patch(prefix+'/matches/'+target['skus'][0][1][0]+'/selection',
                            headers=headers, json={'selected':True}).status_code == 200
        # A second match is deleted by deleting its source, without affecting other sources.
        again = client.post(prefix+'/offers/'+offer_id+'/matches', headers=headers,
            json={'libraryProductId':'operations:'+target['id'], 'skuId':'sku-01',
                  'sourceSpec':'待删除','quantity':1,'supplierSkuId':'delete-sku'})
        assert again.status_code == 201
        assert client.delete(prefix+'/offers/'+offer_id, headers=headers).status_code == 204
        workspace = client.get(prefix, headers=headers).json()
        assert len(workspace['offers']) == 2 and len(workspace['matches']) == 40
        assert client.delete('/api/v1/candidates/'+target['id'], headers=headers).status_code == 204
        assert client.get(prefix, headers=headers).status_code == 404
        assert client.get('/api/v1/candidates/'+targets[21]['id'], headers=headers).status_code == 200
        integrity(99980, 199960)
    print('STRESS_RESULT products=5000 skus=100000 source_links=10000 matches=200000 '
          'parallel_ai_writes=12 parallel_switches=16 mixed_reads_writes=16 sustained_writes=256 '
          'indexed_sku_reads=1000 CRUD=pass elapsed_seconds=' + str(round(time.monotonic()-started, 2)))
    engine.dispose()
