from dataclasses import replace
from uuid import uuid4

import httpx

from test_foundation import context


def _strategy(client, headers, *, enabled=True, name='测试策略'):
    response = client.post('/api/v1/strategies', headers=headers, json={
        'name': name, 'enabled': enabled,
        'conditions': {'industryId': '7', 'categoryIds': ['101'], 'period': '7d', 'rankFrom': 1, 'rankTo': 2},
    })
    assert response.status_code == 201
    return response.json()


def test_schedule_uses_scoped_center_service_and_checks_strategy(context):
    client, app, admin, settings = context
    strategy = _strategy(client, admin)
    sid = strategy['strategyId']
    assert client.get(f'/api/v1/strategies/{sid}/schedule', headers=admin).status_code == 503
    requests = []
    def center(req):
        requests.append((req.method, req.url.path, req.headers.get('X-Team-ID'), req.read()))
        return httpx.Response(200, json={'schedule': {'enabled': True}})
    team = str(uuid4())
    app.state.settings = replace(settings, central_schedule_enabled=True, center_origin='https://center.example.test',
                                 center_team_id=team, center_token='synthetic-center-credential')
    app.state.center_transport = httpx.MockTransport(center)
    assert client.get('/api/v1/capabilities', headers=admin).json()['centralSchedule'] is True
    body = {'enabled': True, 'kind': 'daily', 'local_time': '10:30', 'interval_hours': None}
    assert client.put(f'/api/v1/strategies/{sid}/schedule', headers=admin, json=body).status_code == 200
    assert requests[0][:3] == ('PUT', f'/api/v1/operations-selection-schedules/{sid}', team)
    assert b'"name":"' in requests[0][3]
    assert client.put(f'/api/v1/strategies/{sid}/schedule', headers=admin,
                      json={**body, 'local_time': '25:00'}).status_code == 422
    assert client.get(f'/api/v1/strategies/{uuid4()}/schedule', headers=admin).status_code == 404
    limited = client.post('/api/v1/tokens', headers=admin, json={'name': 'limited',
        'permissions': ['strategy.read']}).json()['token']
    assert client.get(f'/api/v1/strategies/{sid}/schedule',
        headers={'Authorization': f'Bearer {limited}'}).status_code == 403
    assert len(requests) == 1


def test_trigger_is_scoped_idempotent_and_never_starts_disabled_strategy(context):
    client, app, admin, settings = context
    app.state.settings = replace(settings, selection_enabled=True)
    strategy = _strategy(client, admin)
    sid = strategy['strategyId']
    key = str(uuid4())
    body = {'strategyId': sid, 'submissionKey': key}
    no_trigger = client.post('/api/v1/tokens', headers=admin, json={'name': 'reader',
        'permissions': ['selection.read']}).json()['token']
    assert client.post('/api/v1/internal/scheduled-selection', json=body,
        headers={'Authorization': f'Bearer {no_trigger}'}).status_code == 403
    trigger = client.post('/api/v1/tokens', headers=admin, json={'name': 'scheduler',
        'permissions': ['selection.schedule.trigger']}).json()['token']
    caller = {'Authorization': f'Bearer {trigger}'}
    first = client.post('/api/v1/internal/scheduled-selection', json=body, headers=caller)
    assert first.status_code == 202
    update = {'name': '测试策略', 'conditions': strategy['conditions'], 'enabled': False, 'expectedVersion': 1}
    assert client.put(f'/api/v1/strategies/{sid}', headers=admin, json=update).status_code == 200
    again = client.post('/api/v1/internal/scheduled-selection', json=body, headers=caller)
    assert again.status_code == 202 and again.json()['runId'] == first.json()['runId']
    assert client.post('/api/v1/internal/scheduled-selection', headers=caller,
        json={**body, 'submissionKey': str(uuid4())}).status_code == 409
    another = _strategy(client, admin, name='其他策略')
    assert client.post('/api/v1/internal/scheduled-selection', headers=caller,
        json={**body, 'strategyId': another['strategyId']}).status_code == 409
