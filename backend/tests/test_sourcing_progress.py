import json
import time
from dataclasses import replace
from uuid import uuid4

from fastapi.testclient import TestClient

from app.selection.models import CapturedProduct, NativeCollectionJob
from app.sourcing.models import SourcingJob, SourcingAgentPresence
from test_sourcing import setup_app, candidate

PATH = '/api/v1/sourcing/worker/'


def test_admin_guest_summary_is_current_scoped_and_independent_of_accounts(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        source, group = candidate(client, admin)
        progress = tmp_path / 'progress.json'
        app.state.settings = replace(app.state.settings, guest_progress_file=progress)

        def get():
            overview = client.get(PATH + 'overview', headers=admin).json()
            assert overview['items'] == []
            assert source not in str(overview)
            return overview['progress']

        assert get()['guestState'] == 'unknown'
        now = int(time.time())
        row = dict(candidateId=source, kind='search', total=10, done=4, failed=1)
        snap = dict(version=1, observedAt=now, state='running', rows=[
            row, dict(row, kind='detail'), dict(row, candidateId=str(uuid4()))])
        progress.write_text(json.dumps(snap))
        result = get()
        assert set(result['groups']) == {group}
        counts = dict(total=10, done=4, failed=1, until=now + 45)
        assert result['groups'][group] == {'guestSearch': counts, 'guestDetail': counts}
        for changed in [dict(observedAt=now-46), dict(observedAt=now+60), dict(version=2),
                        dict(rows=[row, row]), dict(rows=[dict(row, done=11)])]:
            progress.write_text(json.dumps({**snap, **changed}))
            assert get()['groups'] == {}
            assert get()['guestState'] == 'unknown'
        progress.write_text('{')
        assert get()['guestState'] == 'unknown'
        progress.write_text(json.dumps(dict(snap, state='idle', rows=[])))
        assert get()['groups'] == {}


def test_login_detail_today_pending_fresh_wait_and_old_clients(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        source, group = candidate(client, admin)
        now = int(time.time())
        submission = str(uuid4())
        with app.state.database.sessions.begin() as db:
            db.add(NativeCollectionJob(id=submission, candidate_id=source, task_id=uuid4().hex,
                state='completed', item_status='saved', created_at=1, updated_at=1))
            db.flush()
            db.add(CapturedProduct(candidate_id=source, submission_id=submission,
                payload_sha256='a'*64, captured_at=1, payload={'productId':'123456789'}))
            for state, at, worker in [('success', now, 'w'), ('failed', now, 'w'), ('success', 1, 'w'),
                                      ('success', now, None), ('queued', 1, None)]:
                db.add(SourcingJob(id=str(uuid4()), candidate_id=source, capture_sha256='a'*64,
                    operation='detail', state=state, worker_token_id=worker, created_at=at, updated_at=at))

        def get():
            return client.get(PATH+'overview', headers=admin).json()['progress']['groups'][group]['loginDetail']

        assert get() == dict(total=3, done=2, failed=1, reason='unconfirmed', running=0, until=None, waitUntil=None)
        issued = client.post('/api/v1/tokens', headers=admin, json={'name':'dispatcher', 'permissions':['sourcing.worker']})
        headers = {'Authorization':'Bearer ' + issued.json()['token']}
        account = dict(accountId=str(uuid4()), name='A', sessionStatus='valid', workStatus='idle',
                       sessionCheckedAt=now-60)
        snapshot = dict(installationId=str(uuid4()), deviceName='agent', appVersion='0.1.52', accounts=[account])
        assert client.get(PATH+'overview', headers=headers).status_code == 403
        for reason in ['quota', 'cooldown']:
            account['detailWait'] = dict(reason=reason, until=now+90)
            assert client.put(PATH+'presence', headers=headers, json=snapshot).status_code == 204
            assert get()['reason'] == reason
            assert get()['waitUntil'] == now+90
        account['detailWait'] = dict(reason='other', until=now+90)
        assert client.put(PATH+'presence', headers=headers, json=snapshot).status_code == 422
        account['detailWait'] = dict(reason='quota', until=now-1)
        assert client.put(PATH+'presence', headers=headers, json=snapshot).status_code == 204
        assert get()['reason'] == 'queued'
        del account['detailWait']
        assert client.put(PATH+'presence', headers=headers, json=snapshot).status_code == 204
        assert get()['reason'] == 'queued'
        with app.state.database.sessions.begin() as db:
            db.query(SourcingAgentPresence).one().last_seen_at = now - 150
            pending = db.query(SourcingJob).filter_by(state='queued').one()
            pending.state, pending.lease_until, pending.updated_at, pending.worker_token_id = 'running', now+600, now, 'w'
        assert get()['running'] == 1
        assert get()['until'] == now+90
        with app.state.database.sessions.begin() as db:
            db.query(SourcingJob).filter_by(state='running').one().lease_until = now-1
        assert get()['reason'] == 'unconfirmed'
        assert get()['running'] == 0
