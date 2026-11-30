"""Exercise the actual RPA execution client against the Operations API."""
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from app.rpa_queue.service import enqueue
from app.selection.models import SelectionDispatch
from app.store_products.models import StoreDispatch, StoreSync
from test_foundation import context


def test_actual_worker_client_claims_and_returns_both_task_types(context, tmp_path):
    root = os.environ.get('OPS_TEST_WORKER_ROOT')
    if not root:
        pytest.skip('需要显式指定隔离 Worker 源码目录')
    worker_root = Path(root).resolve()
    assert (worker_root / 'app' / 'client.py').is_file()
    client, app, _admin, settings = context
    device, selection_id, store_id, sync_id = (str(uuid4()) for _ in range(4))
    token = 'synthetic_' + 'x' * 48
    app.state.settings = replace(settings, direct_rpa_enabled=True, center_origin='https://center.test')
    app.state.center_transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={'Cache-Control': 'no-store'}, json={'device_id': device, 'device_enabled': True}))
    with app.state.database.sessions.begin() as session:
        selection = SelectionDispatch(id=selection_id, device_id=device, local_shop_id='a',
            platform_shop_id='123', operation='categories', request={'operation': 'categories',
            'correlation_id': selection_id}, state='pending', created_at=1, updated_at=1)
        session.add(selection)
        task = enqueue(session, kind='selection', dispatch_id=selection_id, device_id=device,
            local_shop_id='a', platform_shop_id='123', request=selection.request)
        selection.center_task_id = task.id
        session.add(StoreSync(id=sync_id, request_key=str(uuid4()), device_id=device, local_shop_id='b',
            platform_shop_id='456', state='running', created_at=1, updated_at=1))
        session.flush()
        dispatch = StoreDispatch(id=store_id, sync_id=sync_id, product_state='on_sale', page=0,
                                 attempt=1, state='pending', created_at=1, updated_at=1)
        session.add(dispatch)
        task = enqueue(session, kind='store', dispatch_id=store_id, device_id=device, local_shop_id='b',
            platform_shop_id='456', request={'operation': 'list', 'correlation_id': store_id,
            'sync_id': sync_id, 'state': 'on_sale', 'page': 0, 'page_size': 20})
        dispatch.center_task_id = task.id

    exchanges = []
    class Bridge(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get('Content-Length', '0')))
            response = client.post(self.path, content=body, headers={
                key: value for key, value in self.headers.items() if key.lower() in
                {'authorization', 'x-device-id', 'x-operations-attempt', 'content-type'}})
            exchanges.append((self.path, response.status_code))
            self.send_response(response.status_code)
            for key, value in response.headers.items():
                if key.lower() in {'content-type', 'cache-control'}:
                    self.send_header(key, value)
            self.end_headers()
            self.wfile.write(response.content)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Bridge)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    script = r'''
import asyncio, os
from pathlib import Path
from uuid import UUID
import httpx
from app.client import WorkerApiClient
from app.config import WorkerSettings

def relay(request):
    path = request.url.path.removeprefix('/operations')
    with httpx.Client(trust_env=False) as client:
        response = client.post('http://127.0.0.1:' + os.environ['TEST_PORT'] + path,
                               headers=dict(request.headers), content=request.content, timeout=10)
    return httpx.Response(response.status_code, headers=response.headers, content=response.content)

def no_center(_request):
    raise AssertionError('the center task API must not be called')

async def run():
    settings = WorkerSettings(server_url='https://center.test', device_id=UUID(os.environ['TEST_DEVICE']),
        device_token=os.environ['TEST_TOKEN'], operations_direct_origin='https://ops.test/operations',
        runtime_root=Path(os.environ['TEST_ROOT']))
    async with httpx.AsyncClient(transport=httpx.MockTransport(no_center)) as center, \
               httpx.AsyncClient(transport=httpx.MockTransport(relay)) as operations:
        api = WorkerApiClient(settings, client=center, operations_direct_client=operations)
        seen = set()
        for _ in range(2):
            task = await api.claim_operations_direct()
            assert task is not None
            await api.renew(task.task_id)
            if task.skill_id == 'douyin.compass_selection':
                await api.deliver_operations_direct(task.task_id, attempt=task.direct_attempt, status='success',
                    result={'kind': task.skill_id, 'operation': 'categories', 'platform_shop_id': '123',
                            'data': {'items': []}}, error_code=None, error_message=None)
            else:
                await api.deliver_operations_direct(task.task_id, attempt=task.direct_attempt, status='failed',
                    result=None, error_code='PLATFORM_REQUEST_FAILED', error_message='failed')
            seen.add(task.skill_id)
        assert seen == {'douyin.compass_selection', 'douyin.merchant_products'}
asyncio.run(run())
'''
    env = dict(os.environ, TEST_PORT=str(server.server_port), TEST_DEVICE=device, TEST_TOKEN=token,
               TEST_ROOT=str(tmp_path / 'runtime'), PYTHONDONTWRITEBYTECODE='1')
    try:
        result = subprocess.run([sys.executable, '-c', script], cwd=worker_root, env=env,
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, (result.stderr, exchanges)
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
    with app.state.database.sessions() as session:
        assert session.get(SelectionDispatch, selection_id).state == 'success'
        assert session.get(StoreDispatch, store_id).state == 'failed'
        assert len(session.scalars(select(StoreDispatch).where(StoreDispatch.sync_id == sync_id)).all()) == 2
