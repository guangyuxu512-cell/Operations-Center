"""Exercise the real queue, original worker receipts and both readers without a live collector."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.reporting.models import ReportingOutbox
from app.selection.models import CapturedProduct, NativeCollectionReceipt
from app.sourcing.models import SourcingTransfer
from test_capture_images import create_job
from test_native_collector import issue, make_app, sample_capture


@pytest.fixture
def repair(tmp_path):
    app, admin = make_app(tmp_path)
    with TestClient(app) as client:
        original = {**sample_capture('1234567890123456789'), 'title': None, 'mainImages': [],
                    'attributes': [{'propertyId': '3127', 'name': '材质', 'values': ['塑料']}]}
        url, sync, worker, body, first = create_job(client, admin, original)
        assert client.post(sync, headers=worker, json=body).json()['acknowledged'] == [first]
        yield client, admin, url, sync, worker, body


def claim(client, admin, url, sync, worker, body):
    queued = client.post(url+'/collection', headers=admin, json={'retry': True})
    assert queued.status_code == 202 and queued.json()['captureAvailable']
    response = client.post(sync, headers=worker, json={**body, 'reports': []})
    assert response.json()['task']['taskId'] == queued.json()['taskId']
    return queued.json()['taskId']


def test_repair_preserves_original_and_replays(repair):
    client, admin, url, sync, worker, body = repair
    status = url + '/collection'
    first = body['reports'][0]['taskId']
    before = client.get(url+'/capture', headers=admin).json()
    candidate = client.get(url, headers=admin).json()
    assert candidate['processingStatus'] == 'collection_failed'
    assert candidate['collection']['missingFields'] == ['title', 'mainImages']
    assert client.post(status, headers=admin).json()['taskId'] == first
    current = claim(*repair)
    assert current != first
    assert client.post(status, headers=admin, json={'retry': True}).status_code == 409
    assert client.get(url+'/capture', headers=admin).json() == before
    assert client.post(sync, headers=worker, json=body).json()['acknowledged'] == [first]
    assert client.get(status, headers=admin).json()['taskId'] == current

    new = sample_capture(candidate['productId'])
    new['detailImages'], new['attributes'], new['skus'][0]['skuId'] = [], [], '99999'
    report = {'taskId': current, 'status': 'saved', 'capture': new}
    for sent in [report, report, body['reports'][0]]:
        response = client.post(sync, headers=worker, json={**body, 'reports': [sent]})
        assert response.json()['acknowledged'] == [sent['taskId']]
    altered = {**report, 'capture': {**new, 'title': '篡改旧回执'}}
    assert client.post(sync, headers=worker, json={**body, 'reports': [altered]}).status_code == 409
    after = client.get(url+'/capture', headers=admin).json()
    assert after['captureVersion'] != before['captureVersion']
    assert after['product'] == {**before['product'], 'title': new['title'], 'mainImages': new['mainImages']}
    displayed = client.get(url, headers=admin).json()
    assert displayed['groupId'] == candidate['groupId']
    assert displayed['collection']['missingFields'] == [] and displayed['collection']['productLibraryId'] is None
    assert displayed['captureTitle'] == new['title'] and displayed['imageUrl'] == new['mainImages'][0]
    assert client.get('/api/v1/candidates?captureIncomplete=true', headers=admin).json()['total'] == 0
    assert client.post(status, headers=admin, json={'retry': True}).status_code == 409
    with client.app.state.database.sessions() as session:
        assert session.query(NativeCollectionReceipt).count() == 2
        saved = session.scalar(select(CapturedProduct))
        assert saved.original_payload_sha256 == before['captureVersion']
        assert saved.payload_sha256 == after['captureVersion']
        assert sum(event.payload.get('action') == 'collection.saved' for event in session.scalars(select(ReportingOutbox))) == 1


@pytest.mark.parametrize('key', ['title', 'mainImages'])
def test_partial_repair_is_retryable_and_never_overwrites(repair, key):
    client, admin, url, sync, worker, body = repair
    original = body['reports'][0]['capture']
    full = sample_capture(original['productId'])
    partial = {**original, key: full[key]}
    second = {**full, 'title': '改动后的标题', 'mainImages': ['https://image.invalid/other.jpg']}
    for capture in (partial, None, second):
        task = claim(*repair)
        report = {'taskId': task, 'status': 'saved', 'capture': capture} if capture else {'taskId': task, 'status': 'failed'}
        assert client.post(sync, headers=worker, json={**body, 'reports': [report]}).json()['acknowledged'] == [task]
        status = client.get(url+'/collection', headers=admin).json()
        assert status['captureAvailable'] and client.get(url+'/capture', headers=admin).json()['product'][key] == full[key]
        if capture is second:
            assert status['itemStatus'] == 'saved' and status['missingFields'] == []
        else:
            assert status['itemStatus'] == 'failed'
            assert status['missingFields'] == ['mainImages' if key == 'title' else 'title']
            assert client.get('/api/v1/candidates?captureIncomplete=true', headers=admin).json()['total'] == 1


def test_filter_by_current_group_and_repair_scope(repair):
    client, admin, url, sync, worker, body = repair
    endpoint = '/api/v1/candidates?captureIncomplete=true'
    group = client.get(url, headers=admin).json()['groupId']
    other = next(g['groupId'] for g in client.get('/api/v1/groups', headers=admin).json()['groups'] if g['groupId'] != group)
    permissions = ['candidate.read', 'collection.submit']
    submit_only = issue(client, admin, '缺少采集读取', permissions, [group])
    assert client.get(endpoint, headers=submit_only).status_code == 403
    assert client.post(url+'/collection', headers=submit_only, json={'retry': True}).status_code == 403
    scoped = issue(client, admin, '可补采', permissions + ['collection.read'], [other])
    assert client.get(endpoint, headers=scoped).json()['total'] == 0
    assert client.post(url+'/collection', headers=scoped, json={'retry': True}).status_code == 404
    assert client.patch(url+'/group', headers=admin, json={'groupId': other}).status_code == 200
    assert client.get(endpoint+'&groupId='+group, headers=admin).json()['total'] == 0
    page = client.get(endpoint+'&limit=1&offset=1', headers=scoped).json()
    assert page['total'] == 1 and page['items'] == []
    assert client.post(url+'/collection', headers=scoped, json={'retry': True}).status_code == 202


@pytest.mark.parametrize('when', ['before', 'during'])
def test_transfer_race_blocks_repair_without_losing_original(repair, when):
    client, admin, url, sync, worker, body = repair
    before = client.get(url+'/capture', headers=admin).json()
    if when == 'during':
        task = claim(*repair)
    with client.app.state.database.sessions.begin() as session:
        session.add(SourcingTransfer(candidate_id=before['candidateId'], capture_sha256=before['captureVersion'],
                                     draft_sha256='a'*64, updated_at=1))
    if when == 'before':
        assert client.post(url+'/collection', headers=admin, json={'retry': True}).status_code == 409
    else:
        report = {'taskId': task, 'status': 'saved', 'capture': sample_capture(before['product']['productId'])}
        assert client.post(sync, headers=worker, json={**body, 'reports': [report]}).json()['acknowledged'] == [task]
        assert client.get(url+'/collection', headers=admin).json()['errorCode'] == 'CAPTURE_IN_USE'
    assert client.get(url+'/capture', headers=admin).json() == before
