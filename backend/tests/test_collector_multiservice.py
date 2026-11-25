"""Optional isolated test against the companion collector checkout; never uses real accounts."""
import asyncio
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.selection.collector_sync import sync_once


@pytest.mark.skipif(not os.environ.get('COLLECTOR_RELAY_TEST_ROOT'), reason='companion checkout not configured')
def test_operations_to_relay_two_workers_and_background_return(tmp_path):
    relay_root = Path(os.environ['COLLECTOR_RELAY_TEST_ROOT']) / 'remote-server'
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    admin, submit, worker = (secrets.token_urlsafe(40) for _ in range(3))
    env = {**os.environ, 'COLLECTOR_PORT':str(port), 'COLLECTOR_DB':str(tmp_path / 'relay.sqlite3'),
           'COLLECTOR_ADMIN_TOKEN':admin, 'COLLECTOR_SUBMIT_TOKEN':submit, 'COLLECTOR_WORKER_TOKEN':worker}
    process = subprocess.Popen([sys.executable, '-u', 'server.py'], cwd=relay_root, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    base=f'http://127.0.0.1:{port}/collector-api/v1'
    try:
        for _ in range(100):
            if process.poll() is not None:
                raise RuntimeError('isolated relay exited')
            try:
                if httpx.get(base+'/health', timeout=.2, trust_env=False).status_code==200:break
            except httpx.HTTPError:
                time.sleep(.05)
        else:
            raise RuntimeError('isolated relay did not start')
        headers=lambda token:{'Authorization':'Bearer '+token}
        dispatch=httpx.post(base+'/admin/dispatch-token/reveal',headers=headers(admin),timeout=5).json()['dispatchToken']
        group='aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        browsers=[]
        for index in range(2):
            identity=f'{index+1:032x}'
            profile=httpx.post(base+'/admin/browsers',headers=headers(admin),
                json={'workerId':identity,'name':f'窗口 {index+1}'},timeout=5).json()
            state={'instanceId':f'{index+10:032x}','state':'ready','groupId':group,'groupName':'采集组','reason':''}
            response=httpx.post(base+'/worker/sync',headers=headers(profile['workerToken']),
                json={'workerId':identity,'workerStatus':state,'reports':[]},timeout=5)
            assert response.status_code==200
            browsers.append((identity,profile,state))

        settings=Settings(database_url=f"sqlite+pysqlite:///{(tmp_path / 'ops.sqlite3').as_posix()}",
            state_dir=tmp_path, admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40),
            local_schema=True, collector_enabled=True, collector_origin='https://collector.test',
            collector_dispatch_token=dispatch)
        app=create_app(settings)

        def forward(request):
            url=base+request.url.path.removeprefix('/collector-api/v1')
            with httpx.Client(trust_env=False,timeout=5) as client:
                response=client.request(request.method,url,headers=dict(request.headers),content=request.content)
            return httpx.Response(response.status_code,content=response.content,headers=response.headers)

        app.state.collector_transport=httpx.MockTransport(forward)
        ops_headers=headers(settings.admin_token)
        with TestClient(app) as client:
            candidate_group=client.get('/api/v1/groups',headers=ops_headers).json()['groups'][0]['groupId']
            candidate=client.post('/api/v1/candidates',headers=ops_headers,json={
                'productId':'3839700432112975915','groupId':candidate_group}).json()
            path=f"/api/v1/candidates/{candidate['candidateId']}/collection"
            response=client.post(path,headers=ops_headers)
            assert response.status_code==202
            task_id=response.json()['taskId']
            claims=[]
            for identity,profile,state in browsers:
                claim=httpx.post(base+'/worker/sync',headers=headers(profile['workerToken']),
                    json={'workerId':identity,'workerStatus':state,'reports':[]},timeout=5).json()['task']
                if claim:claims.append((identity,profile,state,claim))
            assert len(claims)==1 and claims[0][3]['taskId']==task_id
            identity,profile,state,claim=claims[0]
            assert claim['groupId']==group
            report={'taskId':task_id,'items':[{'productId':claim['items'][0]['productId'],
                'status':'saved','message':'隔离测试已入库','cloudProductId':'manual:12345678'}]}
            assert httpx.post(base+'/worker/sync',headers=headers(profile['workerToken']),
                json={'workerId':identity,'workerStatus':state,'reports':[report]},timeout=5).status_code==200
            asyncio.run(sync_once(app,stale_seconds=0))
            with app.state.database.session() as session:
                from app.selection.models import CollectionSubmission
                from sqlalchemy import select
                saved=session.scalar(select(CollectionSubmission))
                assert saved.state=='completed' and saved.product_library_id=='manual:12345678'
                assert saved.browser_id==profile['browserId'] and saved.message=='隔离测试已入库'
    finally:
        process.terminate()
        try:process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill();process.wait(timeout=5)
