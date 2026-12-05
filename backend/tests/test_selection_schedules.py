from dataclasses import replace
from uuid import uuid4

import httpx

from test_foundation import context


def _strategy(client, headers, *, enabled=True, name='测试策略', target_group_id=None):
    response = client.post('/api/v1/strategies', headers=headers, json={
        'name': name, 'enabled': enabled, 'targetGroupId': target_group_id,
        'conditions': {'platformShopId': '123', 'industryId': '7', 'categoryIds': ['101'], 'period': '7d', 'rankFrom': 1, 'rankTo': 2},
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
    legacy = client.post('/api/v1/strategies', headers=admin, json={'name': '旧策略', 'enabled': True,
        'conditions': {'industryId': '7', 'categoryIds': ['101'], 'period': '7d'}}).json()
    assert client.put(f"/api/v1/strategies/{legacy['strategyId']}/schedule", headers=admin, json=body).status_code == 409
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


def test_shop_catalog_and_selected_categories_use_existing_permissions(context):
    from datetime import UTC, datetime
    from sqlalchemy import select
    from app.selection.models import SelectionDispatch
    client, app, admin, settings = context
    device = str(uuid4())
    def center(request):
        if request.url.path == '/api/v1/devices':
            return httpx.Response(200, json={'items': [{'device_id': device, 'enabled': True,
                'worker_runtime': {'worker_version': '0.5.10', 'connection_status': 'online',
                                   'last_seen_at': datetime.now(UTC).isoformat()}}], 'total': 1})
        if request.url.path.endswith('/skill-capabilities'):
            return httpx.Response(200, json=[{'skill_id': 'douyin.compass_selection', 'runtime': 'python',
                                             'classification': 'business'}])
        return httpx.Response(200, json={'available': True, 'shops': [
            {'local_shop_id': 'a', 'platform_shop_id': '11', 'shop_name': 'A', 'platform': 'douyin',
             'session_status': 'valid', 'compass_session_verified': True},
            {'local_shop_id': 'b', 'platform_shop_id': '22', 'shop_name': 'B', 'platform': 'douyin',
             'session_status': 'valid', 'compass_session_verified': False},
        ]})
    app.state.settings = replace(settings, selection_enabled=True, center_origin='https://center.example.test',
                                 center_token='synthetic-center-credential')
    app.state.center_transport = httpx.MockTransport(center)
    assert client.get('/api/v1/selection-shops').status_code == 401
    shops = client.get('/api/v1/selection-shops', headers=admin).json()['shops']
    assert [(item['platformShopId'], item['available']) for item in shops] == [('11', True), ('22', False)]
    assert client.post('/api/v1/selection-categories', headers=admin, json={'platformShopId': '22'}).status_code == 409
    response = client.post('/api/v1/selection-categories', headers=admin, json={'platformShopId': '11'})
    assert response.status_code == 202
    with app.state.database.sessions() as session:
        row = session.get(SelectionDispatch, response.json()['queryId'])
        assert row.platform_shop_id == '11'


def test_delete_strategy_stops_schedule_preserves_run_and_releases_group(context):
    from sqlalchemy import select

    from app.selection.models import SelectionItem, SelectionRun, SelectionSchedule, Strategy
    from app.selection.schedules import trigger_once

    from app.selection.models import READY_GROUP_ID

    client, app, admin, settings = context
    app.state.settings = replace(settings, selection_enabled=True, local_schedule_enabled=True)
    group = client.post('/api/v1/groups', headers=admin, json={'name': '策略目标'}).json()['groupId']
    strategy = _strategy(client, admin, target_group_id=group)
    sid = strategy['strategyId']
    path = f'/api/v1/strategies/{sid}'
    assert client.delete(f'/api/v1/groups/{group}', headers=admin).status_code == 409
    schedule = {'enabled': True, 'kind': 'hourly', 'interval_hours': 1}
    assert client.put(f'{path}/schedule', headers=admin, json=schedule).status_code == 200

    run = client.post(f'{path}/runs', headers=admin, json={
        'submissionKey': str(uuid4()), 'expectedVersion': strategy['version'],
    })
    assert run.status_code == 202
    run_id = run.json()['runId']
    with app.state.database.sessions.begin() as db:
        db.get(SelectionRun, run_id).state = 'succeeded'
        db.add(SelectionItem(id=str(uuid4()), run_id=run_id, product_id='12345678', rank=1,
            rank_data={}, basic_state='not_requested', created_at=1))

    reader = client.post('/api/v1/tokens', headers=admin, json={
        'name': 'read', 'permissions': ['strategy.read'],
    }).json()['token']
    assert client.delete(path, headers={'Authorization': 'Bearer ' + reader}).status_code == 403
    outside_group = client.post('/api/v1/tokens', headers=admin, json={
        'name': '其他组管理策略', 'permissions': ['strategy.write'], 'groupIds': [READY_GROUP_ID],
    }).json()['token']
    assert client.delete(path, headers={'Authorization': 'Bearer ' + outside_group}).status_code == 404
    assert client.delete(path, headers=admin).status_code == 204
    assert client.delete(path, headers=admin).status_code == 404
    assert client.get('/api/v1/strategies', headers=admin).json()['items'] == []
    assert client.put(path, headers=admin, json={'name': strategy['name'],
        'conditions': strategy['conditions'], 'enabled': True, 'expectedVersion': strategy['version']}).status_code == 404
    assert client.put(f'{path}/schedule', headers=admin, json=schedule).status_code == 404
    assert client.post(f'{path}/runs', headers=admin, json={
        'submissionKey': str(uuid4()), 'expectedVersion': strategy['version'],
    }).status_code == 404

    with app.state.database.sessions() as db:
        deleted = db.get(Strategy, sid)
        assert deleted.deleted_at and not deleted.enabled and deleted.target_group_id is None
        saved_schedule = db.scalar(select(SelectionSchedule).where(SelectionSchedule.strategy_id == sid))
        assert not saved_schedule.enabled and saved_schedule.next_run_at is None
        assert trigger_once(db, app.state.settings, now=2_000_000_000) is False

    assert client.delete(f'/api/v1/groups/{group}', headers=admin).status_code == 204
    assert client.get('/api/v1/candidates', headers=admin, params={'groupId': group}).status_code == 404
    saved_run = client.get(f'/api/v1/selection-runs/{run_id}', headers=admin)
    assert saved_run.status_code == 200
    assert saved_run.json()['targetGroupId'] == group
    assert saved_run.json()['items'][0]['productId'] == '12345678'
    assert client.get('/api/v1/selection-runs', headers=admin).json()['items'][0]['strategyName'] == strategy['name']
    assert _strategy(client, admin, name=strategy['name'])['strategyId'] != sid
