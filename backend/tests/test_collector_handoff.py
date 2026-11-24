import secrets
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.main import create_app
from app.selection.models import CollectionSubmission


@pytest.mark.parametrize(('initial_group', 'source_status'), [
    ('sourcing', 'pending'), ('ready', 'pending'), ('ready', 'rejected'),
])
def test_handoff_requires_ready_and_replays_same_request_after_uncertain_response(tmp_path, initial_group, source_status):
    settings = Settings(database_url=f"sqlite+pysqlite:///{(tmp_path / 'ops.db').as_posix()}",
        state_dir=tmp_path, admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40),
        local_schema=True, collector_origin='https://collector.test', collector_submit_token='synthetic-token',
        collector_enabled=True)
    app = create_app(settings)
    requests = []
    task_id = uuid4().hex
    accepted_request_id = None

    def collector(request):
        nonlocal accepted_request_id
        assert request.headers['authorization'] == 'Bearer synthetic-token'
        if request.method == 'POST':
            import json
            body = json.loads(request.content)
            requests.append(body)
            if len(requests) == 1:
                # The remote could have accepted the request before the connection failed.
                accepted_request_id = body['requestId']
                return httpx.Response(503)
            assert body['requestId'] == accepted_request_id
            return httpx.Response(200, json={'taskId': task_id, 'requestId': accepted_request_id,
                'status': 'queued', 'items': [{'productId': '1000000000000000001', 'status': 'queued'}]})
        assert request.url.path.endswith('/tasks/' + task_id)
        return httpx.Response(200, json={'taskId': task_id, 'requestId': accepted_request_id,
            'status': 'completed', 'items': [{'productId': '1000000000000000001', 'status': 'saved',
                                               'cloudProductId': 'manual:example'}]})

    app.state.collector_transport = httpx.MockTransport(collector)
    headers = {'Authorization': 'Bearer ' + settings.admin_token}
    with TestClient(app) as client:
        groups = {g['purpose']: g['groupId'] for g in client.get('/api/v1/groups', headers=headers).json()['groups']}
        candidate = client.post('/api/v1/candidates', headers=headers, json={
            'productId': '1000000000000000001', 'groupId': groups[initial_group], 'categoryPath': []}).json()
        candidate_id = candidate['candidateId']
        url = f'/api/v1/candidates/{candidate_id}/collection'
        assert requests == []
        if initial_group == 'sourcing':
            assert client.post(url, headers=headers).status_code == 409
            moved = client.patch(f'/api/v1/candidates/{candidate_id}/group', headers=headers,
                json={'groupId': groups['ready']})
            assert moved.status_code == 200 and moved.json()['sourceStatus'] == 'pending'
        if source_status == 'rejected':
            changed = client.patch(f'/api/v1/candidates/{candidate_id}/source', headers=headers,
                json={'status': 'rejected'})
            assert changed.status_code == 200 and changed.json()['groupId'] == groups['ready']
        assert requests == []  # Saving and moving must not start collection.
        assert client.post(url, headers=headers).status_code == 503
        response = client.post(url, headers=headers)
        assert response.status_code == 202 and response.json()['taskId'] == task_id
        assert client.post(url, headers=headers).json()['taskId'] == task_id
        assert len(requests) == 2
        status = client.get(url, headers=headers).json()
        assert status['state'] == 'completed' and status['itemStatus'] == 'saved'
        assert status['productLibraryId'] == 'manual:example'
        with app.state.database.sessions() as session:
            assert len(session.scalars(select(CollectionSubmission)).all()) == 1


def test_group_restricted_token_cannot_submit_another_groups_candidate(tmp_path):
    settings = Settings(database_url=f"sqlite+pysqlite:///{(tmp_path / 'ops.db').as_posix()}",
        state_dir=tmp_path, admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40),
        local_schema=True, collector_enabled=True, collector_origin='https://collector.test',
        collector_submit_token='synthetic-token')
    app = create_app(settings)
    admin = {'Authorization': 'Bearer ' + settings.admin_token}
    with TestClient(app) as client:
        groups = {g['purpose']: g['groupId'] for g in client.get('/api/v1/groups', headers=admin).json()['groups']}
        candidate = client.post('/api/v1/candidates', headers=admin, json={'productId': '123456789',
            'groupId': groups['sourcing'], 'categoryPath': []}).json()
        token = client.post('/api/v1/tokens', headers=admin, json={'name': '限定',
            'permissions': ['collection.submit'], 'groupIds': [groups['ready']]}).json()['token']
        result = client.post(f"/api/v1/candidates/{candidate['candidateId']}/collection",
                             headers={'Authorization': 'Bearer ' + token})
        assert result.status_code == 404
