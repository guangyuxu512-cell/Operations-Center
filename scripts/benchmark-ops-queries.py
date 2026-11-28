"""Isolated PostgreSQL HTTP benchmark; never connect to production."""
import asyncio
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from app.selection.models import READY_GROUP_ID, SOURCE_GROUP_ID

url = make_url(os.environ['OPS_TEST_POSTGRES_URL'])
if (os.environ.get('GITHUB_ACTIONS') != 'true' or url.get_backend_name() != 'postgresql'
        or url.host not in {'localhost', '127.0.0.1'} or url.database != 'ops_ci_selection'):
    raise SystemExit('Refusing anything other than the isolated local benchmark database')
schema = 'ops_perf_' + uuid4().hex
admin = create_engine(url)
with admin.begin() as con:
    con.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
url = url.update_query_dict({'options': '-csearch_path=' + schema})
engine = create_engine(url)

env = dict(os.environ, OPS_DATABASE_URL=url.render_as_string(hide_password=False), OPS_STATE_DIR='/tmp/ops-query-benchmark-state',
           OPS_ADMIN_TOKEN='isolated-only-not-a-real-token-000000000000000000', OPS_LOCAL_INIT_SCHEMA='0')
started = time.perf_counter()
subprocess.run([sys.executable, '-m', 'alembic', 'upgrade', 'head'], cwd=ROOT / 'backend', env=env, check=True)
with engine.begin() as con:
    con.execute(text('''INSERT INTO ops_candidates
      (id,platform,product_id,category_path,group_id,source_status,selection_context,selected_at,updated_at)
      SELECT md5('candidate-'||n)::uuid::text, 'douyin', (3800000000000000000::bigint+n)::text,
       '["厨房","餐具"]'::json, CASE WHEN n%2=0 THEN :source ELSE :ready END, 'pending',
       CASE WHEN n%20=0 THEN NULL ELSE json_build_object('period','7d','brand','unknown',
         'priceMode','range','actualDateRange',json_build_object('beginDate',
          to_char(date '2026-11-01'+(n%27)::int,'YYYY-MM-DD'),'endDate',
          to_char(date '2026-11-01'+(n%27)::int,'YYYY-MM-DD'))) END,
       1793462400+(n%2592000), 1793462400+(n%2592000) FROM generate_series(1,500000) n'''),
       {'source': SOURCE_GROUP_ID, 'ready': READY_GROUP_ID})
    con.execute(text('''INSERT INTO ops_selection_runs
      (id,submission_key,conditions,state,created_at,updated_at)
      VALUES ('00000000-0000-4000-8000-000000000001','00000000-0000-4000-8000-000000000002',
              '{}'::json,'succeeded',1793000000,1793000000)'''))
    # Historical candidates genuinely point to separate prior runs. This
    # exercises the old-data lookup instead of benchmarking only nulls.
    con.execute(text('''INSERT INTO ops_selection_runs
      (id,submission_key,conditions,state,created_at,updated_at)
      SELECT md5('legacy-run-'||n)::uuid::text, md5('legacy-key-'||n)::uuid::text,
        '{"platformShopId":"123","industryId":"7","categoryIds":["101"],"period":"7d"}'::json,
        'succeeded',1793000000,1793000000 FROM generate_series(0,999) n'''))
    con.execute(text('''INSERT INTO ops_selection_items
      (id,run_id,product_id,rank,rank_data,basic_state,created_at)
      SELECT md5('item-'||n)::uuid::text,
        CASE WHEN n%20=0 THEN md5('legacy-run-'||((n/20-1)/25))::uuid::text
             ELSE '00000000-0000-4000-8000-000000000001' END,
        (3800000000000000000::bigint+n)::text, n%200,
        json_build_object('product_info',json_build_object('id',(3800000000000000000::bigint+n)::text,
          'image_url','https://fixture.invalid/'||n||'.webp')), 'not_requested', 1793000000
      FROM generate_series(1,500000) n'''))
    con.execute(text('''INSERT INTO ops_selection_dispatches
      (id,run_id,device_id,local_shop_id,platform_shop_id,operation,request,state,result,created_at,updated_at)
      SELECT md5('legacy-dispatch-'||r)::uuid::text, md5('legacy-run-'||r)::uuid::text,
        '00000000-0000-4000-8000-000000000004', 'fixture-shop', '123', 'rank',
        json_build_object('page_no',1,'begin_date',to_char(date '2026-11-01'+(r%27),'YYYY/MM/DD'),
          'end_date',to_char(date '2026-11-01'+(r%27),'YYYY/MM/DD')),
        'processed', json_build_object('data',json_build_object('data_result',
          json_agg(json_build_object('product_info',json_build_object('id',
            (3800000000000000000::bigint+(r*25+k)*20)::text))))),1793000000,1793000000
      FROM generate_series(0,999) r CROSS JOIN generate_series(1,25) k GROUP BY r'''))
    # A large run also has many rank-page receipts. The paged result endpoint
    # must not deserialize their full bodies merely to determine the date.
    con.execute(text('''INSERT INTO ops_selection_dispatches
      (id,run_id,device_id,local_shop_id,platform_shop_id,operation,request,state,result,created_at,updated_at)
      SELECT md5('main-dispatch-'||n)::uuid::text, '00000000-0000-4000-8000-000000000001',
        '00000000-0000-4000-8000-000000000004', 'fixture-shop', '123', 'rank',
        json_build_object('page_no',n,'begin_date','2026/11/10','end_date','2026/11/16'),
        'processed',json_build_object('data',json_build_object('fixture_padding',repeat('x',2048))),
        1793000000,1793000000 FROM generate_series(1,5000) n'''))
    con.execute(text('''INSERT INTO ops_store_product_groups(id,name,name_key,created_at)
      VALUES ('00000000-0000-4000-8000-000000000003','模拟分组','模拟分组',1793000000)'''))
    con.execute(text('''INSERT INTO ops_store_products
      (platform_shop_id,product_id,state,name,visible,fetched_at,platform_data)
      SELECT CASE WHEN n<=300000 THEN 'bench-large' ELSE 'bench-'||(n%4)::text END,
        (3800000000000000000::bigint+n)::text,
        CASE n%3 WHEN 0 THEN 'on_sale' WHEN 1 THEN 'offline' ELSE 'draft' END,
        '模拟商品'||n::text, true, 1793000000,
        json_build_object('quality_score',n%101,'example',repeat('x',256))
      FROM generate_series(1,500000) n'''))
    con.execute(text('''INSERT INTO ops_store_product_assignments(platform_shop_id,product_id,group_id)
      SELECT platform_shop_id,product_id,'00000000-0000-4000-8000-000000000003'
      FROM ops_store_products WHERE mod(right(product_id,2)::int,2)=0'''))
with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as con:
    for table in ('ops_candidates','ops_selection_items','ops_store_products','ops_store_product_assignments'):
        con.exec_driver_sql('ANALYZE '+table)
    counts={t:con.exec_driver_sql('select count(*) from '+t).scalar_one() for t in
            ('ops_candidates','ops_selection_items','ops_store_products','ops_store_product_assignments')}
assert counts['ops_candidates']==counts['ops_selection_items']==counts['ops_store_products']==500000
print('FIXTURE_READY '+json.dumps({'counts':counts,'seconds':round(time.perf_counter()-started,2)}),flush=True)
server_env = dict(env, OPS_DATABASE_URL=url.update_query_dict(
    {'options': '-csearch_path=' + schema + ' -cstatement_timeout=15000'}).render_as_string(hide_password=False))
server = subprocess.Popen([sys.executable,'-m','uvicorn','app.main:app','--host','127.0.0.1',
                          '--port','18763','--no-access-log','--log-level','warning'],
                         cwd=ROOT/'backend',env=server_env,stdout=subprocess.DEVNULL)

def percentile(values, fraction):
    return round(sorted(values)[max(0,math.ceil(len(values)*fraction)-1)],1)

async def main():
    async with httpx.AsyncClient(base_url='http://127.0.0.1:18763',timeout=180,trust_env=False,
            headers={'Authorization':'Bearer '+env['OPS_ADMIN_TOKEN']}) as client:
        for _ in range(100):
            try:
                if (await client.get('/health')).status_code==200: break
            except httpx.TransportError: pass
            await asyncio.sleep(.1)
        else: raise RuntimeError('Server startup failed')
        cases = [
          ('candidate_default','/api/v1/candidates',{'limit':20},500000,8),
          ('candidate_group','/api/v1/candidates',{'limit':20,'groupId':SOURCE_GROUP_ID},250000,8),
          ('candidate_ranking_date','/api/v1/candidates',{'limit':20,'rankingDate':'2026-11-10'},None,3),
          ('candidate_group_ranking_date','/api/v1/candidates',{'limit':20,'rankingDate':'2026-11-10','groupId':SOURCE_GROUP_ID},None,3),
          ('candidate_deep_page','/api/v1/candidates',{'limit':20,'offset':299800},500000,3),
          ('store_default','/api/v1/store-products',{'platformShopId':'bench-large','limit':20,'includeData':'false'},300000,8),
          ('store_state','/api/v1/store-products',{'platformShopId':'bench-large','state':'on_sale','limit':20,'includeData':'false'},100000,8),
          ('store_group','/api/v1/store-products',{'platformShopId':'bench-large','groupId':'00000000-0000-4000-8000-000000000003','limit':20,'includeData':'false'},150000,8),
          ('store_deep_page','/api/v1/store-products',{'platformShopId':'bench-large','offset':299800,'limit':20,'includeData':'false'},300000,3),
          ('store_full_data','/api/v1/store-products',{'platformShopId':'bench-large','limit':20},300000,5),
          ('run_first_page','/api/v1/selection-runs/00000000-0000-4000-8000-000000000001',{'offset':0,'limit':20},475000,5),
          ('run_middle_page','/api/v1/selection-runs/00000000-0000-4000-8000-000000000001',{'offset':200000,'limit':20},475000,5),
          ('run_deep_page','/api/v1/selection-runs/00000000-0000-4000-8000-000000000001',{'offset':474980,'limit':20},475000,5),
        ]
        results={}
        async def measure(path,params,expected):
            start=time.perf_counter()
            response=await client.get(path,params=params)
            elapsed=round((time.perf_counter()-start)*1000,1)
            response.raise_for_status()
            body=response.json()
            total = body.get('itemsTotal') if path.startswith('/api/v1/selection-runs/') else body['total']
            if expected is not None: assert total==expected,(total,expected)
            assert len(body['items'])==20
            return elapsed,len(response.content),total
        for name,path,params,expected,n in cases:
            await measure(path,params,expected)
            samples=[await measure(path,params,expected) for _ in range(n)]
            elapsed=[x[0] for x in samples]
            results[name]={'n':n,'p50_ms':percentile(elapsed,.5),'p95_ms':percentile(elapsed,.95),
                           'max_ms':max(elapsed),'response_bytes':samples[0][1],'total':samples[0][2]}
            print('CASE '+name+' '+json.dumps(results[name]),flush=True)
        for name,path,params,expected in [cases[0][:4],cases[2][:4],cases[5][:4],cases[10][:4],cases[12][:4]]:
            start=time.perf_counter()
            samples=await asyncio.gather(*(measure(path,params,expected) for _ in range(5)))
            elapsed=[x[0] for x in samples]
            results[name+'_five_concurrent']={'n':5,'p50_ms':percentile(elapsed,.5),
              'p95_ms':percentile(elapsed,.95),'max_ms':max(elapsed),'wall_ms':round((time.perf_counter()-start)*1000,1)}
            print('CASE '+name+'_five_concurrent '+json.dumps(results[name+'_five_concurrent']),flush=True)
        # The paged API must not duplicate or skip rows, including tied ranks.
        path = '/api/v1/selection-runs/00000000-0000-4000-8000-000000000001'
        pages = await asyncio.gather(*(client.get(path, params={'offset': i * 200, 'limit': 200}) for i in range(5)))
        for response in pages:
            response.raise_for_status()
        ids = [item['productId'] for response in pages for item in response.json()['items']]
        assert len(ids) == len(set(ids)) == 1000
        with engine.connect() as con:
            expected_ids = list(con.scalars(text('''SELECT product_id FROM ops_selection_items
                WHERE run_id='00000000-0000-4000-8000-000000000001'
                ORDER BY rank ASC NULLS LAST, product_id LIMIT 1000''')))
        assert ids == expected_ids
        mixed = [cases[0], cases[2], cases[5], cases[10]] * 5
        start = time.perf_counter()
        samples = await asyncio.gather(*(measure(path, params, expected) for _,path,params,expected,_ in mixed))
        elapsed = [sample[0] for sample in samples]
        results['mixed_twenty_concurrent'] = {'n':20, 'p50_ms':percentile(elapsed,.5),
            'p95_ms':percentile(elapsed,.95), 'max_ms':max(elapsed),
            'wall_ms':round((time.perf_counter()-start)*1000,1)}
        print('CASE mixed_twenty_concurrent '+json.dumps(results['mixed_twenty_concurrent']),flush=True)
        _, date_path, date_params, date_total, _ = cases[2]
        start = time.perf_counter()
        samples = await asyncio.gather(*(measure(date_path, date_params, date_total) for _ in range(10)))
        elapsed = [sample[0] for sample in samples]
        results['candidate_date_ten_concurrent'] = {'n':10, 'p50_ms':percentile(elapsed,.5),
            'p95_ms':percentile(elapsed,.95), 'max_ms':max(elapsed),
            'wall_ms':round((time.perf_counter()-start)*1000,1)}
        print('CASE candidate_date_ten_concurrent '+json.dumps(results['candidate_date_ten_concurrent']),flush=True)
        return results

try:
    results=asyncio.run(main())
    report={'environment':'GitHub Actions PG16, synthetic data, warm cache, loopback HTTP',
      'counts':counts,'legacy_context_fraction':.05,'cases':results}
    (ROOT/'benchmark-results.json').write_text(json.dumps(report,ensure_ascii=False),encoding='utf8')
    print('FINAL_BENCHMARK '+json.dumps(report,ensure_ascii=False),flush=True)
finally:
    server.terminate()
    try: server.wait(timeout=10)
    except subprocess.TimeoutExpired: server.kill(); server.wait()
    engine.dispose()
    with admin.begin() as con: con.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
    admin.dispose()
