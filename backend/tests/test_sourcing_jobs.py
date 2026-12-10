import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from app.selection.models import CapturedProduct, NativeCollectionJob
from app.sourcing.models import SourcingJob
from test_sourcing import candidate, setup_app


@pytest.mark.parametrize('failure', ['VERIFICATION_REQUIRED', 'SESSION_EXPIRED', 'NO_AVAILABLE_ACCOUNT'])
def test_verification_waits_for_fresh_local_session_and_resumes_same_job(tmp_path, monkeypatch, failure):
    from app.sourcing import jobs, presence
    now = [2_000_000_000]
    clock = SimpleNamespace(time=lambda: now[0])
    monkeypatch.setattr(jobs, 'time', clock)
    monkeypatch.setattr(presence, 'time', clock)
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        candidate_id, group = candidate(client, admin)
        submission = str(uuid4())
        with app.state.database.sessions.begin() as session:
            session.add(NativeCollectionJob(id=submission, candidate_id=candidate_id, task_id=uuid4().hex,
                state='completed', item_status='saved', created_at=1, updated_at=1))
            session.flush()
            session.add(CapturedProduct(candidate_id=candidate_id, submission_id=submission,
                payload_sha256='a'*64, captured_at=1, payload={'productId':'123456789',
                    'mainImages':['https://images.example.test/main.jpg'], 'skus':[]}))
        token = client.post('/api/v1/tokens', headers=admin, json={'name':'worker',
            'permissions':['sourcing.worker'], 'groupIds':[group]}).json()['token']
        worker = {'Authorization':'Bearer ' + token}
        installation, slot, account = str(uuid4()), str(uuid4()), str(uuid4())
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing/jobs'
        request = {'operation':'search'}
        job = client.post(prefix, headers=admin, json=request).json()
        claim_url = '/api/v1/sourcing/worker/claim'
        claimed = client.post(claim_url, headers=worker, json={'slotId':slot}).json()['job']
        report_url = '/api/v1/sourcing/worker/jobs/' + job['jobId'] + '/result'
        report = {'slotId':slot, 'leaseId':claimed['leaseId'], 'status':'failed', 'errorCode':failure}
        assert client.post(report_url, headers=worker, json=report).json() == {'acknowledged':True}
        assert client.post(report_url, headers=worker, json=report).json() == {'acknowledged':True}
        waiting = client.get(prefix+'/'+job['jobId'], headers=admin).json()
        expected_attempts = 0 if failure == 'NO_AVAILABLE_ACCOUNT' else 1
        assert waiting['state'] == 'queued' and waiting['waitingReason'] == failure and waiting['attempts'] == expected_attempts
        assert client.post(prefix, headers=admin, json=request).json()['jobId'] == job['jobId']
        assert client.post(claim_url, headers=worker, json={'slotId':slot}).json()['job'] is None

        # A blocked job must not prevent independent queued jobs from running.
        other = client.post(prefix, headers=admin, json={'operation':'detail','offerId':'123456789'}).json()
        next_job = client.post(claim_url, headers=worker, json={'slotId':slot}).json()['job']
        assert next_job['jobId'] == other['jobId']
        assert client.post('/api/v1/sourcing/worker/jobs/'+other['jobId']+'/result', headers=worker,
            json={'slotId':slot,'leaseId':next_job['leaseId'],'status':'failed','errorCode':'PLATFORM_PAGE_TIMEOUT'}).status_code == 200
        assert client.get(prefix+'/'+other['jobId'], headers=admin).json()['state'] == 'failed'

        now[0] += 61
        body = {'installationId':installation, 'deviceName':'test', 'appVersion':'0.1.15', 'accounts':[
            {'accountId':account, 'name':'test', 'sessionStatus':'needs_verification',
             'sessionCheckedAt':now[0], 'workStatus':'idle'}]}
        presence_url = '/api/v1/sourcing/worker/presence'
        assert client.put(presence_url, headers=worker, json=body).status_code == 204
        claim = {'slotId':slot, 'installationId':installation}
        assert client.post(claim_url, headers=worker, json=claim).json()['job'] is None
        body['accounts'][0].update(sessionStatus='valid', sessionCheckedAt=now[0]-61)
        assert client.put(presence_url, headers=worker, json=body).status_code == 204
        assert client.post(claim_url, headers=worker, json=claim).json()['job'] is None
        body['accounts'][0]['sessionCheckedAt'] = now[0]
        assert client.put(presence_url, headers=worker, json=body).status_code == 204
        assert client.post(claim_url, headers=worker, json={'slotId':slot, 'installationId':str(uuid4())}).json()['job'] is None
        assert client.post(claim_url, headers=worker, json={'slotId':slot}).json()['job'] is None
        now[0] += 91
        assert client.post(claim_url, headers=worker, json=claim).json()['job'] is None
        body['accounts'][0]['sessionCheckedAt'] = now[0] + 1
        assert client.put(presence_url, headers=worker, json=body).status_code == 204
        assert client.post(claim_url, headers=worker, json=claim).json()['job'] is None
        body['accounts'][0]['sessionCheckedAt'] = now[0]
        assert client.put(presence_url, headers=worker, json=body).status_code == 204
        resumed = client.post(claim_url, headers=worker, json=claim).json()['job']
        assert resumed['jobId'] == job['jobId'] and resumed['attempts'] == expected_attempts + 1
        assert resumed['leaseId'] != claimed['leaseId'] and resumed['errorCode'] is None
        assert client.post(report_url, headers=worker, json=report).status_code == 404
        if failure == 'SESSION_EXPIRED':
            repeated = {'slotId':slot,'leaseId':resumed['leaseId'], 'status':'failed','errorCode':failure}
            assert client.post(report_url, headers=worker, json=repeated).status_code == 200
            now[0] += 61
            body['accounts'][0]['sessionCheckedAt'] = now[0]
            assert client.put(presence_url, headers=worker, json=body).status_code == 204
            final = client.post(claim_url, headers=worker, json=claim).json()['job']
            assert final['jobId'] == job['jobId'] and final['attempts'] == 3
            repeated['leaseId'] = final['leaseId']
            assert client.post(report_url, headers=worker, json=repeated).status_code == 200
            result = client.get(prefix+'/'+job['jobId'], headers=admin).json()
            assert result['state'] == 'failed' and result['errorCode'] == failure
            assert client.post(claim_url, headers=worker, json=claim).json()['job'] is None
        else:
            assert client.post(report_url, headers=worker, json={'slotId':slot,'leaseId':resumed['leaseId'],
                'status':'success','result':{'offers':[]}}).json() == {'acknowledged':True}
            assert client.get(prefix+'/'+job['jobId'], headers=admin).json()['state'] == 'success'


def test_ai_and_independent_account_worker_exchange_search_and_detail(tmp_path):
    app, admin, calls = setup_app(tmp_path)
    with TestClient(app) as client:
        candidate_id, group = candidate(client, admin)
        job_id = str(uuid4())
        with app.state.database.sessions.begin() as session:
            session.add(NativeCollectionJob(id=job_id, candidate_id=candidate_id, task_id=uuid4().hex,
                state='completed', item_status='saved', created_at=1, updated_at=1))
            session.flush()
            session.add(CapturedProduct(candidate_id=candidate_id, submission_id=job_id,
                payload_sha256='a'*64, captured_at=1, payload={'productId':'123456789',
                    'title':'测试商品','mainImages':['https://images.example.test/main.jpg'],
                    'skus':[{'skuId':'source-1','specs':[{'value':'白色'}]}]}))
        issued = client.post('/api/v1/tokens', headers=admin, json={'name':'1688 worker',
            'permissions':['sourcing.worker'], 'groupIds':[group]}).json()['token']
        worker = {'Authorization':'Bearer ' + issued}
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing/jobs'
        created = client.post(prefix, headers=admin, json={'operation':'search'}).json()
        assert created['state'] == 'queued'
        assert client.post(prefix, headers=admin, json={'operation':'search'}).json()['jobId'] == created['jobId']
        slot = str(uuid4())
        assert client.post('/api/v1/sourcing/worker/claim', headers=admin, json={'slotId':slot}).status_code == 403
        claimed = client.post('/api/v1/sourcing/worker/claim', headers=worker, json={'slotId':slot}).json()['job']
        assert claimed['jobId'] == created['jobId'] and claimed['imageUrl'].endswith('/main.jpg')
        assert client.post('/api/v1/sourcing/worker/claim', headers=worker, json={'slotId':slot}).json()['job']['leaseId'] == claimed['leaseId']
        report = {'slotId':slot, 'leaseId':claimed['leaseId'], 'status':'success', 'result':{'offers':[
            {'offerId':'123456789', 'title':'货源', 'imageUrl':'https://img.alicdn.com/a.jpg'}]}}
        result_url = '/api/v1/sourcing/worker/jobs/'+created['jobId']+'/result'
        assert client.post(result_url, headers=worker, json={**report, 'slotId':str(uuid4())}).status_code == 404
        assert client.post(result_url, headers=worker, json=report).json()['acknowledged'] is True
        assert client.post(result_url, headers=worker, json=report).json()['acknowledged'] is True
        assert client.post(result_url, headers=worker, json={**report, 'result':{'offers':[]}}).status_code == 409
        assert client.get(prefix+'/'+created['jobId'], headers=admin).json()['result'] == report['result']
        legacy_digest = hashlib.sha256(json.dumps({'status':'success', 'result':report['result'], 'errorCode':None},
            ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        with app.state.database.session() as session:
            assert session.get(SourcingJob, created['jobId']).result_sha256 == legacy_digest

        # New ranges stay attached to their own offer; unknown values stay unknown.
        search = client.post(prefix, headers=admin, json={'operation':'search'}).json()
        claimed = client.post('/api/v1/sourcing/worker/claim', headers=worker, json={'slotId':slot}).json()['job']
        assert claimed['jobId'] == search['jobId']
        new_report = {'slotId':slot, 'leaseId':claimed['leaseId'], 'status':'success', 'result':{'offers':[
            {'offerId':'123456789', 'title':'A', 'imageUrl':None,
             'monthlyDropshipText':'月代发900+', 'sevenDayDropshipText':'7天代发100内'},
            {'offerId':'987654321', 'title':'B', 'imageUrl':None,
             'monthlyDropshipText':'月代发100内', 'sevenDayDropshipText':'7天代发500+'},
            {'offerId':'111111111', 'title':'C', 'imageUrl':None,
             'monthlyDropshipText':None, 'sevenDayDropshipText':None},
        ]}}
        new_url = '/api/v1/sourcing/worker/jobs/'+search['jobId']+'/result'
        bad_offer = {**new_report['result']['offers'][0], 'monthlyDropshipText':900}
        assert client.post(new_url, headers=worker, json={**new_report, 'result':{'offers':[bad_offer]}}).status_code == 422
        bad_offer = {**new_report['result']['offers'][0], 'unexpected':True}
        assert client.post(new_url, headers=worker, json={**new_report, 'result':{'offers':[bad_offer]}}).status_code == 422
        assert client.post(new_url, headers=worker, json=new_report).json()['acknowledged'] is True
        assert client.post(new_url, headers=worker, json=new_report).json()['acknowledged'] is True
        assert client.get(prefix+'/'+search['jobId'], headers=admin).json()['result'] == new_report['result']

        detail = client.post(prefix, headers=admin, json={'operation':'detail','offerId':'123456789'}).json()
        claimed = client.post('/api/v1/sourcing/worker/claim', headers=worker, json={'slotId':slot}).json()['job']
        assert claimed['jobId'] == detail['jobId']
        detailed = {'slotId':slot,'leaseId':claimed['leaseId'],'status':'success','result':{
            'offerId':'123456789','title':'货源','imageUrls':['https://img.alicdn.com/a.jpg'],
            'priceSource':'dropship_selector','skus':[{'skuId':'s1','spec':'白色','unitPrice':'5.40','stock':1}]}}
        result_url = '/api/v1/sourcing/worker/jobs/'+detail['jobId']+'/result'
        assert client.post(result_url, headers=worker, json={**detailed, 'result':{
            **detailed['result'], 'offerId':'987654321'}}).status_code == 409
        assert client.post(result_url, headers=worker, json=detailed).status_code == 200
        assert client.post(result_url, headers=worker, json=detailed).status_code == 200
        old_result = client.get(prefix+'/'+detail['jobId'], headers=admin).json()['result']
        assert old_result == {'offerId':'123456789','title':'货源','imageUrls':['https://img.alicdn.com/a.jpg'],
            'onePiece':None,'douyinWaybill':None,'priceSource':'dropship_selector',
            'skus':[{'skuId':'s1','spec':'白色','imageUrl':None,'unitPrice':'5.40','stock':1}]}
        assert 'shipping' not in old_result['skus'][0] and 'shippingRegionCode' not in old_result
        old_digest = hashlib.sha256(json.dumps({'status':'success', 'result':old_result, 'errorCode':None},
            ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        with app.state.database.session() as session:
            assert session.get(SourcingJob, detail['jobId']).result_sha256 == old_digest

        detail = client.post(prefix, headers=admin, json={'operation':'detail','offerId':'987654321'}).json()
        claimed = client.post('/api/v1/sourcing/worker/claim', headers=worker, json={'slotId':slot}).json()['job']
        report = {'slotId':slot,'leaseId':claimed['leaseId'],'status':'success','result':{
            'offerId':'987654321','priceSource':'dropship_selector','shippingRegionCode':'445200',
            'skus':[{'skuId':'a','spec':'包邮','unitPrice':'2.83','shipping':'0'},
                    {'skuId':'b','spec':'另付','unitPrice':'1.15','shipping':'2.80'},
                    {'skuId':'c','spec':'未知','unitPrice':'1.20','shipping':None}]}}
        result_url = '/api/v1/sourcing/worker/jobs/'+detail['jobId']+'/result'
        assert client.post(result_url, headers=worker, json=report).status_code == 200
        assert client.post(result_url, headers=worker, json=report).status_code == 200
        stored = client.get(prefix+'/'+detail['jobId'], headers=admin).json()['result']
        assert stored['shippingRegionCode'] == '445200'
        assert [row['shipping'] for row in stored['skus']] == ['0', '2.80', None]
        assert not calls


def test_detail_accepts_independent_1688_offer_without_search(tmp_path):
    app, admin, calls = setup_app(tmp_path)
    with TestClient(app) as client:
        candidate_id, _ = candidate(client, admin)
        submission_id = str(uuid4())
        with app.state.database.sessions.begin() as session:
            session.add(NativeCollectionJob(id=submission_id, candidate_id=candidate_id, task_id=uuid4().hex,
                state='completed', item_status='saved', created_at=1, updated_at=1))
            session.flush()
            session.add(CapturedProduct(candidate_id=candidate_id, submission_id=submission_id,
                payload_sha256='a'*64, captured_at=1, payload={'productId':'123456789',
                    'mainImages':['https://images.example.test/main.jpg'], 'skus':[]}))
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing/jobs'
        created = client.post(prefix, headers=admin, json={'operation':'detail',
            'offerUrl':'https://detail.1688.com/offer/987654321.html?source=example'})
        assert created.status_code == 202
        assert created.json()['offerId'] == '987654321'
        assert client.post(prefix, headers=admin, json={
            'operation':'detail', 'offerId':'987654321'}).json()['jobId'] == created.json()['jobId']
        for invalid in [
            {'operation':'detail', 'offerUrl':'https://example.com/offer/987654321.html'},
            {'operation':'detail', 'offerUrl':'https://detail.1688.com.evil.test/offer/987654321.html'},
            {'operation':'detail', 'offerUrl':'http://detail.1688.com/offer/987654321.html'},
            {'operation':'detail', 'offerUrl':'https://detail.1688.com/offer/987654321.html', 'offerId':'123456789'},
            {'operation':'search', 'offerId':'987654321'},
            {'operation':'detail'},
        ]:
            assert client.post(prefix, headers=admin, json=invalid).status_code == 422
        assert client.post(prefix, json={'operation':'detail', 'offerId':'987654321'}).status_code == 401
        assert not calls


def test_search_can_target_each_captured_sku_without_changing_main_search(tmp_path):
    app, admin, calls = setup_app(tmp_path)
    with TestClient(app) as client:
        candidate_id, group = candidate(client, admin)
        submission_id = str(uuid4())
        with app.state.database.sessions.begin() as session:
            session.add(NativeCollectionJob(id=submission_id, candidate_id=candidate_id, task_id=uuid4().hex,
                state='completed', item_status='saved', created_at=1, updated_at=1))
            session.flush()
            session.add(CapturedProduct(candidate_id=candidate_id, submission_id=submission_id,
                payload_sha256='a'*64, captured_at=1, payload={'productId':'123456789',
                    'title':'测试商品', 'mainImages':['https://images.example.test/main.jpg', 'https://images.example.test/main-2.jpg'],
                    'detailImages':['https://images.example.test/detail.jpg'], 'skus':[
                        {'skuId':'red', 'image':'https://images.example.test/red.jpg', 'specs':[{'value':'红色'}]},
                        {'skuId':'blue', 'specs':[{'value':'蓝色','image':'https://images.example.test/blue.jpg'}]},
                        {'skuId':'', 'image':'https://images.example.test/green.jpg', 'specs':[{'value':'绿色'}]},
                        {'skuId':'no-image', 'specs':[{'value':'无图'}]},
                        {'skuId':'multi', 'image':'https://images.example.test/multi.jpg',
                         'specs':[{'value':'多图','image':'https://images.example.test/multi-2.jpg'}]},
                    ]}))
        captured = client.get(f'/api/v1/candidates/{candidate_id}/capture', headers=admin).json()['product']
        generated_id = captured['skus'][2]['skuId']
        assert generated_id.startswith('local-')
        token = client.post('/api/v1/tokens', headers=admin, json={'name':'1688 worker',
            'permissions':['sourcing.worker'], 'groupIds':[group]}).json()['token']
        worker = {'Authorization':'Bearer ' + token}
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing/jobs'
        requests = [
            {'operation':'search'},
            {'operation':'search','imageUrl':'https://images.example.test/main-2.jpg'},
            {'operation':'search','imageUrl':'https://images.example.test/detail.jpg'},
            *[{'operation':'search','skuId':sku} for sku in ('red','blue',generated_id)],
            {'operation':'search','skuId':'multi','imageUrl':'https://images.example.test/multi-2.jpg'},
            {'operation':'search','imageUrl':'https://images.example.test/red.jpg'},
        ]
        jobs = [client.post(prefix, headers=admin, json=body) for body in requests]
        assert all(response.status_code == 202 for response in jobs)
        ids = [response.json()['jobId'] for response in jobs]
        assert len(set(ids)) == len(requests)
        assert 'skuId' not in jobs[0].json()
        assert client.post(prefix, headers=admin, json=requests[1]).json()['jobId'] == ids[1]
        assert client.post(prefix, headers=admin, json=requests[3]).json()['jobId'] == ids[3]
        assert client.post(prefix, headers=admin, json={'operation':'search','skuId':'unknown'}).status_code == 404
        missing = client.post(prefix, headers=admin, json={'operation':'search','skuId':'no-image'})
        assert missing.status_code == 409 and '没有采集到图片' in missing.json()['detail']
        ambiguous = client.post(prefix, headers=admin, json={'operation':'search','skuId':'multi'})
        assert ambiguous.status_code == 409 and '多张图片' in ambiguous.json()['detail']
        assert client.post(prefix, headers=admin, json={'operation':'search','skuId':'red',
            'imageUrl':'https://images.example.test/blue.jpg'}).status_code == 409
        assert client.post(prefix, headers=admin, json={'operation':'search',
            'imageUrl':'https://images.example.test/not-captured.jpg'}).status_code == 409
        assert client.post(prefix, headers=admin, json={'operation':'search',
            'imageUrl':'http://images.example.test/red.jpg'}).status_code == 422
        assert client.post(prefix, headers=admin, json={'operation':'search','skuId':''}).status_code == 422
        assert client.post(prefix, headers=admin, json={'operation':'detail','offerId':'123456789','skuId':'red'}).status_code == 422
        assert client.post(prefix, headers=admin, json={'operation':'detail','offerId':'123456789',
            'imageUrl':'https://images.example.test/red.jpg'}).status_code == 422

        expected = dict(zip(ids, ['main.jpg','main-2.jpg','detail.jpg','red.jpg','blue.jpg','green.jpg','multi-2.jpg','red.jpg']))
        claims = []
        for _ in requests:
            slot = str(uuid4())
            claimed = client.post('/api/v1/sourcing/worker/claim', headers=worker, json={'slotId':slot}).json()['job']
            assert claimed['imageUrl'].endswith('/' + expected[claimed['jobId']])
            claims.append((slot, claimed))
        assert {claim['jobId'] for _, claim in claims} == set(ids)
        assert client.post(prefix, headers=admin, json=requests[3]).json()['jobId'] == ids[3]
        for slot, claimed in claims:
            body = {'slotId':slot, 'leaseId':claimed['leaseId'], 'status':'success', 'result':{'offers':[]}}
            assert client.post('/api/v1/sourcing/worker/jobs/'+claimed['jobId']+'/result', headers=worker, json=body).status_code == 200
            got = client.get(prefix+'/'+claimed['jobId'], headers=admin).json()
            assert got['result'] == {'offers':[]} and got.get('skuId') == claimed.get('skuId')
        assert not calls


@pytest.mark.parametrize(('capture_changed', 'error_code'), [
    (False, 'SOURCE_IMAGE_UNAVAILABLE'),
    (True, 'CAPTURE_CHANGED'),
])
def test_missing_sku_image_at_claim_fails_without_falling_back_to_main(tmp_path, capture_changed, error_code):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        candidate_id, group = candidate(client, admin)
        submission_id = str(uuid4())
        with app.state.database.sessions.begin() as session:
            session.add(NativeCollectionJob(id=submission_id, candidate_id=candidate_id, task_id=uuid4().hex,
                state='completed', item_status='saved', created_at=1, updated_at=1))
            session.flush()
            session.add(CapturedProduct(candidate_id=candidate_id, submission_id=submission_id,
                payload_sha256='a'*64, captured_at=1, payload={'productId':'123456789',
                    'mainImages':['https://images.example.test/main.jpg'], 'skus':[
                        {'skuId':'red','image':'https://images.example.test/red.jpg','specs':[{'value':'红色'}]}]}))
        token = client.post('/api/v1/tokens', headers=admin, json={'name':'1688 worker',
            'permissions':['sourcing.worker'], 'groupIds':[group]}).json()['token']
        worker = {'Authorization':'Bearer ' + token}
        prefix = f'/api/v1/candidates/{candidate_id}/sourcing/jobs'
        job = client.post(prefix, headers=admin, json={'operation':'search','skuId':'red'}).json()
        with app.state.database.sessions.begin() as session:
            capture = session.get(CapturedProduct, candidate_id)
            capture.payload = {**capture.payload, 'skus':[{'skuId':'red','specs':[{'value':'红色'}]}]}
            if capture_changed:
                capture.payload_sha256 = 'b'*64
        assert client.post('/api/v1/sourcing/worker/claim', headers=worker, json={'slotId':str(uuid4())}).json()['job'] is None
        result = client.get(prefix+'/'+job['jobId'], headers=admin).json()
        assert result['state'] == 'failed' and result['errorCode'] == error_code
