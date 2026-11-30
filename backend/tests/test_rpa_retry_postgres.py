"""Exercise concurrent retry receipts only against the isolated CI database."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import secrets
from threading import Barrier
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.main import create_app
from app.rpa_queue.models import RpaRetryReceipt, RpaTask
from app.rpa_queue.service import enqueue
from app.selection.models import SelectionDispatch
from test_sourcing_postgres import sourcing_database_url


def test_concurrent_retry_acknowledgements_are_idempotent(tmp_path, sourcing_database_url):
    settings = Settings(database_url=sourcing_database_url, state_dir=tmp_path,
                        admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40))
    app = create_app(settings)
    device, dispatch = str(uuid4()), str(uuid4())
    token = secrets.token_urlsafe(40)
    with TestClient(app) as client:
        app.state.settings = replace(settings, direct_rpa_enabled=True, center_origin='https://center.test')
        app.state.center_transport = httpx.MockTransport(lambda _request: httpx.Response(
            200, headers={'Cache-Control': 'no-store'}, json={'device_id': device, 'device_enabled': True}))
        with app.state.database.sessions.begin() as session:
            row = SelectionDispatch(id=dispatch, device_id=device, local_shop_id='local-a',
                platform_shop_id='123', operation='categories', request={'correlation_id': dispatch, 'operation': 'categories'},
                state='pending', created_at=1, updated_at=1)
            session.add(row)
            task = enqueue(session, kind='selection', dispatch_id=dispatch, device_id=device,
                local_shop_id='local-a', platform_shop_id='123', request=dict(row.request))
            row.center_task_id = task.id
            task_id = task.id
        headers = {'Authorization': f'Bearer {token}', 'X-Device-ID': device}
        claimed = client.post('/internal/worker/v1/direct/claim', headers=headers).json()
        assert claimed['task_id'] == task_id and claimed['direct_attempt'] == 1
        headers['X-Operations-Attempt'] = '1'
        failure = {'status': 'failed', 'result': {'kind': 'douyin.compass_selection'},
                   'error_code': 'SIGNER_UNAVAILABLE', 'error_message': '暂不可用'}
        barrier = Barrier(8)

        def report():
            barrier.wait(timeout=10)
            return client.post(f'/internal/worker/v1/direct/{task_id}/result', headers=headers, json=failure)

        with ThreadPoolExecutor(max_workers=8) as pool:
            responses = [future.result(timeout=20) for future in [pool.submit(report) for _ in range(8)]]
        assert all(response.status_code == 200 for response in responses)
        assert len({response.json()['payload_sha256'] for response in responses}) == 1
        with app.state.database.sessions() as session:
            assert session.get(RpaTask, task_id).state == 'pending'
            assert len(session.scalars(select(RpaRetryReceipt)).all()) == 1
            assert session.get(SelectionDispatch, dispatch).state == 'pending'
