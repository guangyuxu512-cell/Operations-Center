"""Read paths and background library sync share only verified content matches."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import select

from app.selection.capture_images import ImageProcessingError
from app.selection.models import Candidate, CapturedProduct, CaptureImageLink, NativeCollectionReceipt
from app.sourcing import image_link_sync as sync
from app.sourcing.models import SourcingTransfer
from app.sourcing.transfer import make_product
from test_capture_images import BASE, create_job
from test_native_collector import make_app, sample_capture, issue


def old(name):
    return BASE + '/' + sha256(name.encode()).hexdigest() + '.webp'


def cdn(name):
    return 'https://p3-aio.ecombdimg.com/obj/shop/' + name


@pytest.fixture
def saved(tmp_path, monkeypatch):
    sync._digest.cache_clear()
    app, admin = make_app(tmp_path)
    with TestClient(app) as client:
        capture = sample_capture('3839700432112975915')
        capture.update(mainImages=[old('cover'), old('shared')], detailImages=[old('shared'), old('detail')])
        sku = capture['skus'][0]
        sku['image'] = sku['specs'][0]['image'] = old('shared')
        path, worker_sync, worker, body, task = create_job(client, admin, capture)
        assert client.post(worker_sync, headers=worker, json=body).json()['acknowledged'] == [task]
        before = client.get(path + '/capture', headers=admin).json()
        db = app.state.database
        with db.sessions.begin() as session:
            session.add(SourcingTransfer(candidate_id=before['candidateId'], capture_sha256=before['captureVersion'],
                        draft_sha256='b'*64, product_id='manual:987654321', updated_at=1))
        token = tmp_path / 'read.test'
        token.write_text('read-only')
        token.chmod(0o600)
        settings = replace(app.state.settings, product_library_origin='https://library.test',
                           capture_image_base=BASE, product_library_token_file=token)
        urls = [cdn('detail'), cdn('extra'), cdn('shared'), cdn('cover')]
        data = dict(product=dict(product_id='manual:987654321', source_product_id=capture['productId'],
                                 source_platform='douyin'), images=[{'source_url': u} for u in urls])
        def library(request):
            assert request.method == 'GET' and request.url.path == '/api/v1/products/manual:987654321'
            assert request.headers['Authorization'] == 'Bearer read-only'
            return httpx.Response(200, json=data)
        def run(handler=library):
            return asyncio.run(sync.sync_once(db, settings, transport=httpx.MockTransport(handler)))
        monkeypatch.setattr(sync, 'download_image', lambda u: u.split('/')[-1].encode())
        yield SimpleNamespace(**locals())
    sync._digest.cache_clear()


def test_sync_preserves_receipt_projection_transfer_and_restart(saved, tmp_path):
    s = saved
    assert s.run() == 3
    assert s.run(lambda _: pytest.fail('already synchronized')) == 0
    assert s.client.post(s.worker_sync, headers=s.worker, json=s.body).json()['acknowledged'] == [s.task]
    with s.db.session() as session:
        row = session.get(CapturedProduct, s.before['candidateId'])
        assert row.payload['mainImages'] == s.capture['mainImages']
        assert row.payload_sha256 == s.before['captureVersion']
        assert session.query(NativeCollectionReceipt).count() == 1
        draft = SimpleNamespace(payload={'skus':[dict(skuId=s.sku['skuId'], status='matched',
                supplierSkuId='s', salePrice='20.00', unitPrice='8.50')]})
        packet = make_product(session.get(Candidate, row.candidate_id), row, draft, None, 'b'*64, session)
        assert packet['edit']['mainImages'] == [cdn('cover'), cdn('shared')]
        assert packet['edit']['detailImages'] == [cdn('shared'), cdn('detail')]
        assert packet['edit']['specStructure']['groups'][0]['values'][0]['url'] == cdn('shared')
        assert packet['transferRef']['captureVersion'] == s.before['captureVersion']
    again, headers = make_app(tmp_path)
    with TestClient(again) as client:
        assert client.get(s.path, headers=headers).json()['imageUrl'] == cdn('cover')
        for endpoint in ('/capture', '/sourcing/product'):
            product = client.get(s.path + endpoint, headers=headers).json()['product']
            assert product['mainImages'] == [cdn('cover'), cdn('shared')]
            assert product['detailImages'] == [cdn('shared'), cdn('detail')]
            assert product['skus'][0]['specs'][0]['image'] == cdn('shared')
        assert client.get(s.path + '/capture', headers=headers).json()['product']['skus'][0]['image'] == cdn('shared')


def test_queued_search_accepts_copy_and_original_without_duplicate(saved):
    s = saved
    api = s.path + '/sourcing/jobs'
    def submit(url):
        return s.client.post(api, headers=s.admin, json=dict(operation='search', imageUrl=url, skuId=s.sku['skuId']))
    job = submit(old('shared')).json()
    assert s.run() == 3
    assert submit(cdn('cover')).status_code == 409
    assert submit(cdn('shared')).json()['jobId'] == job['jobId']
    assert submit(old('shared')).json()['imageUrl'] == cdn('shared')
    worker = issue(s.client, s.admin, 'search', ['sourcing.worker'])
    claim = s.client.post('/api/v1/sourcing/worker/claim', headers=worker, json={'slotId': str(uuid4())}).json()
    assert claim['job']['jobId'] == job['jobId'] and claim['job']['imageUrl'] == cdn('shared')


@pytest.mark.parametrize('key', ['source_product_id', 'product_id', 'source_platform'])
def test_wrong_product_cannot_supply_images(saved, key):
    saved.data['product'][key] = 'different'
    assert saved.run() == 0


def test_missing_partial_and_recovery(saved, monkeypatch):
    s = saved
    assert s.run(lambda req: httpx.Response(503)) == 0
    def read(url):
        assert url in s.urls
        if url == cdn('cover'):
            raise ImageProcessingError('unavailable')
        return url.split('/')[-1].encode()
    monkeypatch.setattr(sync, 'download_image', read)
    s.data['images'].extend({'source_url':u} for u in ('https://other.invalid/a', old('detail'),
                             cdn('cover')+'?signed=1', cdn('cover').replace('.com/', '.com.invalid/')))
    assert s.run() == 1
    assert s.client.get(s.path, headers=s.admin).json()['imageUrl'] == old('cover')
    s.data['images'] = [{'source_url': u} for u in s.urls]
    monkeypatch.setattr(sync, 'download_image', lambda u: u.split('/')[-1].encode())
    assert s.run() == 2


def test_pending_or_changed_transfer_and_concurrent_writes(saved):
    s = saved
    with s.db.sessions.begin() as db:
        db.get(SourcingTransfer, s.before['candidateId']).product_id = None
    assert s.run(lambda _: pytest.fail('pending')) == 0
    with s.db.sessions.begin() as db:
        target = db.get(SourcingTransfer, s.before['candidateId'])
        target.product_id, target.capture_sha256 = 'manual:987654321', 'z'*64
    assert s.run(lambda _: pytest.fail('stale')) == 0
    with ThreadPoolExecutor(2) as ex:
        list(ex.map(lambda _: sync._save(s.db, {old('cover'): cdn('cover')}), range(2)))
    with s.db.session() as db:
        assert db.scalars(select(CaptureImageLink)).one().cdn_url == cdn('cover')


def test_empty_upgrade_rollback_then_prevent_losing_mapping(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'ops.db').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0035_capture_corrections')
    command.upgrade(config, 'head')
    command.downgrade(config, '0035_capture_corrections')
    command.upgrade(config, 'head')
    app, _ = make_app(tmp_path)
    with TestClient(app):
        sync._save(app.state.database, {old('cover'): cdn('cover')})
    with pytest.raises(RuntimeError, match='preserve verified'):
        command.downgrade(config, '0035_capture_corrections')
