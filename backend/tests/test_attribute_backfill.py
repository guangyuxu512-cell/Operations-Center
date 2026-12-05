from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.selection.models import Candidate, CapturedProduct, NativeAttributeBackfill, NativeCollectionJob
from test_native_collector import issue, make_app, sample_capture, worker_payload


BACKFILL = '/api/v1/collection/attribute-backfill'
SYNC = '/api/v1/collection/worker/sync'


def create_capture(client, admin, worker, window, product_id, group_id):
    candidate = client.post('/api/v1/candidates', headers=admin,
        json={'productId': product_id, 'groupId': group_id}).json()['candidateId']
    collection_url = f'/api/v1/candidates/{candidate}/collection'
    task = client.post(collection_url, headers=admin).json()['taskId']
    assert client.post(SYNC, headers=worker, json=window).json()['task']['taskId'] == task
    report = {'taskId': task, 'status': 'saved', 'capture': sample_capture(product_id)}
    assert client.post(SYNC, headers=worker, json={**window, 'reports': [report]}).status_code == 200
    return candidate, report


def test_backfill_keeps_original_capture_sourcing_version_and_receipt(tmp_path):
    app, admin = make_app(tmp_path)
    with TestClient(app) as client:
        worker = issue(client, admin, '采集窗口', ['collection.worker'])
        wrong_worker = issue(client, admin, '另一个窗口', ['collection.worker'])
        ai = issue(client, admin, '选品', ['collection.read', 'collection.submit', 'candidate.read'])
        group = client.get('/api/v1/groups', headers=admin).json()['groups'][0]['groupId']
        product_id, window = '1234567890123456789', worker_payload()
        candidate, original_report = create_capture(client, admin, worker, window, product_id, group)
        capture_url = f'/api/v1/candidates/{candidate}/capture'
        sourcing_url = f'/api/v1/candidates/{candidate}/sourcing/product'
        before = client.get(capture_url, headers=ai).json()
        source_before = client.get(sourcing_url, headers=admin)
        assert source_before.status_code == 200
        assert 'attributes' not in before['product']
        assert client.get(BACKFILL, headers=ai).json()['items'][0]['state'] == 'missing'
        assert client.post(BACKFILL, headers=ai, json={'candidateIds': [candidate]*21}).status_code == 422
        queued = client.post(BACKFILL, headers=ai,
                             json={'candidateIds': [candidate], 'browserId': window['browserId']})
        assert queued.status_code == 202
        task = queued.json()['items'][0]['taskId']
        assert client.post(BACKFILL, headers=ai, json={'candidateIds': [candidate]}).json()['items'][0]['taskId'] == task

        ordinary = client.post('/api/v1/candidates', headers=admin,
            json={'groupId': group, 'productId': '2234567890123456789'}).json()['candidateId']
        ordinary_task = client.post(f'/api/v1/candidates/{ordinary}/collection', headers=admin).json()['taskId']
        assert client.post(SYNC, headers=worker, json=window).json()['task']['taskId'] == ordinary_task
        normal_failure = {'taskId': ordinary_task, 'status': 'failed'}
        assert client.post(SYNC, headers=worker, json={**window, 'reports': [normal_failure]}).json()['task']['taskId'] == task
        other = worker_payload()
        assert client.post(SYNC, headers=wrong_worker, json=other).json()['task'] is None
        assert client.delete(f'/api/v1/candidates/{candidate}', headers=admin).status_code == 409

        attrs = [{'propertyId': '3127', 'name': '材质', 'values': ['塑料']}]
        actual = sample_capture(product_id)
        actual.update(title='平台后来改名了', mainImages=['https://image.invalid/new-main.jpg'], attributes=attrs)
        actual['skus'][0]['skuId'] = 'new-platform-sku'
        report = {'taskId': task, 'status': 'saved', 'capture': actual}
        assert client.post(SYNC, headers=wrong_worker, json={**other, 'reports': [report]}).status_code == 404
        for item in (report, report, original_report):
            reply = client.post(SYNC, headers=worker, json={**window, 'reports': [item]})
            assert reply.status_code == 200
            assert reply.json()['acknowledged'] == [item['taskId']]
        after = client.get(capture_url, headers=ai).json()
        assert after['product'].pop('attributes') == attrs
        assert after == before
        enriched_source = client.get(sourcing_url, headers=admin).json()
        assert enriched_source['product'].pop('attributes') == attrs
        assert enriched_source == source_before.json()
        assert client.get(BACKFILL, headers=ai, params={'state': 'saved'}).json()['items'][0]['taskId'] == task
        assert client.get(f'/api/v1/candidates/{candidate}/collection', headers=ai).json()['taskId'] == original_report['taskId']


def test_backfill_respects_scope_and_retries_missing_attributes_without_losing_receipts(tmp_path):
    app, admin = make_app(tmp_path)
    with TestClient(app) as client:
        allowed, denied = [row['groupId'] for row in client.get('/api/v1/groups', headers=admin).json()['groups'][:2]]
        worker = issue(client, admin, '采集窗口', ['collection.worker'])
        read_only = issue(client, admin, '只读', ['collection.read'], [allowed])
        ai = issue(client, admin, '选品限定组', ['collection.read', 'collection.submit'], [allowed])
        window = worker_payload()
        first, _ = create_capture(client, admin, worker, window, '1234567890123456789', allowed)
        second, _ = create_capture(client, admin, worker, window, '2234567890123456789', denied)
        assert client.get(BACKFILL, headers=ai, params={'groupId': denied}).status_code == 404
        assert [row['candidateId'] for row in client.get(BACKFILL, headers=read_only).json()['items']] == [first]
        assert client.post(BACKFILL, headers=read_only, json={'candidateIds': [first]}).status_code == 403
        posted = client.post(BACKFILL, headers=ai, json={'candidateIds': [second, first, first]}).json()['items']
        assert [row['state'] for row in posted] == ['not_found', 'queued']
        task = posted[1]['taskId']
        assert client.post(SYNC, headers=worker, json=window).json()['task']['taskId'] == task
        legacy_report = {'taskId': task, 'status': 'saved', 'capture': sample_capture('1234567890123456789')}
        assert client.post(SYNC, headers=worker, json={**window, 'reports': [legacy_report]}).status_code == 200
        failed = client.get(BACKFILL, headers=ai, params={'state': 'failed'}).json()['items'][0]
        assert failed['errorCode'] == 'ATTRIBUTES_UNAVAILABLE'
        assert client.post(BACKFILL, headers=ai, json={'candidateIds': [first]}).json()['items'][0]['taskId'] == task
        new_task = client.post(BACKFILL, headers=ai, json={'candidateIds': [first], 'retry': True}).json()['items'][0]['taskId']
        assert new_task != task
        replay = client.post(SYNC, headers=worker, json={**window, 'reports': [legacy_report]}).json()
        assert replay['acknowledged'] == [task] and replay['task']['taskId'] == new_task
        capture = {**sample_capture('1234567890123456789'), 'attributes': []}
        assert client.post(SYNC, headers=worker, json={**window, 'reports': [
            {'taskId': new_task, 'status': 'saved', 'capture': capture}]}).status_code == 200
        assert client.get(f'/api/v1/candidates/{first}/capture', headers=ai).json()['product']['attributes'] == []
        assert client.post(BACKFILL, headers=ai, json={'candidateIds': [first], 'retry': True}).json()['items'][0]['taskId'] == new_task


def test_backfill_finishes_without_writing_after_move_out_of_worker_scope(tmp_path):
    app, admin = make_app(tmp_path)
    with TestClient(app) as client:
        allowed, target = [row['groupId'] for row in client.get('/api/v1/groups', headers=admin).json()['groups'][:2]]
        worker = issue(client, admin, '组内采集', ['collection.worker'], [allowed])
        window = worker_payload(group=allowed)
        product_id = '1234567890123456789'
        candidate, _ = create_capture(client, admin, worker, window, product_id, allowed)
        capture_url = f'/api/v1/candidates/{candidate}/capture'
        before = client.get(capture_url, headers=admin).json()
        task = client.post(BACKFILL, headers=admin, json={'candidateIds': [candidate]}).json()['items'][0]['taskId']
        assert client.post(SYNC, headers=worker, json=window).json()['task']['taskId'] == task
        assert client.patch(f'/api/v1/candidates/{candidate}/group', headers=admin,
                            json={'groupId': target}).status_code == 200
        collecting = {**window, 'reports': [{'taskId': task, 'status': 'collecting'}]}
        assert client.post(SYNC, headers=worker, json=collecting).json()['task']['groupId'] == allowed
        capture = {**sample_capture(product_id), 'attributes': [{'name': '材质', 'values': ['木']}]}
        request = {**window, 'reports': [{'taskId': task, 'status': 'saved', 'capture': capture}]}
        for _ in range(2):
            reply = client.post(SYNC, headers=worker, json=request).json()
            assert reply['acknowledged'] == [task] and reply['task'] is None
        assert client.get(capture_url, headers=admin).json()['product'] == before['product']
        failed = client.get(BACKFILL, headers=admin, params={'state': 'failed'}).json()['items'][0]
        assert failed['groupId'] == target and failed['errorCode'] == 'CANDIDATE_SCOPE_CHANGED'


def test_backfill_missing_cursor_walks_4200_records_and_excludes_known_empty(tmp_path):
    app, admin = make_app(tmp_path)
    with TestClient(app) as client:
        group = client.get('/api/v1/groups', headers=admin).json()['groups'][0]['groupId']
        with app.state.database.sessions.begin() as session:
            candidates, captures, jobs = [], [], []
            for index in range(4201):
                candidate_id, job_id = str(uuid4()), str(uuid4())
                product_id = str(3000000 + index)
                payload = sample_capture(product_id)
                if index == 4200:
                    payload['attributes'] = []
                candidates.append(Candidate(id=candidate_id, platform='douyin', product_id=product_id,
                    group_id=group, category_path=[], source_status='pending', selected_at=1, updated_at=1))
                jobs.append(NativeCollectionJob(id=job_id, candidate_id=candidate_id, task_id=uuid4().hex,
                    state='completed', item_status='saved', created_at=1, updated_at=1))
                captures.append(CapturedProduct(candidate_id=candidate_id, submission_id=job_id,
                    payload=payload, payload_sha256='a'*64, captured_at=1))
            session.add_all(candidates)
            session.flush()
            session.add_all(jobs)
            session.flush()
            session.add_all(captures)
        ids = []
        params = {'limit': 100}
        while True:
            data = client.get(BACKFILL, headers=admin, params=params).json()
            ids.extend(row['candidateId'] for row in data['items'])
            if not data['nextCursor']:
                break
            params['cursor'] = data['nextCursor']
        assert ids == sorted(set(ids))
        assert len(ids) == 4200
        with app.state.database.sessions() as session:
            assert session.scalar(select(NativeAttributeBackfill)) is None
