"""Exercise an Operations claim through a separately built, signed test skill host.

The executable and key are generated only for this test and are never released.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
from queue import Queue
import subprocess
from threading import Thread
from uuid import uuid4
import zipfile

import httpx
import pytest
from sqlalchemy import select

from app.rpa_queue.models import RpaTask
from app.selection.models import SelectionDispatch
from test_foundation import context
from test_rpa_direct_queue import _prepared
from dataclasses import replace


@pytest.mark.skipif(not os.environ.get('NATIVE_SYNTHETIC_HOST'), reason='test-only frozen host not configured')
def test_native_claim_signed_host_and_idempotent_exact_receipt(context, tmp_path):
    from cryptography.hazmat.primitives import serialization

    client, app, device, token, task_id = _prepared(context)
    app.state.settings = replace(app.state.settings, native_workstation_operations_enabled=True)
    app.state.center_transport = httpx.MockTransport(lambda _request: httpx.Response(
        200, headers={'Cache-Control': 'no-store'}, json={'device_id': device, 'device_enabled': True}))
    headers = {'Authorization': f'Bearer {token}', 'X-Device-ID': device,
               'X-Executor-Kind': 'workstation', 'X-Workstation-Instance': str(uuid4()),
               'X-Workstation-Generation': '1'}
    claim = client.post('/internal/worker/v1/direct/claim', headers=headers)
    assert claim.status_code == 200
    task = claim.json()
    assert task['task_id'] == task_id
    assert client.post('/internal/worker/v1/direct/claim', headers=headers).status_code == 204

    root = tmp_path / 'runtime' / 'workstation-capability-packages'
    (root / 'archives').mkdir(parents=True)
    code = b'''from app.contracts import ExecutionResult, ExecutionStatus\nSKILL_ID="douyin.compass_selection"\nINPUT_SCHEMA={"type":"object"}\nasync def execute(host, task):\n return ExecutionResult(status=ExecutionStatus.SUCCESS,result={"kind":SKILL_ID,"operation":"categories","platform_shop_id":"123","data":{"items":[],"large":9007199254740993123}})\n'''
    archive = tmp_path / 'test-skill.zip'
    with zipfile.ZipFile(archive, 'w') as output:
        output.writestr('capability.py', code)
    content = archive.read_bytes()
    sha = hashlib.sha256(content).hexdigest()
    (root / 'archives' / f'{sha}.zip').write_bytes(content)
    package = root / 'packages' / sha
    package.mkdir(parents=True)
    (package / 'capability.py').write_bytes(code)
    manifest = {'schema_version': 1, 'sequence': 1, 'packages': [{'skill_id': 'douyin.compass_selection',
        'version': '1.1.0', 'entrypoint': 'capability.py', 'host_api_version': 1,
        'sha256': sha, 'size': len(content)}]}
    raw = json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()
    key = serialization.load_pem_private_key(Path(os.environ['NATIVE_SYNTHETIC_KEY']).read_bytes(), password=None)
    (root / 'active.json').write_text(json.dumps({'manifest': base64.b64encode(raw).decode(),
        'signature': base64.b64encode(key.sign(raw)).decode()}), encoding='utf-8')
    env = {name: value for name, value in os.environ.items() if not name.upper().startswith('WORKER_')}
    env.update({'WORKER_SERVER_URL': 'https://synthetic.invalid', 'WORKER_DEVICE_ID': device,
        'WORKER_DEVICE_TOKEN': 'synthetic-' + 'x' * 48, 'WORKER_RUNTIME_ROOT': str(root.parent),
        'APPDATA': str(tmp_path)})
    process = subprocess.Popen([os.environ['NATIVE_SYNTHETIC_HOST'], '--native-capability-host'],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=tmp_path, env=env,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    try:
        assert process.stdin and process.stdout
        process.stdin.write(json.dumps({'id': 'run-1', 'action': 'run', 'task': task}).encode() + b'\n')
        process.stdin.flush()
        replies = Queue()
        Thread(target=lambda: replies.put(process.stdout.readline()), daemon=True).start()
        response = json.loads(replies.get(timeout=25))
        assert response['ok'] is True
        body = base64.b64decode(response['body_base64'])
        assert json.loads(body)['result']['data']['large'] == 9007199254740993123
        result_headers = {**headers, 'X-Operations-Attempt': str(task['direct_attempt']),
                          'Content-Type': 'application/json'}
        url = f'/internal/worker/v1/direct/{task_id}/result'
        first = client.post(url, headers=result_headers, content=body)
        assert first.status_code == 200 and first.json()['accepted'] is True
        assert client.post(url, headers=result_headers, content=body).json() == first.json()
        with app.state.database.sessions() as session:
            assert session.get(RpaTask, task_id).state == 'done'
            result = session.scalar(select(SelectionDispatch)).result
            assert result['data']['large'] == 9007199254740993123
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
