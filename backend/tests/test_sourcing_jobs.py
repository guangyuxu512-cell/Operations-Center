from uuid import uuid4

from fastapi.testclient import TestClient

from app.selection.models import CapturedProduct, NativeCollectionJob
from test_sourcing import candidate, setup_app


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
        assert client.post(prefix, headers=admin, json={'operation':'detail','offerId':'123456789'}).status_code == 409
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
        assert client.get(prefix+'/'+created['jobId'], headers=admin).json()['result']['offers'][0]['offerId'] == '123456789'
        detail = client.post(prefix, headers=admin, json={'operation':'detail','offerId':'123456789'}).json()
        claimed = client.post('/api/v1/sourcing/worker/claim', headers=worker, json={'slotId':slot}).json()['job']
        assert claimed['jobId'] == detail['jobId']
        detailed = {'slotId':slot,'leaseId':claimed['leaseId'],'status':'success','result':{
            'offerId':'123456789','title':'货源','imageUrls':['https://img.alicdn.com/a.jpg'],
            'priceSource':'dropship_selector','skus':[{'skuId':'s1','spec':'白色','unitPrice':'5.40','stock':1}]}}
        result_url = '/api/v1/sourcing/worker/jobs/'+detail['jobId']+'/result'
        assert client.post(result_url, headers=worker, json=detailed).status_code == 200
        assert client.get(prefix+'/'+detail['jobId'], headers=admin).json()['result']['skus'][0]['unitPrice'] == '5.40'
        assert not calls
