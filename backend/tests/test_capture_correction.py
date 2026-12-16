"""Offline title/image repair through the actual API and native worker."""
from pathlib import Path
import time

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError

from app.reporting.models import ReportingOutbox
from app.selection.models import (CapturedProduct, CaptureCorrection, NativeCollectionReceipt,
                                  READY_GROUP_ID, SOURCE_GROUP_ID)
from app.sourcing.models import SourcingTransfer
from test_capture_images import create_job
from test_native_collector import issue, make_app, sample_capture


def incomplete(product_id):
    return {**sample_capture(product_id), 'title': None, 'mainImages': [],
            'attributes': [{'propertyId': '3127', 'name': '材质', 'values': ['塑料']}]}


def correction(product_id):
    return {'productId': product_id, 'title': '新标题', 'mainImages': ['https://image.invalid/a.jpg',
            'https://image.invalid/b.jpg'], 'source': 'guest-backfill', 'capturedAt': int(time.time()) - 120}


@pytest.fixture
def setup(tmp_path):
    app, admin = make_app(tmp_path)
    with TestClient(app) as client:
        original = incomplete('1234567890123456789')
        url, sync, worker, body, first = create_job(client, admin, original)
        assert client.post(sync, headers=worker, json=body).json()['acknowledged'] == [first]
        yield client, admin, url, sync, worker, body, correction(original['productId'])


def test_correction_after_failed_recapture_preserves_receipts_and_totals(setup):
    client, admin, url, sync, worker, body, patch = setup
    before = client.get(url + '/capture', headers=admin).json()
    endpoint = url + '/capture/correction'
    task = client.post(url + '/collection', headers=admin, json={'retry': True}).json()['taskId']
    assert client.post(endpoint, headers=admin, json=patch).status_code == 409
    assert client.post(sync, headers=worker, json={**body, 'reports': []}).json()['task']['taskId'] == task
    assert client.post(endpoint, headers=admin, json=patch).status_code == 409
    retry = {**body, 'reports': [{**body['reports'][0], 'taskId': task}]}
    assert client.post(sync, headers=worker, json=retry).json()['acknowledged'] == [task]
    assert client.get(url + '/collection', headers=admin).json()['itemStatus'] == 'failed'
    sessions = client.app.state.database.sessions
    with sessions() as session:
        events = session.query(ReportingOutbox).count()
    auth = issue(client, admin, '修正', ['collection.read', 'collection.submit'], [READY_GROUP_ID])
    answer = client.post(endpoint, headers=auth, json=patch)
    assert answer.status_code == 200
    current = answer.json()
    assert not current['replayed'] and not current['missingFields']
    assert current['filledFields'] == ['title', 'mainImages']
    assert client.post(endpoint, headers=auth, json=patch).json() == {**current, 'replayed': True}
    for original in (body, retry):
        replay = client.post(sync, headers=worker, json=original)
        assert replay.json()['acknowledged'] == [original['reports'][0]['taskId']]
    after = client.get(url + '/capture', headers=auth).json()
    assert before['capturedAt'] == after['capturedAt']
    assert before['captureVersion'] != after['captureVersion'] == current['captureVersion']
    assert after['product'] == {**before['product'], 'title': patch['title'], 'mainImages': patch['mainImages']}
    sourcing = client.get(url + '/sourcing/product', headers=admin).json()['product']
    for key in ('title', 'mainImages'):
        assert sourcing[key] == current[key] == patch[key]
    status = client.get(url, headers=admin).json()
    assert status['groupId'] == READY_GROUP_ID and status['processingStatus'] == 'waiting_sourcing'
    assert status['collection']['itemStatus'] == 'saved' and status['collection']['productLibraryId'] is None
    assert status['captureTitle'] == patch['title'] and status['imageUrl'] == patch['mainImages'][0]
    with sessions() as session:
        receipt = session.scalars(select(CaptureCorrection)).one()
        assert receipt.actor_id != 'admin' and len(receipt.actor_id) == 32
        assert receipt.source == patch['source'] and receipt.captured_at == patch['capturedAt']
        assert receipt.previous_fields == {'title': None, 'mainImages': []}
        assert receipt.before_sha256 == before['captureVersion'] and receipt.after_sha256 == after['captureVersion']
        assert session.scalar(select(CapturedProduct)).original_payload_sha256 == before['captureVersion']
        assert session.query(ReportingOutbox).count() == events
        assert session.query(NativeCollectionReceipt).count() == 2
    assert client.post(url + '/collection', headers=admin, json={'retry': True}).status_code == 409
    assert client.patch(url + '/group', headers=admin, json={'groupId': SOURCE_GROUP_ID}).status_code == 200
    assert client.post(endpoint, headers=auth, json=patch).status_code == 404


@pytest.mark.parametrize('key,other', [('title', 'mainImages'), ('mainImages', 'title')])
def test_no_overwrite_even_if_other_field_empty(setup, key, other):
    client, admin, url, _, _, _, patch = setup
    endpoint = url + '/capture/correction'
    first = {k: v for k, v in patch.items() if k != other}
    second = {k: v for k, v in patch.items() if k != key}
    assert client.post(endpoint, headers=admin, json=first).json()['missingFields'] == [other]
    for attempt in (patch, {**patch, key: '改写' if key == 'title' else ['https://image.invalid/new']}):
        assert client.post(endpoint, headers=admin, json=attempt).status_code == 409
    assert client.get(url + '/collection', headers=admin).json()['missingFields'] == [other]
    assert client.post(endpoint, headers=admin, json=second).json()['missingFields'] == []
    assert client.post(endpoint, headers=admin, json=first).json()['replayed'] is True
    with client.app.state.database.sessions() as session:
        assert session.query(CaptureCorrection).count() == 2


def test_reject_invalid_identity_extra_fields_and_scope(setup):
    client, admin, url, _, worker, _, patch = setup
    endpoint = url + '/capture/correction'
    before = client.get(url + '/capture', headers=admin).json()
    for auth in (worker, issue(client, admin, '只读', ['collection.read']),
                 issue(client, admin, '只提交', ['collection.submit'])):
        assert client.post(endpoint, headers=auth, json=patch).status_code == 403
    other = issue(client, admin, '异组', ['collection.read', 'collection.submit'], [SOURCE_GROUP_ID])
    assert client.post(endpoint, headers=other, json=patch).status_code == 404
    assert client.post(endpoint, headers=admin, json={**patch, 'productId': '567890'}).status_code == 409
    for data in ({'title': ' '}, {'title': 'a\x00b'}, {'title': None}, {'mainImages': []}, {'mainImages': ['http://image.invalid/a']},
                 {'mainImages': ['https://image.invalid/a?token=hidden']}, {'skus': []}, {'groupId': SOURCE_GROUP_ID},
                 {'productId': 1234567890123456789}, {'capturedAt': int(time.time()) * 1000}):
        assert client.post(endpoint, headers=admin, json={**patch, **data}).status_code == 422
    assert client.post(endpoint, headers=admin, json={k: patch[k] for k in ('productId','source','capturedAt')}).status_code == 422
    assert client.get(url + '/capture', headers=admin).json() == before
    with client.app.state.database.sessions.begin() as session:
        assert session.query(CaptureCorrection).count() == 0
        row = session.scalar(select(CapturedProduct))
        row.payload = {**row.payload, 'productId': '567890'}
    assert client.post(endpoint, headers=admin, json=patch).status_code == 409


@pytest.mark.parametrize('product_id', [None, 'already-transferred'])
def test_transfers_stay_locked(setup, product_id):
    client, admin, url, _, _, _, patch = setup
    before = client.get(url + '/capture', headers=admin).json()
    with client.app.state.database.sessions.begin() as session:
        session.add(SourcingTransfer(candidate_id=before['candidateId'], capture_sha256=before['captureVersion'],
                                     draft_sha256='a'*64, updated_at=1, product_id=product_id))
    assert client.post(url + '/capture/correction', headers=admin, json=patch).status_code == 409
    assert client.get(url + '/capture', headers=admin).json() == before


def test_later_main_image_and_terminal_state_are_not_overwritten(setup):
    client, admin, url, _, _, _, patch = setup
    with client.app.state.database.sessions.begin() as session:
        row = session.scalar(select(CapturedProduct))
        row.payload = {**row.payload, 'mainImages': ['', 'https://image.invalid/existing.jpg']}
    assert client.post(url + '/capture/correction', headers=admin, json=patch).status_code == 409
    assert client.get(url + '/capture', headers=admin).json()['product']['title'] is None
    rejected = client.patch(url + '/source', headers=admin, json={'status': 'rejected'})
    assert rejected.status_code == 200
    title_only = {k: v for k, v in patch.items() if k != 'mainImages'}
    assert client.post(url + '/capture/correction', headers=admin, json=title_only).status_code == 409


def test_audit_failure_rolls_back_then_same_request_succeeds(setup):
    client, admin, url, _, _, _, patch = setup
    before = client.get(url + '/capture', headers=admin).json()
    engine = client.app.state.database.engine
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TRIGGER reject_audit BEFORE INSERT ON ops_capture_corrections "
                           "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END")
    with pytest.raises(IntegrityError):
        client.post(url + '/capture/correction', headers=admin, json=patch)
    assert client.get(url + '/capture', headers=admin).json() == before
    with engine.begin() as db:
        db.exec_driver_sql('DROP TRIGGER reject_audit')
    result = client.post(url + '/capture/correction', headers=admin, json=patch).json()
    assert not result['replayed'] and not result['missingFields']


def test_upgrade_and_rollback_preserve_capture_and_correction_receipt(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'migration.db').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0034_warehouse_runs')
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO ops_candidates (id,platform,product_id,category_path,group_id,"
                          "source_status,selected_at,updated_at) SELECT 'c','douyin','12345','[]',id,'pending',1,1"
                          " FROM ops_groups WHERE purpose='ready' LIMIT 1"))
        conn.execute(text("INSERT INTO ops_native_collection_jobs (id,candidate_id,task_id,state,item_status,"
                          "created_at,updated_at) VALUES ('j','c','t','completed','saved',1,1)"))
        conn.execute(text("INSERT INTO ops_captured_products (candidate_id,submission_id,payload,payload_sha256,"
                          "captured_at) VALUES ('c','j','{}','v',1)"))
    command.upgrade(config, 'head')
    command.downgrade(config, '0034_warehouse_runs')
    command.upgrade(config, 'head')
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT payload_sha256 FROM ops_captured_products")) == 'v'
        conn.execute(CaptureCorrection.__table__.insert().values(candidate_id='c', request_sha256='d'*64,
            product_id='12345', actor_id='admin', source='guest-backfill', previous_fields={'title': None},
            captured_at=1, recorded_at=2, before_sha256='v', after_sha256='b'*64))
    with pytest.raises(RuntimeError, match='audit must be preserved'):
        command.downgrade(config, '0034_warehouse_runs')
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM ops_capture_corrections")) == 1
    engine.dispose()
