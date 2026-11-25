import asyncio
import secrets
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.main import create_app
from app.selection.collector_sync import sync_once
from app.selection.models import CollectionSubmission


def test_ai_dispatch_and_background_result_sync(tmp_path):
    settings = Settings(database_url=f"sqlite+pysqlite:///{(tmp_path / 'ops.db').as_posix()}",
        state_dir=tmp_path, admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40),
        local_schema=True, collector_enabled=True, collector_origin='https://collector.test',
        collector_submit_token='legacy-secret', collector_dispatch_token='dispatch-secret')
    app = create_app(settings)
    requests, task_id, browser_id = [], uuid4().hex, uuid4().hex
    product_id = '3839700432112975915'
    library_group = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
    task = {}

    def relay(request):
        assert request.headers['authorization'] == 'Bearer dispatch-secret'
        if request.url.path.endswith('/dispatch/workers'):
            return httpx.Response(200, json={'items':[{'browserId':browser_id, 'name':'窗口 1',
                'online':True, 'state':'ready', 'groupId':library_group, 'groupName':'采集组'}]})
        if request.method == 'POST':
            import json
            body = json.loads(request.content)
            requests.append(body)
            task.update({'taskId':task_id, 'requestId':body['requestId'], 'status':'queued',
                         'groupId':library_group, 'items':[{'productId':product_id, 'status':'queued'}]})
            return httpx.Response(202, json=task)
        assert request.url.path.endswith('/dispatch/tasks/' + task_id)
        return httpx.Response(200, json={**task, 'status':'completed', 'browserId':browser_id,
            'browserName':'窗口 1', 'updatedAt':100,
            'items':[{'productId':product_id, 'status':'saved', 'message':'已入库', 'cloudProductId':'manual:12345678'}]})

    app.state.collector_transport = httpx.MockTransport(relay)
    headers = {'Authorization':'Bearer ' + settings.admin_token}
    with TestClient(app) as client:
        assert client.get('/api/v1/capabilities', headers=headers).json()['collectorMultiWindow'] is True
        assert client.get('/api/v1/collection/windows', headers=headers).json()['items'][0]['browserId'] == browser_id
        group_id = client.get('/api/v1/groups', headers=headers).json()['groups'][0]['groupId']
        candidate = client.post('/api/v1/candidates', headers=headers,
            json={'productId':product_id, 'groupId':group_id}).json()
        url = f"/api/v1/candidates/{candidate['candidateId']}/collection"
        response = client.post(url, headers=headers, json={'browserId':browser_id, 'groupId':library_group})
        assert response.status_code == 202
        assert response.json()['taskId'] == task_id
        assert requests[0]['browserId'] == browser_id and requests[0]['groupId'] == library_group
        assert client.post(url, headers=headers, json={'browserId':uuid4().hex}).status_code == 409

        # No AI/UI status request is needed: the background pass updates the candidate record.
        asyncio.run(sync_once(app, stale_seconds=0))
        listing = client.get('/api/v1/candidates?today=false', headers=headers).json()['items']
        result = next(item['collection'] for item in listing if item['candidateId'] == candidate['candidateId'])
        assert (result['state'],result['itemStatus'],result['browserName']) == ('completed','saved','窗口 1')
        assert result['message'] == '已入库' and result['productLibraryId'] == 'manual:12345678'
        with app.state.database.sessions() as session:
            assert session.scalar(select(CollectionSubmission)).relay_mode == 'dispatch'


def test_explicit_group_can_resolve_a_definite_routing_rejection(tmp_path):
    settings = Settings(database_url=f"sqlite+pysqlite:///{(tmp_path / 'ops.db').as_posix()}",
        state_dir=tmp_path, admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40),
        local_schema=True, collector_enabled=True, collector_origin='https://collector.test',
        collector_dispatch_token='dispatch-secret')
    app=create_app(settings)
    group='aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
    calls=[]

    def relay(request):
        import json
        body=json.loads(request.content);calls.append(body)
        if 'groupId' not in body:return httpx.Response(409, json={'error':'group required'})
        return httpx.Response(202, json={'taskId':uuid4().hex,'requestId':body['requestId'],
            'status':'queued','items':[{'productId':'123456789','status':'queued'}]})

    app.state.collector_transport=httpx.MockTransport(relay)
    headers={'Authorization':'Bearer '+settings.admin_token}
    with TestClient(app) as client:
        candidate_group=client.get('/api/v1/groups',headers=headers).json()['groups'][0]['groupId']
        candidate=client.post('/api/v1/candidates',headers=headers,json={'productId':'123456789','groupId':candidate_group}).json()
        url=f"/api/v1/candidates/{candidate['candidateId']}/collection"
        assert client.post(url,headers=headers).status_code == 409
        assert client.post(url,headers=headers,json={'groupId':group}).status_code == 202
        assert calls[0]['requestId']==calls[1]['requestId']
