from dataclasses import replace
import secrets
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest

from app.rpa_queue.models import RpaTask
from app.rpa_queue.service import enqueue
from app.selection.models import CapturedProduct, NativeCollectionJob
from app.sourcing.models import SourcingJob
from test_sourcing import candidate, setup_app


DIRECT = '/internal/worker/v1/direct'
IMAGE = 'https://p3-item.ecombdimg.com/sample.jpg'
OFFER = '1122334455'
SKU = '5556667778'
SHOP = '100001'
SEARCH = {'operation': 'search', 'found': 1, 'offers': [
    {'offerId': OFFER, 'rank': 1, 'title': '测试', 'image': None, 'skus': [
        {'skuId': SKU, 'specId': 'abc', 'spec': '白色', 'unitFen': 222, 'image': None}]}]}
QUOTE = {'operation': 'preview', 'offerId': OFFER, 'skuId': SKU, 'specId': 'abc',
         'region': '445202', 'quantity': 1, 'unitFen': 222, 'totalFen': 472, 'shippingFen': 250,
         'priceChanged': False}


@pytest.fixture
def site(tmp_path, request):
    postgres = getattr(request, 'param', None) == 'postgres'
    if postgres:
        from app.config import Settings
        from app.main import create_app
        settings = Settings(database_url=request.getfixturevalue('sourcing_database_url'), state_dir=tmp_path,
            admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40),
            product_library_origin='https://pdc.example.test')
        app = create_app(settings)
        admin = {'Authorization':'Bearer ' + settings.admin_token}
    else:
        app, admin, _ = setup_app(tmp_path)
    device = str(uuid4())
    app.state.center_transport = httpx.MockTransport(lambda _: httpx.Response(200,
        headers={'cache-control': 'no-store'}, json={'device_id': device, 'device_enabled': True}))
    with TestClient(app) as client:
        app.state.settings = replace(app.state.settings, native_workstation_operations_enabled=True,
            direct_rpa_enabled=True, center_origin='https://center.test')
        if postgres:
            from app.selection.models import Group
            with app.state.database.sessions.begin() as s:
                s.query(Group).one().purpose = 'sourcing'
        cid, group = candidate(client, admin, legacy=False)
        prefix = f'/api/v1/candidates/{cid}/sourcing/jiancent'
        sub = str(uuid4())
        with app.state.database.sessions.begin() as session:
            session.add(NativeCollectionJob(id=sub, candidate_id=cid, task_id=uuid4().hex,
                state='completed', item_status='saved', created_at=1, updated_at=1))
            session.flush()
            session.add(CapturedProduct(candidate_id=cid, submission_id=sub, payload_sha256='a'*64,
                captured_at=1, payload={'productId': '123456789', 'title': '测试',
                    'mainImages': [IMAGE], 'skus': [{'skuId': 'white', 'specs': [{'value': '白色'}]},
                                                  {'skuId': 'blue', 'specs': [{'value': '蓝色'}]}]}))
        body = {'operation': 'search', 'skuId': 'white', 'requestId': str(uuid4())}
        assert client.post(prefix, headers=admin, json=body).status_code == 404
        app.state.settings = replace(app.state.settings, jiancent_shadow_target=f'{device}/local/{SHOP}')
        worker = {'X-Device-ID': device, 'Authorization': 'Bearer ' + secrets.token_urlsafe(40),
                  'X-Executor-Kind': 'workstation', 'X-Workstation-Instance': str(uuid4()),
                  'X-Workstation-Generation': '1', 'X-Jiancent-Shadow-Shop': SHOP}
        yield client, prefix, admin, worker, body, cid, group
        with app.state.database.sessions.begin() as s:
            assert s.query(SourcingJob).count() == 0
            assert s.get(CapturedProduct, cid).payload['skus'][0] == {'skuId': 'white', 'specs': [{'value': '白色'}]}


def send(client, worker, task, payload):
    return client.post(f'{DIRECT}/{task["task_id"]}/result', json=payload,
                       headers={**worker, 'X-Operations-Attempt': str(task['direct_attempt'])})


def start(site):
    client, url, admin, worker, body, *_ = site
    response = client.post(url, json=body, headers=admin)
    assert response.status_code == 202, response.text
    tid = response.json()['taskId']
    claimed = client.post(DIRECT + '/claim', headers=worker).json()
    assert claimed['task_id'] == tid and claimed['skill_id'] == 'douyin.jiancent'
    assert claimed['input']['img'] == IMAGE and claimed['input']['skuSpec'] == '白色'
    return claimed


def test_scoped_claim_idempotent_and_conflicts(site):
    client, url, admin, worker, body, cid, group = site
    token = client.post('/api/v1/tokens', headers=admin, json={'name': 'source',
        'permissions': ['candidate.source'], 'groupIds': [group]}).json()['token']
    assert client.post(url, headers={'Authorization': 'Bearer ' + token}, json=body).status_code == 403
    task = client.post(url, json=body, headers=admin).json()
    assert client.post(url, json=body, headers=admin).json() == task
    assert client.post(url, json=dict(body, skuId='blue'), headers=admin).status_code == 409
    assert client.post(url, json=dict(body, img='https://untrusted.test'), headers=admin).status_code == 422
    for headers in [{k: v for k, v in worker.items() if k != 'X-Jiancent-Shadow-Shop'},
                    {**worker, 'X-Jiancent-Shadow-Shop': '100002'},
                    {k: v for k, v in worker.items() if not k.startswith(('X-Executor', 'X-Workstation'))}]:
        assert client.post(DIRECT + '/claim', headers=headers).status_code == 204
    claim = start(site)
    data = {'status': 'success', 'result': SEARCH}
    ack = send(client, worker, claim, data)
    assert ack.status_code == 200 and send(client, worker, claim, data).json() == ack.json()
    assert send(client, worker, claim, dict(data, result={})).status_code == 409
    assert client.get(url + '/' + task['taskId'], headers=admin).json()['receipt'] == SEARCH


@pytest.mark.parametrize('changed', [{}, {'shippingFen': 0}, {'region': 'wrong'}, {'offerId': '99999'},
                                     {'skuId': '99999'}, {'quantity': 2}, {'totalFen': '472'},
                                     {'unitFen': 999, 'totalFen': 1249, 'priceChanged': True}])
def test_preview_validates_parent_and_fen(site, changed):
    client, url, admin, worker, *_ = site
    first = start(site)
    tid = first['task_id']
    request = {'operation': 'preview', 'requestId': str(uuid4()), 'searchId': tid, 'offerId': OFFER, 'skuId': SKU}
    assert client.post(url, headers=admin, json=request).status_code == 409
    assert send(client, worker, first, {'status': 'success', 'result': SEARCH}).status_code == 200
    assert client.post(url, headers=admin, json=dict(request, skuId='99999')).status_code == 409
    assert client.post(url, headers=admin, json=dict(request, unitFen=1)).status_code == 422
    second = client.post(url, headers=admin, json=request).json()['taskId']
    claim = client.post(DIRECT + '/claim', headers=worker).json()
    assert claim['task_id'] == second and claim['input']['specId'] == 'abc'
    quote = {**QUOTE, **changed}
    assert send(client, worker, claim, {'status': 'success', 'result': quote}).status_code == 200
    result = client.get(url + '/' + second, headers=admin).json()
    assert result['state'] == 'done'
    assert result['receipt'] == (quote if not changed or changed.get('priceChanged') else {'error': 'JC_RECEIPT_INVALID'})


@pytest.mark.parametrize('case', ['changed', 'cooldown', 'expired', 'duplicate'])
def test_no_stale_results_or_automatic_reopen(site, case):
    client, url, admin, worker, body, cid, _ = site
    claim = start(site)
    tid = claim['task_id']
    payload = {'status': 'success', 'result': SEARCH}
    if case == 'changed':
        with client.app.state.database.sessions.begin() as s:
            s.get(CapturedProduct, cid).payload_sha256 = 'b' * 64
        error = 'CAPTURE_CHANGED'
    elif case == 'expired':
        with client.app.state.database.sessions.begin() as s:
            s.get(RpaTask, tid).lease_until = 1
        error = 'JC_LEASE_EXPIRED'
        assert client.post(DIRECT + '/claim', headers=worker).status_code == 204
    elif case == 'duplicate':
        payload['result'] = dict(SEARCH, offers=SEARCH['offers'] * 2)
        error = 'JC_RECEIPT_INVALID'
    else:
        payload = {'status': 'failed', 'error_code': 'JC_COOLDOWN', 'error_message': 'unconfirmed'}
        error = 'JC_COOLDOWN'
    if case != 'expired':
        assert send(client, worker, claim, payload).status_code == 200
    view = client.get(url + '/' + tid, headers=admin).json()
    assert view['state'] == 'done' and view['receipt'] == {'error': error}


def test_pending_comparison_never_heads_operational_queue(site):
    client, url, admin, worker, body, *_ = site
    shadow = client.post(url, json=body, headers=admin).json()['taskId']
    with client.app.state.database.sessions.begin() as s:
        s.get(RpaTask, shadow).created_at = 1
        live = enqueue(s, kind='selection', device_id=worker['X-Device-ID'], dispatch_id=str(uuid4()),
                       local_shop_id='local', platform_shop_id=SHOP, request={'correlation_id': str(uuid4())}).id
    assert client.post(DIRECT + '/claim', headers=worker).json()['task_id'] == live
