import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from threading import Event, Lock
from time import sleep
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app.main import create_app
from app.selection.capture_image_cache import CaptureImageCache
from app.selection.capture_images import ImageProcessingError
from test_capture_images import media_settings


def image_bytes(color, image_format='PNG'):
    output = BytesIO()
    Image.new('RGB', (24, 24), color).save(output, image_format)
    return output.getvalue()


def asset_path(storage, contents, extension='png'):
    return urlsplit(storage.put(contents, extension)).path


@pytest.mark.parametrize(('image_format', 'extension', 'mime'), [
    ('PNG', 'png', 'image/png'), ('JPEG', 'jpg', 'image/jpeg'),
    ('WEBP', 'webp', 'image/webp'), ('GIF', 'gif', 'image/gif'),
])
def test_public_images_get_head_and_content_identity(media_settings, image_format, extension, mime):
    settings, _, _ = media_settings
    app = create_app(settings)
    with TestClient(app) as client:
        contents = image_bytes('blue', image_format)
        path = asset_path(app.state.capture_image_storage, contents, extension)
        first = client.get(path)
        head = client.head(path)
        assert first.status_code == head.status_code == 200
        assert first.content == contents and not head.content
        assert first.headers['content-type'] == head.headers['content-type'] == mime
        assert first.headers['content-length'] == head.headers['content-length'] == str(len(contents))
        assert first.headers['etag'] == head.headers['etag']
        assert first.headers['cache-control'] == 'public, max-age=31536000, immutable'
        assert first.headers['x-content-type-options'] == 'nosniff'


def test_concurrent_same_image_reads_once_and_other_image_continues(media_settings, monkeypatch):
    settings, _, _ = media_settings
    app = create_app(settings)
    with TestClient(app) as client:
        storage = app.state.capture_image_storage
        slow_contents = image_bytes('red')
        fast_contents = image_bytes('green')
        slow = asset_path(storage, slow_contents)
        fast = asset_path(storage, fast_contents)
        slow_name = slow.rsplit('/', 1)[1]
        entered, release = Event(), Event()
        lock, reads = Lock(), Counter()
        original = storage.locate

        def locate(name):
            with lock:
                reads[name] += 1
            if name == slow_name:
                entered.set()
                assert release.wait(5)
            return original(name)

        monkeypatch.setattr(storage, 'locate', locate)
        with ThreadPoolExecutor(max_workers=16) as pool:
            requests = [pool.submit(client.get if i % 2 else client.head, slow) for i in range(12)]
            try:
                assert entered.wait(3)
                unrelated = pool.submit(client.get, fast).result(timeout=3)
                assert unrelated.status_code == 200 and unrelated.content == fast_contents
            finally:
                release.set()
            assert all(item.result(timeout=5).status_code == 200 for item in requests)
        assert reads[slow_name] == 1
        assert client.get(slow).content == slow_contents
        assert reads[slow_name] == 1


def test_bad_or_missing_origin_is_not_cached_and_can_recover(media_settings):
    settings, _, marker = media_settings
    app = create_app(settings)
    with TestClient(app) as client:
        storage = app.state.capture_image_storage
        contents = image_bytes('purple')
        name = sha256(contents).hexdigest() + '.png'
        path = '/api/v1/collection/images/' + name
        assert client.get(path).status_code == 404
        target = storage.root / name[:2] / name
        target.parent.mkdir()
        target.write_bytes(b'not the image named by this hash')
        assert client.get(path).status_code == 503
        target.write_bytes(contents)
        assert client.get(path).content == contents
        marker.unlink()
        assert client.get(path).content == contents  # Already verified immutable copy.
    with TestClient(create_app(settings)) as restarted:
        assert restarted.get(path).status_code == 503
        marker.write_bytes(b'operations-capture-images-v1\n')
        assert restarted.get(path).content == contents


def test_origin_error_does_not_poison_future_requests(media_settings, monkeypatch):
    settings, _, _ = media_settings
    app = create_app(settings)
    with TestClient(app) as client:
        storage = app.state.capture_image_storage
        contents = image_bytes('orange')
        path = asset_path(storage, contents)
        original = storage.locate
        attempts = 0

        def temporarily_unavailable(name):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ImageProcessingError('COLLECTION_IMAGE_STORAGE_UNAVAILABLE', retryable=True)
            return original(name)

        monkeypatch.setattr(storage, 'locate', temporarily_unavailable)
        assert client.get(path).status_code == 503
        assert client.get(path).content == contents
        assert attempts == 2


def test_multistore_88_requests_share_reads_and_isolate_a_failure(media_settings, monkeypatch):
    settings, _, _ = media_settings
    app = create_app(settings)
    with TestClient(app) as client:
        storage = app.state.capture_image_storage
        payloads = [image_bytes((i, 255 - i, i * 7)) for i in range(29)]
        paths = [asset_path(storage, contents) for contents in payloads]
        failed_name = paths[0].rsplit('/', 1)[1]
        original, lock, reads = storage.locate, Lock(), Counter()
        active = peak = 0

        def locate(name):
            nonlocal active, peak
            with lock:
                reads[name] += 1
                attempt = reads[name]
                active += 1
                peak = max(peak, active)
            try:
                sleep(.05)
                if name == failed_name and attempt == 1:
                    raise ImageProcessingError('COLLECTION_IMAGE_STORAGE_UNAVAILABLE', retryable=True)
                return original(name)
            finally:
                with lock:
                    active -= 1

        monkeypatch.setattr(storage, 'locate', locate)
        requests = paths * 3 + paths[:1]
        with ThreadPoolExecutor(max_workers=40) as pool:
            responses = list(pool.map(client.get, requests))
        for path, response in zip(requests, responses):
            if path != paths[0]:
                assert response.status_code == 200
                assert response.content == payloads[paths.index(path)]
            else:
                assert response.status_code in (200, 503)
        assert any(response.status_code == 503 for response in responses)
        assert client.get(paths[0]).content == payloads[0]
        assert all(reads[path.rsplit('/', 1)[1]] == 1 for path in paths[1:])
        assert reads[failed_name] == 2 and peak <= 32


def test_slow_nas_does_not_block_health_or_cached_image(media_settings, monkeypatch):
    settings, _, _ = media_settings
    app = create_app(settings)
    with TestClient(app) as client:
        storage = app.state.capture_image_storage
        hot_data = image_bytes('violet')
        hot_path = asset_path(storage, hot_data)
        assert client.get(hot_path).content == hot_data
        cold_paths = [asset_path(storage, image_bytes((i, 100, 200))) for i in range(32)]
        original, lock, entered, release = storage.locate, Lock(), Event(), Event()
        started = 0

        def slow_locate(name):
            nonlocal started
            with lock:
                started += 1
                if started == 32:
                    entered.set()
            assert release.wait(5)
            return original(name)

        monkeypatch.setattr(storage, 'locate', slow_locate)
        with ThreadPoolExecutor(max_workers=34) as pool:
            pending = [pool.submit(client.get, path) for path in cold_paths]
            try:
                assert entered.wait(3)
                assert pool.submit(client.get, '/health').result(timeout=3).status_code == 200
                assert pool.submit(client.get, hot_path).result(timeout=3).content == hot_data
            finally:
                release.set()
            assert all(item.result(timeout=5).status_code == 200 for item in pending)


def test_cancelled_request_does_not_cancel_shared_origin_read(media_settings, monkeypatch):
    settings, _, _ = media_settings
    app = create_app(settings)
    with TestClient(app):
        storage = app.state.capture_image_storage
        contents = image_bytes('yellow')
        name = asset_path(storage, contents).rsplit('/', 1)[1]
        entered, release, original = Event(), Event(), storage.locate
        reads = []

        def slow_locate(value):
            reads.append(value)
            entered.set()
            assert release.wait(5)
            return original(value)

        monkeypatch.setattr(storage, 'locate', slow_locate)

        async def exercise():
            cache = CaptureImageCache()
            first = asyncio.create_task(cache.get(storage, name))
            assert await asyncio.to_thread(entered.wait, 3)
            second = asyncio.create_task(cache.get(storage, name))
            await asyncio.sleep(0)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            release.set()
            assert (await second).contents == contents

        try:
            asyncio.run(exercise())
        finally:
            release.set()
        assert reads == [name]


def test_lru_capacity_is_bounded_and_only_evicts_cache(media_settings, monkeypatch):
    settings, _, _ = media_settings
    app = create_app(settings)
    with TestClient(app):
        storage = app.state.capture_image_storage
        contents = [image_bytes(color) for color in ('red', 'green', 'blue')]
        names = [asset_path(storage, data).rsplit('/', 1)[1] for data in contents]
        before = {path.relative_to(storage.root) for path in storage.root.rglob('*') if path.is_file()}
        original = storage.locate
        reads = Counter()

        def locate(name):
            reads[name] += 1
            return original(name)

        monkeypatch.setattr(storage, 'locate', locate)

        monkeypatch.setattr('app.selection.capture_image_cache.MAX_ENTRIES', 2)

        async def exercise():
            cache = CaptureImageCache(max_bytes=max(map(len, contents)) * 2)
            assert (await cache.get(storage, names[0])).contents == contents[0]
            assert (await cache.get(storage, names[1])).contents == contents[1]
            assert (await cache.get(storage, names[0])).contents == contents[0]
            assert (await cache.get(storage, names[2])).contents == contents[2]
            assert (await cache.get(storage, names[1])).contents == contents[1]
            assert cache._size <= cache.max_bytes

        asyncio.run(exercise())
        assert reads[names[0]] == 1 and reads[names[1]] == 2
        after = {path.relative_to(storage.root) for path in storage.root.rglob('*') if path.is_file()}
        assert before == after


def test_byte_ranges_and_if_range_remain_compatible(media_settings):
    settings, _, _ = media_settings
    app = create_app(settings)
    with TestClient(app) as client:
        contents = image_bytes('pink')
        path = asset_path(app.state.capture_image_storage, contents)
        full = client.get(path)
        part = client.get(path, headers={'Range': 'bytes=1-7'})
        assert part.status_code == 206 and part.content == contents[1:8]
        assert part.headers['content-range'] == f'bytes 1-7/{len(contents)}'
        assert client.head(path, headers={'Range': 'bytes=1-7'}).headers['content-length'] == '7'
        assert client.get(path, headers={'Range': 'bytes=-5'}).content == contents[-5:]
        multiple = client.get(path, headers={'Range': 'bytes=0-1,4-5'})
        assert multiple.status_code == 206 and multiple.headers['content-type'].startswith('multipart/byteranges;')
        assert b'Content-Range: bytes 0-1/' in multiple.content and contents[4:6] in multiple.content
        assert client.get(path, headers={'Range': 'bytes=99999-'}).status_code == 416
        assert client.get(path, headers={'Range': 'invalid'}).status_code == 400
        assert client.get(path, headers={'Range': 'bytes=1-7', 'If-Range': '"other"'}).content == contents
        assert client.get(path, headers={'Range': 'bytes=1-7', 'If-Range': full.headers['etag']}).content == contents[1:8]


def test_cached_responses_match_previous_file_response(media_settings):
    settings, _, _ = media_settings
    app = create_app(settings)
    with TestClient(app) as client:
        storage = app.state.capture_image_storage
        path = asset_path(storage, image_bytes('navy'))
        target = storage.locate(path.rsplit('/', 1)[1])
        baseline = FastAPI()
        baseline.add_api_route('/image', lambda: FileResponse(target, media_type='image/png', headers={
            'Cache-Control': 'public, max-age=31536000, immutable',
            'X-Content-Type-Options': 'nosniff',
        }), methods=['GET', 'HEAD'])
        with TestClient(baseline) as previous:
            for method in ('GET', 'HEAD'):
                for range_value in (None, '', 'bytes=0-0', 'bytes=3-', 'bytes=-4', 'bytes=3-9999',
                                    'bytes=-0', 'bytes=99999-', 'bytes=4-3', 'invalid', 'bytes=' + '9' * 5000 + '-'):
                    headers = {'Range': range_value} if range_value is not None else {}
                    old = previous.request(method, '/image', headers=headers)
                    new = client.request(method, path, headers=headers)
                    assert new.status_code == old.status_code
                    if old.status_code in (200, 206):
                        assert new.content == old.content
                        for name in ('content-type', 'content-length', 'content-range', 'last-modified', 'etag',
                                     'accept-ranges', 'cache-control', 'x-content-type-options'):
                            assert new.headers.get(name) == old.headers.get(name)
            assert client.get(path, headers={'Range': 'bytes=0-0', 'If-Range': ''}).status_code == 200
