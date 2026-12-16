from dataclasses import replace
from io import BytesIO
from random import Random
from time import time

from fastapi.testclient import TestClient
from PIL import Image
import pytest
from sqlalchemy import func, select

from app.main import create_app
from app.selection.capture_image_queue import LEASE_SECONDS, _claim, process_capture_images
from app.selection.capture_images import IMAGE_LIMIT, ImageProcessingError, STORAGE_MARKER, prepare_image
from app.selection.models import CapturedProduct, NativeCaptureImages, NativeCollectionReceipt
from test_native_collector import issue, make_app, sample_capture, worker_payload


BASE = 'https://assets.example.test/api/v1/collection/images'
SOURCE = 'https://p3-item.ecombdimg.com/'


def png(image):
    raw = BytesIO()
    image.save(raw, 'PNG')
    return raw.getvalue()


def test_large_transparent_image_preserves_proportions_and_resize_floor():
    rng = Random(67)
    gray = Image.frombytes('L', (900, 1200), rng.randbytes(900 * 1200))
    alpha = Image.new('L', gray.size)
    alpha.paste(255, (0, 0, 450, 1200))
    raw = png(Image.merge('RGBA', (gray, gray, gray, alpha)))
    assert len(raw) >= IMAGE_LIMIT
    prepared, extension = prepare_image(raw)
    assert len(prepared) < IMAGE_LIMIT and extension == 'png'
    with Image.open(BytesIO(prepared)) as result:
        assert min(result.size) >= 600
        assert abs(result.width / result.height - .75) < .002
        assert result.getchannel('A').getextrema() == (0, 255)

    incompressible = png(Image.frombytes('RGBA', (600, 600), rng.randbytes(600 * 600 * 4)))
    assert len(incompressible) >= IMAGE_LIMIT
    with pytest.raises(ImageProcessingError, match='COLLECTION_IMAGE_SIZE_CONFLICT'):
        prepare_image(incompressible)


def test_corrupt_image_is_rejected():
    data = png(Image.new('RGBA', (700, 700), (0, 0, 0, 0)))
    with pytest.raises(ImageProcessingError, match='COLLECTION_IMAGE_INVALID'):
        prepare_image(data[:len(data) // 2])


@pytest.fixture
def media_settings(tmp_path, monkeypatch):
    async def idle_worker(*args):
        return

    monkeypatch.setattr('app.main.process_capture_images_forever', idle_worker)
    original, admin = make_app(tmp_path)
    with TestClient(original):
        settings = original.state.settings
    store = tmp_path / 'images'
    store.mkdir()
    marker = store / STORAGE_MARKER
    marker.write_bytes(b'operations-capture-images-v1\n')
    return replace(settings, capture_image_dir=store, capture_image_base=BASE,
                   capture_image_processing_enabled=True), admin, marker


def create_job(client, admin, capture):
    group = next(r['groupId'] for r in client.get('/api/v1/groups', headers=admin).json()['groups'] if r['purpose'] == 'ready')
    candidate = client.post('/api/v1/candidates', headers=admin, json={'productId':capture['productId'], 'groupId':group})
    assert candidate.status_code == 201
    url = '/api/v1/candidates/' + candidate.json()['candidateId']
    worker = issue(client, admin, '选品采集', ['collection.worker'], [group])
    sync = '/api/v1/collection/worker/sync'
    body = worker_payload()
    task_id = client.post(url + '/collection', headers=admin).json()['taskId']
    assert client.post(sync, headers=worker, json=body).json()['task']['taskId'] == task_id
    body['reports'] = [{'taskId':task_id, 'status':'saved', 'capture':capture}]
    return url, sync, worker, body, task_id


def test_media_queue_restarts_retries_and_preserves_original_receipt(media_settings):
    settings, admin, marker = media_settings
    raw = sample_capture('3839700432112975915')
    raw['mainImages'] = [SOURCE + str(i) for i in range(5)]
    raw['detailImages'] = [SOURCE + 'detail']
    raw['skus'][0]['image'] = raw['mainImages'][0]
    raw['skus'].append({'skuId':'other', 'image':None, 'specs':[
        {'name':'颜色','value':'绿色','image':raw['mainImages'][0]}]})
    raw['attributes'] = [{'propertyId':None,'name':'材质','values':['玻璃']}]
    sample = png(Image.new('RGBA', (600, 600), (90, 76, 123, 108)))
    seen = []

    def fetch(url):
        seen.append(url)
        return sample

    now = int(time())
    app = create_app(settings)
    with TestClient(app) as client:
        url, sync, worker, body, task_id = create_job(client, admin, raw)
        for _ in range(2):
            reply = client.post(sync, headers=worker, json=body)
            assert reply.status_code == 200 and reply.json()['acknowledged'] == [task_id]
        pending = client.get(url+'/collection', headers=admin).json()
        assert pending['itemStatus'] == 'processing_images' and not pending['captureAvailable']
        assert client.get(url+'/capture', headers=admin).status_code == 404
        assert client.delete(url, headers=admin).status_code == 409
        database = app.state.database
        assert process_capture_images(database, app.state.capture_image_storage, fetch=fetch, clock=lambda: now + 1)
        assert len(seen) == 4
        with database.sessions() as session:
            digest = session.get(NativeCollectionReceipt, task_id).payload_sha256
        assert _claim(database, now + 2)

    marker.unlink()
    restarted = create_app(settings)
    with TestClient(restarted) as client:
        database, storage = restarted.state.database, restarted.state.capture_image_storage
        assert client.get('/api/v1/groups', headers=admin).status_code == 200
        assert client.post(sync, headers=worker, json=body).json()['acknowledged'] == [task_id]
        assert not process_capture_images(database, storage, fetch=fetch, clock=lambda: now + 3)
        retry_due = now + 2 + LEASE_SECONDS
        assert process_capture_images(database, storage, fetch=fetch, clock=lambda: retry_due)
        pending = client.get(url+'/collection', headers=admin).json()
        assert pending['itemStatus'] == 'processing_images' and pending['errorCode'] == 'COLLECTION_IMAGE_STORAGE_UNAVAILABLE'
        assert client.get('/api/v1/collection/images/'+'a'*64+'.png').status_code == 503
        marker.write_bytes(b'operations-capture-images-v1\n')
        assert not process_capture_images(database, storage, fetch=fetch, clock=lambda: retry_due + 14)
        assert process_capture_images(database, storage, fetch=fetch, clock=lambda: retry_due + 15)
        assert not process_capture_images(database, storage, fetch=fetch, clock=lambda: retry_due + 16)
        assert seen == raw['mainImages'] + raw['detailImages']
        assert client.post(sync, headers=worker, json=body).json()['acknowledged'] == [task_id]
        capture = client.get(url+'/capture', headers=admin).json()['product']
        assert capture['attributes'] == raw['attributes']
        assert capture['mainImages'] == [capture['detailImages'][0]] * 5
        assert capture['skus'][0]['image'] == capture['mainImages'][0]
        assert capture['skus'][1]['image'] is None
        assert capture['skus'][1]['specs'][0]['image'] == capture['mainImages'][0]
        response = client.get(capture['mainImages'][0].removeprefix('https://assets.example.test'))
        assert response.status_code == 200 and response.content == sample
        assert response.headers['content-type'] == 'image/png'
        assert client.head(capture['mainImages'][0].removeprefix('https://assets.example.test')).status_code == 200
        assert client.get(url+'/collection',headers=admin).json()['productLibraryId'] is None
        with database.sessions() as session:
            assert session.get(NativeCollectionReceipt, task_id).payload_sha256 == digest
            assert session.scalar(select(CapturedProduct)).original_payload_sha256 == digest
            assert session.scalar(select(func.count()).select_from(CapturedProduct)) == 1
            assert session.scalar(select(func.count()).select_from(NativeCaptureImages)) == 0
        assert len(list(settings.capture_image_dir.glob('*/*.png'))) == 1


def test_incomplete_capture_repair_through_image_queue(media_settings):
    settings, admin, _ = media_settings
    raw = {**sample_capture('3839700432112975915'), 'mainImages': [], 'detailImages': [SOURCE + 'detail']}
    app = create_app(settings)
    sample = png(Image.new('RGB', (600, 600), 'blue'))
    with TestClient(app) as client:
        url, sync, worker, body, original = create_job(client, admin, raw)
        first = client.post(sync, headers=worker, json=body)
        assert first.json()['acknowledged'] == [original]
        def process():
            return process_capture_images(app.state.database, app.state.capture_image_storage, fetch=lambda _: sample)
        assert process()
        before = client.get(url+'/capture', headers=admin).json()['product']
        current = client.post(url+'/collection', headers=admin, json={'retry': True}).json()['taskId']
        assert client.post(sync, headers=worker, json={**body, 'reports': []}).json()['task']['taskId'] == current
        fixed = {**raw, 'title': '重采不改原标题', 'mainImages': [SOURCE + 'main'], 'detailImages': []}
        report = {'taskId': current, 'status': 'saved', 'capture': fixed}
        replay = {**body, 'reports': [report]}
        assert client.post(sync, headers=worker, json=replay).json()['acknowledged'] == [current]
        assert client.get(url+'/capture', headers=admin).json()['product'] == before
        assert client.get(url+'/collection', headers=admin).json()['captureAvailable']
        assert process() and not process()
        assert client.post(sync, headers=worker, json=body).json()['acknowledged'] == [original]
        assert client.post(sync, headers=worker, json=replay).json()['acknowledged'] == [current]
        after = client.get(url+'/capture', headers=admin).json()['product']
        assert after == {**before, 'mainImages': before['detailImages']}
        assert client.get(url+'/collection', headers=admin).json()['missingFields'] == []


def test_permanent_image_failure_is_visible_and_can_retry_collection(media_settings):
    settings, admin, _ = media_settings
    app = create_app(settings)
    raw = sample_capture('2839700432112975915')
    raw['mainImages'], raw['detailImages'] = [SOURCE + 'first', SOURCE + 'broken'], []
    raw['attributes'] = [{'propertyId':'3127','name':'材质','values':['塑料']}]
    valid = png(Image.new('RGB', (600, 600), 'blue'))
    with TestClient(app) as client:
        url, sync, worker, body, task_id = create_job(client, admin, raw)
        assert client.post(sync, headers=worker, json=body).status_code == 200
        database, store = app.state.database, app.state.capture_image_storage
        assert process_capture_images(database, store, fetch=lambda url: valid if url.endswith('first') else b'<html>')
        failed = client.get(url+'/collection',headers=admin).json()
        assert failed['itemStatus'] == 'failed' and failed['errorCode'] == 'COLLECTION_IMAGE_INVALID'
        assert client.get(url+'/capture',headers=admin).status_code == 404
        assert client.post(sync, headers=worker, json=body).json()['acknowledged'] == [task_id]
        assert not process_capture_images(database, store, fetch=lambda _: pytest.fail('failed work must await retry'))
        with database.sessions() as session:
            pending = session.get(NativeCaptureImages, task_id)
            assert pending.payload['attributes'] == raw['attributes'] and pending.payload['mainImages'] == raw['mainImages']
            assert list(pending.resolved) == raw['mainImages'][:1]
        retry = client.post(url+'/collection', headers=admin, json={'retry':True})
        assert retry.status_code == 202 and retry.json()['taskId'] == task_id
        assert retry.json()['itemStatus'] == 'processing_images'
        downloaded = []

        def fetch(source):
            downloaded.append(source)
            return valid

        assert process_capture_images(database, store, fetch=fetch)
        assert downloaded == raw['mainImages'][1:]
        assert client.get(url+'/capture', headers=admin).json()['product']['attributes'] == raw['attributes']
