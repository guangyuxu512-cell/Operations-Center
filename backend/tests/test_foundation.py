import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, text

from app.config import Settings
from app.main import create_app
from app.selection.models import Candidate, CollectionSubmission, SelectionBasicItem, SelectionBasicRequest, SelectionDispatch, SelectionItem, SelectionRun


@pytest.fixture
def context(tmp_path):
    admin = secrets.token_urlsafe(40)
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'operations.db').as_posix()}",
        state_dir=tmp_path,
        admin_token=admin,
        recovery_key=secrets.token_urlsafe(40),
        local_schema=True,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        yield client, app, {"Authorization": f"Bearer {admin}"}, settings


def groups(client, headers):
    response = client.get("/api/v1/groups", headers=headers)
    assert response.status_code == 200
    return {item["purpose"]: item["groupId"] for item in response.json()["groups"]}


def test_token_is_recoverable_scoped_and_revocable(context):
    client, _app, admin, _settings = context
    ids = groups(client, admin)
    created = client.post("/api/v1/tokens", headers=admin, json={
        "name": "AI", "permissions": ["group.read", "candidate.read"],
        "groupIds": [ids["sourcing"]], "recoverable": True,
    })
    assert created.status_code == 201
    token, record = created.json()["token"], created.json()["record"]
    assert created.headers["cache-control"] == "no-store"
    assert client.post(f"/api/v1/tokens/{record['id']}/reveal", headers=admin).json()["token"] == token
    scoped = {"Authorization": f"Bearer {token}"}
    assert list(groups(client, scoped)) == ["sourcing"]
    assert client.post("/api/v1/groups", headers=scoped, json={"name": "新分组"}).status_code == 403
    assert client.get("/api/v1/strategies", headers=scoped).status_code == 403
    assert client.delete(f"/api/v1/tokens/{record['id']}", headers=admin).status_code == 204
    assert client.get("/api/v1/groups", headers=scoped).status_code == 401


def test_candidate_group_and_source_decisions_are_independent(context):
    client, _app, headers, _settings = context
    ids = groups(client, headers)
    body = {"productId": "1000000000000000001", "categoryPath": ["家居日用", "厨房工具"],
            "groupId": ids["sourcing"]}
    assert client.post("/api/v1/candidates", headers=headers, json={**body, "productId": 123}).status_code == 422
    response = client.post("/api/v1/candidates", headers=headers, json=body)
    assert response.status_code == 201
    candidate = response.json()
    candidate_id = candidate["candidateId"]
    assert candidate["productId"] == body["productId"]
    assert client.post("/api/v1/candidates", headers=headers, json=body).status_code == 409
    moved = client.patch(f"/api/v1/candidates/{candidate_id}/group", headers=headers,
                         json={"groupId": ids["ready"]})
    assert moved.status_code == 200 and moved.json()["sourceStatus"] == "pending"
    direct = client.post("/api/v1/candidates", headers=headers,
                         json={**body, "productId": "1000000000000000002", "groupId": ids["ready"]})
    assert direct.status_code == 201 and direct.json()["sourceStatus"] == "pending"
    rejected = client.patch(f"/api/v1/candidates/{candidate_id}/source", headers=headers,
                            json={"status": "rejected"})
    assert rejected.status_code == 200 and rejected.json()["groupId"] == ids["ready"]
    assert client.patch(f"/api/v1/candidates/{candidate_id}/source", headers=headers,
                        json={"status": "approved"}).status_code == 422
    assert client.patch(f"/api/v1/candidates/{candidate_id}/source", headers=headers,
                        json={"status": "approved", "reference": "supplier-item-1"}).status_code == 200
    moved = client.patch(f"/api/v1/candidates/{candidate_id}/group", headers=headers,
                         json={"groupId": ids["sourcing"]})
    assert moved.status_code == 200 and moved.json()["sourceStatus"] == "approved"
    assert client.delete(f"/api/v1/groups/{ids['ready']}", headers=headers).status_code == 409


def test_scoped_token_can_create_only_in_authorized_group(context):
    client, _app, admin, _settings = context
    ids = groups(client, admin)
    token = client.post('/api/v1/tokens', headers=admin, json={
        'name': '待采集写入', 'permissions': ['candidate.write'], 'groupIds': [ids['ready']],
    }).json()['token']
    scoped = {'Authorization': 'Bearer ' + token}
    ready = client.post('/api/v1/candidates', headers=scoped, json={
        'productId': '987654321', 'groupId': ids['ready'],
    })
    assert ready.status_code == 201 and ready.json()['sourceStatus'] == 'pending'
    other = client.post('/api/v1/candidates', headers=scoped, json={
        'productId': '987654322', 'groupId': ids['sourcing'],
    })
    assert other.status_code == 404


def test_group_scope_is_enforced_on_reads_and_moves(context):
    client, _app, admin, _settings = context
    ids = groups(client, admin)
    candidate = client.post("/api/v1/candidates", headers=admin, json={
        "productId": "12345", "categoryPath": ["家居"], "groupId": ids["sourcing"]
    }).json()
    token = client.post("/api/v1/tokens", headers=admin, json={
        "name": "只读待采集", "permissions": ["group.read", "candidate.read", "candidate.move"],
        "groupIds": [ids["ready"]],
    }).json()["token"]
    scoped = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/v1/candidates", headers=scoped).json()["items"] == []
    assert client.get(f"/api/v1/candidates/{candidate['candidateId']}", headers=scoped).status_code == 404
    assert client.patch(f"/api/v1/candidates/{candidate['candidateId']}/group", headers=scoped,
                        json={"groupId": ids["ready"]}).status_code == 404


def test_candidates_filter_by_beijing_selected_date_before_pagination(context):
    client, app, admin, _settings = context
    ids = groups(client, admin)
    zone = ZoneInfo('Asia/Shanghai')
    cases = [
        ('10001', 'sourcing', datetime(2026, 11, 23, 23, 59, 59, tzinfo=zone)),
        ('10002', 'sourcing', datetime(2026, 11, 24, 0, 0, 0, tzinfo=zone)),
        ('10003', 'sourcing', datetime(2026, 11, 24, 23, 59, 59, tzinfo=zone)),
        ('10004', 'ready', datetime(2026, 11, 24, 12, 0, 0, tzinfo=zone)),
        ('10005', 'sourcing', datetime(2026, 11, 25, 0, 0, 0, tzinfo=zone)),
    ]
    for product_id, group, selected_at in cases:
        created = client.post('/api/v1/candidates', headers=admin,
            json={'productId': product_id, 'groupId': ids[group]}).json()
        with app.state.database.sessions.begin() as session:
            session.get(Candidate, created['candidateId']).selected_at = int(selected_at.timestamp())

    params = {'selectedDate':'2026-11-24', 'groupId':ids['sourcing'], 'limit':1, 'offset':0}
    first = client.get('/api/v1/candidates', headers=admin, params=params).json()
    second = client.get('/api/v1/candidates', headers=admin, params={**params, 'offset':1}).json()
    assert first['total'] == second['total'] == 2
    assert [item['productId'] for item in first['items']] == ['10003']
    assert [item['productId'] for item in second['items']] == ['10002']
    assert client.get('/api/v1/candidates', headers=admin, params={'today':'false'}).json()['total'] == 5
    assert client.get('/api/v1/candidates', headers=admin,
        params={'today':'true', 'selectedDate':'2026-11-24'}).json()['total'] == 3

    token = client.post('/api/v1/tokens', headers=admin, json={
        'name':'限定分组', 'permissions':['candidate.read'], 'groupIds':[ids['ready']],
    }).json()['token']
    scoped = {'Authorization':'Bearer ' + token}
    visible = client.get('/api/v1/candidates', headers=scoped, params={'selectedDate':'2026-11-24'}).json()
    assert visible['total'] == 1 and visible['items'][0]['productId'] == '10004'
    assert client.get('/api/v1/candidates', headers=admin, params={'selectedDate':'2026-11-31'}).status_code == 422
    assert client.get('/api/v1/candidates', headers=admin, params={'selectedDate':'9999-12-31'}).status_code == 422


def test_candidate_overview_reuses_existing_rank_and_basic_results(context):
    client, app, admin, _settings = context
    group_id = groups(client, admin)['sourcing']
    candidate = client.post('/api/v1/candidates', headers=admin,
        json={'productId': '12345', 'categoryPath': ['厨房'], 'groupId': group_id}).json()
    missing = client.post('/api/v1/candidates', headers=admin,
        json={'productId': '67890', 'groupId': group_id}).json()
    now = int(time.time())
    run_id, request_id = str(uuid4()), str(uuid4())
    with app.state.database.sessions.begin() as session:
        session.add(SelectionRun(id=run_id, submission_key=str(uuid4()), conditions={}, state='succeeded',
                                 created_at=now-100, updated_at=now-100))
        session.flush()
        session.add(SelectionItem(id=str(uuid4()), run_id=run_id, product_id='12345', rank=1,
            rank_data={'product_info': {'image_url': 'https://example.test/product.png', 'name': 'private-extra'}},
            category_path=['厨房'], basic_state='not_requested', created_at=now-90))
        session.add(SelectionBasicRequest(id=request_id, request_key=str(uuid4()), run_id=run_id,
                                          state='running', created_at=now-10, updated_at=now-10))
        session.flush()
        session.add(SelectionBasicItem(id=str(uuid4()), request_id=request_id, product_id='12345',
                                       state='pending', created_at=now-10, updated_at=now-10))

    items = {item['productId']: item for item in client.get('/api/v1/candidates', headers=admin).json()['items']}
    assert items['12345']['imageUrl'] == 'https://example.test/product.png'
    assert items['12345']['basicState'] == 'pending' and items['12345']['basicData'] is None
    assert items['67890']['imageUrl'] is None and items['67890']['basicState'] == 'not_requested'
    assert 'private-extra' not in str(items)
    with app.state.database.sessions.begin() as session:
        item = session.scalar(select(SelectionBasicItem).where(SelectionBasicItem.request_id == request_id))
        item.state = 'success'
        item.data = {'first_on_shelf_time': '2026-01-01',
                     'bad_comment_rate': {'value': {'value': 0.001, 'unit': 4}}, 'cid_info': ['private-extra']}
        item.updated_at = now
    details = client.get(f"/api/v1/candidates/{candidate['candidateId']}", headers=admin).json()
    assert details['basicState'] == 'success'
    assert details['basicData'] == {'first_on_shelf_time': '2026-01-01',
                                    'bad_comment_rate': {'value': {'value': 0.001, 'unit': 4}}}
    assert client.get(f"/api/v1/candidates/{missing['candidateId']}", headers=admin).json()['basicData'] is None

    token = client.post('/api/v1/tokens', headers=admin, json={
        'name': '只读其他组', 'permissions': ['candidate.read'], 'groupIds': [groups(client, admin)['ready']],
    }).json()['token']
    scoped = {'Authorization': f'Bearer {token}'}
    assert client.get('/api/v1/candidates', headers=scoped).json()['items'] == []
    assert client.get(f"/api/v1/candidates/{candidate['candidateId']}", headers=scoped).status_code == 404


def add_rank_result(session, product_id, timestamp, *, period='7d', brand='unknown', price_mode='custom'):
    run_id = str(uuid4())
    conditions = {'platformShopId': '123', 'industryId': '7', 'categoryIds': ['101'],
                  'period': period, 'brand': brand, 'priceMode': price_mode}
    if price_mode == 'custom':
        conditions.update({'priceAbove': '40', 'priceBelow': '60'})
    session.add(SelectionRun(id=run_id, submission_key=str(uuid4()), conditions=conditions, state='succeeded',
                             created_at=timestamp-10, updated_at=timestamp))
    session.flush()
    session.add(SelectionItem(id=str(uuid4()), run_id=run_id, product_id=product_id, rank=1,
        rank_data={'product_info': {'id': product_id, 'price_bin': 'different-product-price'}},
        basic_state='not_requested', created_at=timestamp))
    session.add(SelectionDispatch(id=str(uuid4()), run_id=run_id, device_id=str(uuid4()), local_shop_id='local',
        platform_shop_id='123', operation='rank', state='processed', created_at=timestamp-2, updated_at=timestamp,
        request={'page_no': 1, 'begin_date': '2026/11/17 00:00:00', 'end_date': '2026/11/23 00:00:00'},
        result={'data': {'data_result': [{'product_info': {'id': product_id}}]}}))
    return run_id


def test_candidate_freezes_real_selection_filters_and_actual_dates(context):
    client, app, admin, _settings = context
    group_id = groups(client, admin)['sourcing']
    now = int(time.time())
    with app.state.database.sessions.begin() as session:
        first_run = add_rank_result(session, '12345', now-30)
        session.add(SelectionDispatch(id=str(uuid4()), run_id=first_run, device_id=str(uuid4()), local_shop_id='local',
            platform_shop_id='123', operation='rank', state='processed', created_at=now-35, updated_at=now-34,
            request={'page_no':1, 'begin_date':'2026/11/18 00:00:00', 'end_date':'2026/11/24 00:00:00'},
            result={'data': {'data_result': []}}))
    created = client.post('/api/v1/candidates', headers=admin, json={
        'productId': '12345', 'groupId': group_id, 'selectionRunId': first_run})
    assert created.status_code == 201
    candidate = created.json()
    expected = {'selectionRunId': first_run, 'period': '7d', 'brand': 'unknown', 'priceMode': 'custom',
        'priceAbove': '40', 'priceBelow': '60', 'source': 'selected',
        'actualDateRange': {'beginDate':'2026/11/17 00:00:00', 'endDate':'2026/11/23 00:00:00'}}
    assert candidate['selectionContext'] == expected
    with app.state.database.sessions.begin() as session:
        add_rank_result(session, '12345', now+10, period='1d', brand='all', price_mode='all')
    assert client.get('/api/v1/candidates', headers=admin).json()['items'][0]['selectionContext'] == expected
    wrong = client.post('/api/v1/candidates', headers=admin, json={
        'productId': '67890', 'groupId': group_id, 'selectionRunId': first_run})
    assert wrong.status_code == 422

    token = client.post('/api/v1/tokens', headers=admin, json={
        'name':'无选品读取权限', 'permissions':['candidate.write']}).json()['token']
    forbidden = client.post('/api/v1/candidates', headers={'Authorization':'Bearer '+token}, json={
        'productId':'12345', 'groupId':group_id, 'selectionRunId':first_run})
    assert forbidden.status_code == 403


def test_historical_context_requires_a_single_prior_match_and_can_be_confirmed(context):
    client, app, admin, _settings = context
    group_id = groups(client, admin)['sourcing']
    now = int(time.time())
    with app.state.database.sessions.begin() as session:
        unique_run = add_rank_result(session, '11111', now-40)
        add_rank_result(session, '22222', now-35)
        second_run = add_rank_result(session, '22222', now-30, period='1d', brand='all', price_mode='all')
    unique = client.post('/api/v1/candidates', headers=admin, json={'productId':'11111', 'groupId':group_id}).json()
    ambiguous = client.post('/api/v1/candidates', headers=admin, json={'productId':'22222', 'groupId':group_id}).json()
    assert unique['selectionContext']['source'] == 'historical_match'
    assert unique['selectionContext']['selectionRunId'] == unique_run
    assert ambiguous['selectionContext'] is None
    confirmed = client.patch(f"/api/v1/candidates/{ambiguous['candidateId']}/selection", headers=admin,
                             json={'selectionRunId':second_run})
    assert confirmed.status_code == 200 and confirmed.json()['selectionContext']['source'] == 'selected'
    assert confirmed.json()['selectionContext']['period'] == '1d'


def test_candidates_filter_by_actual_ranking_range_before_pagination(context):
    client, app, admin, _settings = context
    ids = groups(client, admin)
    now = int(datetime(2026, 11, 24, 12, 0, tzinfo=ZoneInfo('Asia/Shanghai')).timestamp())
    with app.state.database.sessions.begin() as session:
        legacy_run = add_rank_result(session, '60006', now-40)
        add_rank_result(session, '60007', now-40)
        add_rank_result(session, '60007', now-30)  # Ambiguous history is not inferred.
        # Many pages in the same run must not duplicate its historical match.
        for page in range(2, 12):
            session.add(SelectionDispatch(id=str(uuid4()), run_id=legacy_run, device_id=str(uuid4()),
                local_shop_id='local', platform_shop_id='123', operation='rank', state='processed',
                request={'page_no':page, 'begin_date':'2026/11/17 00:00:00', 'end_date':'2026/11/23 00:00:00'},
                result={'data':{'data_result':[{'product_info':{'id':'60006'}}]}}, created_at=now-42, updated_at=now-40))

    cases = [
        ('60001', 'sourcing', ('2026/11/23 00:00:00', '2026/11/23 00:00:00')),
        ('60002', 'sourcing', ('2026/11/17 00:00:00', '2026/11/23 00:00:00')),
        ('60003', 'sourcing', ('2026-11-24 00:00:00', '2026-11-24 00:00:00')),
        ('60004', 'sourcing', None),
        ('60005', 'ready', ('2026/11/23 00:00:00', '2026/11/23 00:00:00')),
        ('60006', 'sourcing', None),  # One historical match, 17th through 23rd.
        ('60007', 'sourcing', None),
        ('60008', 'sourcing', (None, None)),
    ]
    for product_id, group, actual in cases:
        created = client.post('/api/v1/candidates', headers=admin,
            json={'productId':product_id, 'groupId':ids[group]}).json()
        with app.state.database.sessions.begin() as session:
            row = session.get(Candidate, created['candidateId'])
            row.selected_at = int(datetime(2026, 11, 25, 12, 0, tzinfo=ZoneInfo('Asia/Shanghai')).timestamp())
            if product_id in ('60006', '60007'):
                row.selected_at = int(datetime(2026, 11, 26, 12, 0, tzinfo=ZoneInfo('Asia/Shanghai')).timestamp())
            if actual is not None:
                row.selection_context = {'actualDateRange': {'beginDate':actual[0], 'endDate':actual[1]}}

    all_items = client.get('/api/v1/candidates', headers=admin, params={'today':'false'}).json()
    assert all_items['total'] == 8
    params = {'rankingDate':'2026-11-23', 'groupId':ids['sourcing'], 'limit':1}
    pages = [client.get('/api/v1/candidates', headers=admin, params={**params, 'offset':offset}).json()
             for offset in range(3)]
    assert all(page['total'] == 3 for page in pages)
    assert {page['items'][0]['productId'] for page in pages} == {'60001', '60002', '60006'}
    interval = client.get('/api/v1/candidates', headers=admin, params={'rankingDate':'2026-11-17'}).json()
    assert {item['productId'] for item in interval['items']} == {'60002', '60006'}
    next_day = client.get('/api/v1/candidates', headers=admin, params={'rankingDate':'2026-11-24'}).json()
    assert [item['productId'] for item in next_day['items']] == ['60003']
    combined = client.get('/api/v1/candidates', headers=admin,
        params={'rankingDate':'2026-11-23', 'selectedDate':'2026-11-25'}).json()
    assert {item['productId'] for item in combined['items']} == {'60001', '60002', '60005'}
    token = client.post('/api/v1/tokens', headers=admin, json={
        'name':'限定分组榜单', 'permissions':['candidate.read'], 'groupIds':[ids['ready']],
    }).json()['token']
    scoped = client.get('/api/v1/candidates', headers={'Authorization':'Bearer '+token},
                        params={'rankingDate':'2026-11-23'}).json()
    assert scoped['total'] == 1 and scoped['items'][0]['productId'] == '60005'
    assert client.get('/api/v1/candidates', headers=admin, params={'rankingDate':'2026-11-31'}).status_code == 422


def test_candidate_collection_summary_respects_collection_read_permission(context):
    client, app, admin, _settings = context
    group_id = groups(client, admin)['sourcing']
    candidate = client.post('/api/v1/candidates', headers=admin, json={'productId':'11111', 'groupId':group_id}).json()
    now = int(time.time())
    with app.state.database.sessions.begin() as session:
        session.add(CollectionSubmission(id=str(uuid4()), candidate_id=candidate['candidateId'], state='completed',
            item_status='saved', product_library_id='manual:12345678', created_at=now, updated_at=now))
    response = client.get('/api/v1/candidates', headers=admin).json()['items'][0]
    assert response['collection']['itemStatus'] == 'saved'
    assert response['collection']['productLibraryId'] == 'manual:12345678'
    token = client.post('/api/v1/tokens', headers=admin, json={
        'name':'只能读取候选', 'permissions':['candidate.read'], 'groupIds':[group_id]}).json()['token']
    scoped = client.get('/api/v1/candidates', headers={'Authorization':'Bearer '+token}).json()['items'][0]
    assert scoped['collection'] is None


def test_candidate_overview_preserves_existing_legacy_basic_data(context):
    client, app, admin, _settings = context
    group_id = groups(client, admin)['sourcing']
    client.post('/api/v1/candidates', headers=admin, json={'productId': '98765', 'groupId': group_id})
    now, run_id = int(time.time()), str(uuid4())
    with app.state.database.sessions.begin() as session:
        session.add(SelectionRun(id=run_id, submission_key=str(uuid4()), conditions={}, state='succeeded',
                                 created_at=now-20, updated_at=now-20))
        session.flush()
        session.add(SelectionItem(id=str(uuid4()), run_id=run_id, product_id='98765', rank=1,
            rank_data={'product_info': {'image_url': 'https://example.test/image.png?token=not-for-display'}},
            basic_state='success', basic_data={'first_on_shelf_time': '2025-08-01'},
            created_at=now-10))
    item = client.get('/api/v1/candidates', headers=admin).json()['items'][0]
    assert item['basicState'] == 'success' and item['basicData']['first_on_shelf_time'] == '2025-08-01'
    assert item['imageUrl'] is None


def test_candidate_deletion_is_scoped_and_updates_group_counts(context):
    client, _app, admin, _settings = context
    ids = groups(client, admin)
    body = {"productId": "111222333", "categoryPath": ["家居"], "groupId": ids["sourcing"]}
    candidate = client.post('/api/v1/candidates', headers=admin, json=body).json()
    candidate_id = candidate['candidateId']
    create_token = lambda permissions, group: client.post('/api/v1/tokens', headers=admin, json={
        'name': '限定', 'permissions': permissions, 'groupIds': [group]}).json()['token']
    no_delete = {'Authorization': 'Bearer ' + create_token(['candidate.read'], ids['sourcing'])}
    wrong_group = {'Authorization': 'Bearer ' + create_token(['candidate.delete'], ids['ready'])}
    allowed = {'Authorization': 'Bearer ' + create_token(['candidate.delete'], ids['sourcing'])}
    assert client.delete(f'/api/v1/candidates/{candidate_id}', headers=no_delete).status_code == 403
    assert client.delete(f'/api/v1/candidates/{candidate_id}', headers=wrong_group).status_code == 404
    assert client.delete(f'/api/v1/candidates/{candidate_id}', headers=allowed).status_code == 204
    assert client.get(f'/api/v1/candidates/{candidate_id}', headers=admin).status_code == 404
    assert client.get('/api/v1/candidates', headers=admin).json()['total'] == 0
    assert next(g for g in client.get('/api/v1/groups', headers=admin).json()['groups']
                if g['groupId'] == ids['sourcing'])['productCount'] == 0
    assert client.post('/api/v1/candidates', headers=admin, json=body).status_code == 201


def test_deletion_preserves_external_collection_and_blocks_unfinished_handoffs(context):
    client, app, admin, _settings = context
    source = groups(client, admin)['sourcing']
    candidate = client.post('/api/v1/candidates', headers=admin, json={
        'productId': '111222444', 'categoryPath': [], 'groupId': source}).json()
    candidate_id = candidate['candidateId']
    submission_id = str(uuid4())
    with app.state.database.sessions.begin() as session:
        session.add(CollectionSubmission(id=submission_id, candidate_id=candidate_id,
            collector_task_id=uuid4().hex, state='running', item_status='collecting',
            created_at=1, updated_at=1))
    assert client.delete(f'/api/v1/candidates/{candidate_id}', headers=admin).status_code == 409
    with app.state.database.sessions.begin() as session:
        submission = session.get(CollectionSubmission, submission_id)
        submission.state, submission.item_status = 'completed', 'uncertain'
    assert client.delete(f'/api/v1/candidates/{candidate_id}', headers=admin).status_code == 409
    with app.state.database.sessions.begin() as session:
        submission = session.get(CollectionSubmission, submission_id)
        submission.item_status, submission.product_library_id = 'saved', 'library-product'
    assert client.delete(f'/api/v1/candidates/{candidate_id}', headers=admin).status_code == 204
    with app.state.database.sessions() as session:
        assert session.scalar(select(CollectionSubmission).where(CollectionSubmission.id == submission_id)) is None


def test_strategy_versions_and_unavailable_execution(context):
    client, _app, headers, _settings = context
    conditions = {"industryId": "100", "categoryIds": ["200"], "period": "7d",
                  "rankFrom": 1, "rankTo": 10}
    create = client.post("/api/v1/strategies", headers=headers, json={"name": "选品", "conditions": conditions})
    assert create.status_code == 201
    strategy = create.json()
    bad = {**conditions, "priceMode": "custom", "priceAbove": "100", "priceBelow": "20"}
    assert client.post("/api/v1/strategies", headers=headers, json={"name": "其他", "conditions": bad}).status_code == 422
    update = {"name": "选品", "conditions": conditions, "enabled": True, "expectedVersion": 1}
    assert client.put(f"/api/v1/strategies/{strategy['strategyId']}", headers=headers, json=update).json()["version"] == 2
    assert client.put(f"/api/v1/strategies/{strategy['strategyId']}", headers=headers, json=update).status_code == 409
    assert client.post(f"/api/v1/strategies/{strategy['strategyId']}/runs", headers=headers,
                       json={'submissionKey': str(uuid4()), 'expectedVersion': 2}).status_code == 503
    assert client.get("/api/v1/capabilities", headers=headers).json()["selectionExecution"] is False


def test_candidate_survives_restart(context):
    client, app, headers, settings = context
    source = groups(client, headers)["sourcing"]
    created = client.post("/api/v1/candidates", headers=headers, json={
        "productId": "987654321", "categoryPath": ["餐厨"], "groupId": source
    })
    assert created.status_code == 201
    with TestClient(create_app(settings)) as restarted:
        response = restarted.get("/api/v1/candidates?today=true", headers=headers)
        assert response.status_code == 200
        assert response.json()["items"][0]["productId"] == "987654321"


def test_initial_migration_creates_schema_and_groups(tmp_path):
    backend = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["OPS_STATE_DIR"] = str(tmp_path)
    env["OPS_DATABASE_URL"] = f"sqlite+pysqlite:///{(tmp_path / 'migrated.db').as_posix()}"
    env["PYTHONPATH"] = str(backend)
    result = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=backend,
                            env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, "initial migration failed"
    engine = create_engine(env["OPS_DATABASE_URL"])
    assert {"ops_groups", "ops_candidates", "ops_strategies", "alembic_version"} <= set(inspect(engine).get_table_names())
    with engine.connect() as connection:
        assert set(connection.execute(text("SELECT purpose FROM ops_groups")).scalars()) == {"sourcing", "ready"}
    engine.dispose()
