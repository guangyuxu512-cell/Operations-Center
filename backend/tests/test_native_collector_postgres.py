"""Run real PostgreSQL row-lock concurrency only in the disposable CI database."""
from concurrent.futures import ThreadPoolExecutor
import os
import re
from threading import Barrier
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.security.scoped_tokens import Principal
from app.selection.capture_correction import CorrectionInput, correct
from app.selection.capture_image_queue import _claim
from app.selection.attribute_backfill import enqueue, list_jobs
from app.selection.models import (Base, Candidate, CaptureCorrection, CapturedProduct, CollectionWorker, Group, NativeAttributeBackfill,
                                  NativeCaptureImages, NativeCollectionJob)
from app.selection.native_collector import submit as submit_collection, sync
from app.selection.native_schemas import NativeWorkerSync
from app.selection.service import DomainError, SelectionService


def test_ten_workers_claim_distinct_tasks_with_postgresql_locks():
    url = os.environ.get('OPS_TEST_POSTGRES_URL')
    if not url:
        pytest.skip('isolated PostgreSQL not configured')
    target = make_url(url)
    assert target.get_backend_name() == 'postgresql' and target.host in ('127.0.0.1', 'localhost')
    assert target.database == 'ops_ci_selection'
    schema = 'native_test_' + uuid4().hex
    assert re.fullmatch(r'native_test_[0-9a-f]{32}', schema)
    admin = create_engine(url)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(target.update_query_dict({'options':'-csearch_path=' + schema}), pool_size=15)
    try:
        Base.metadata.create_all(engine)
        sessions = sessionmaker(engine, expire_on_commit=False)
        group = str(uuid4())
        with sessions.begin() as session:
            session.add(Group(id=group,name='group',name_key='group',purpose='custom',created_at=1))
            session.flush()
            for index in range(20):
                candidate = str(uuid4())
                session.add(Candidate(id=candidate,platform='douyin',product_id=str(100000+index),
                    category_path=[],group_id=group,source_status='pending',selected_at=1,updated_at=1))
                session.flush()
                session.add(NativeCollectionJob(id=str(uuid4()),candidate_id=candidate,task_id=uuid4().hex,
                    state='queued',item_status='queued',created_at=1,updated_at=1))
        barrier = Barrier(10)
        identities = [(uuid4().hex, uuid4().hex, uuid4().hex) for _ in range(10)]

        def claim(identity):
            browser, instance, token = identity
            principal = Principal(token_id=token,permissions=frozenset({'collection.worker'}))
            body = NativeWorkerSync(browserId=browser,instanceId=instance,name='window',state='ready')
            barrier.wait(timeout=15)
            with sessions() as session:
                return sync(SelectionService(session),principal,body)['task']['taskId']

        with ThreadPoolExecutor(max_workers=10) as executor:
            tasks = list(executor.map(claim, identities))
        assert len(tasks) == len(set(tasks)) == 10
        with sessions() as session:
            assert session.query(NativeCollectionJob).filter_by(state='running').count() == 10
            assert session.query(NativeCollectionJob).filter_by(state='queued').count() == 10

        now = int(time.time())
        with sessions.begin() as session:
            for index in range(64):
                candidate, job_id, task_id = str(uuid4()), str(uuid4()), uuid4().hex
                session.add(Candidate(id=candidate, platform='douyin', product_id=str(300000+index),
                    category_path=[], group_id=group, source_status='pending', selected_at=now, updated_at=now))
                session.flush()
                state = 'processing_images' if index < 63 else 'completed'
                session.add(NativeCollectionJob(id=job_id, candidate_id=candidate, task_id=task_id,
                    state=state, item_status='processing_images' if index < 63 else 'failed', created_at=now, updated_at=now))
                session.flush()
                session.add(NativeCaptureImages(task_id=task_id, job_id=job_id, payload={}, resolved={},
                    available_at=now, attempts=0, lease_until=0))
        image_database = SimpleNamespace(sessions=sessions)

        def claim_images(_):
            leases = []
            while claim := _claim(image_database, now):
                leases.append(claim[0])
            return leases

        with ThreadPoolExecutor(max_workers=8) as executor:
            image_leases = [task for acquired in executor.map(claim_images, range(8)) for task in acquired]
        assert len(image_leases) == len(set(image_leases)) == 63
        with sessions() as session:
            assert session.query(NativeCaptureImages).filter_by(lease_id=None).count() == 1

        backfill_group = str(uuid4())
        backfill_candidates = [str(uuid4()) for _ in range(11)]
        with sessions.begin() as session:
            session.add(Group(id=backfill_group, name='backfill', name_key='backfill', purpose='custom', created_at=now))
            session.flush()
            for index, candidate in enumerate(backfill_candidates):
                job_id, product_id = str(uuid4()), str(400000 + index)
                session.add(Candidate(id=candidate, platform='douyin', product_id=product_id, group_id=backfill_group,
                    category_path=[], source_status='pending', selected_at=now, updated_at=now))
                session.flush()
                session.add(NativeCollectionJob(id=job_id, candidate_id=candidate, task_id=uuid4().hex,
                    state='completed', item_status='saved', created_at=now, updated_at=now))
                session.flush()
                payload = {'productId': product_id}
                if index == 10:
                    payload['attributes'] = []
                session.add(CapturedProduct(candidate_id=candidate, submission_id=job_id, payload=payload,
                    payload_sha256='a'*64, captured_at=now))
        api = Principal(token_id=uuid4().hex, permissions=frozenset({'collection.read', 'collection.submit'}),
                        groups=frozenset({backfill_group}))

        def submit(_):
            with sessions() as session:
                barrier.wait(timeout=15)
                items = enqueue(SelectionService(session), api, backfill_candidates[:10], browser_id=None, retry=False)['items']
                return {item['taskId'] for item in items}

        with sessions() as session:
            missing = list_jobs(SelectionService(session), api, group_id=backfill_group, after=None, state='missing', limit=20)
            assert {row['candidateId'] for row in missing['items']} == set(backfill_candidates[:10])
        with ThreadPoolExecutor(max_workers=10) as executor:
            attempts = list(executor.map(submit, range(10)))
        assert len(attempts[0]) == 10 and all(result == attempts[0] for result in attempts)

        def claim_backfill(_):
            principal = Principal(token_id=uuid4().hex, permissions=frozenset({'collection.worker'}),
                                  groups=frozenset({backfill_group}))
            body = NativeWorkerSync(browserId=uuid4().hex, instanceId=uuid4().hex, state='ready')
            with sessions() as session:
                barrier.wait(timeout=15)
                return sync(SelectionService(session), principal, body)['task']['taskId']

        with ThreadPoolExecutor(max_workers=10) as executor:
            claimed = list(executor.map(claim_backfill, range(10)))
        assert set(claimed) == attempts[0]
        with sessions() as session:
            assert session.query(NativeAttributeBackfill).filter_by(state='running').count() == 10

        # The eleventh has no competing attribute job. A busy table must not yield two repair tasks.
        with sessions() as session:
            page = SelectionService(session).candidates(api, backfill_group, False, 0, 1, capture_incomplete=True)
            assert page['total'] == 11 and page['items'][0]['collection']['missingFields'] == ['title', 'mainImages']

        def retry(_):
            with sessions() as session:
                barrier.wait(timeout=15)
                try:
                    return submit_collection(SelectionService(session), api, backfill_candidates[-1], retry=True)['state']
                except DomainError as exc:
                    return exc.status

        with ThreadPoolExecutor(max_workers=10) as executor:
            retried = list(executor.map(retry, range(10)))
        assert retried.count('queued') == 1 and retried.count(409) == 9

        # A later offline result can repair a failed retry once. Other writers must see the filled fields.
        candidate_id = backfill_candidates[-1]
        with sessions.begin() as session:
            job = session.query(NativeCollectionJob).filter_by(candidate_id=candidate_id).one()
            job.state, job.item_status = 'completed', 'failed'

        def correct_once(index):
            data = CorrectionInput(productId='400010', title='A' if index % 2 else 'B',
                mainImages=['https://image.invalid/main.jpg'], source='guest-backfill', capturedAt=now)
            with sessions() as session:
                barrier.wait(timeout=15)
                try:
                    return correct(SelectionService(session), api, candidate_id, data)['replayed']
                except DomainError as exc:
                    return exc.status

        with ThreadPoolExecutor(max_workers=10) as executor:
            writes = list(executor.map(correct_once, range(10)))
        assert writes.count(False) == 1 and writes.count(True) == 4 and writes.count(409) == 5
        with sessions() as session:
            assert session.query(CaptureCorrection).count() == 1
            assert session.get(CapturedProduct, candidate_id).payload['attributes'] == []
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def test_competing_recoveries_do_not_duplicate_tasks_or_stop_other_window():
    url = os.environ.get('OPS_TEST_POSTGRES_URL')
    if not url:
        pytest.skip('isolated PostgreSQL not configured')
    target = make_url(url)
    assert target.get_backend_name() == 'postgresql' and target.host in ('127.0.0.1', 'localhost')
    assert target.database == 'ops_ci_selection'
    schema = 'native_test_' + uuid4().hex
    assert re.fullmatch(r'native_test_[0-9a-f]{32}', schema)
    admin = create_engine(url)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(target.update_query_dict({'options':'-csearch_path=' + schema}), pool_size=5)
    try:
        Base.metadata.create_all(engine)
        sessions = sessionmaker(engine, expire_on_commit=False)
        group, old_id, other_id, token, other_token = str(uuid4()), uuid4().hex, uuid4().hex, uuid4().hex, uuid4().hex
        old_instance, other_instance = uuid4().hex, uuid4().hex
        jobs = [uuid4().hex, uuid4().hex]
        with sessions.begin() as session:
            session.add(Group(id=group,name='group',name_key='group',purpose='custom',created_at=1))
            session.add_all([
                CollectionWorker(browser_id=old_id,token_id=token,instance_id=old_instance,
                    name='recover',state='ready',reason='',last_seen=int(time.time())-100),
                CollectionWorker(browser_id=other_id,token_id=other_token,instance_id=other_instance,
                    name='other',state='ready',reason='',last_seen=int(time.time()))])
            session.flush()
            for index, browser in enumerate((old_id,other_id)):
                candidate=str(uuid4())
                session.add(Candidate(id=candidate,platform='douyin',product_id=str(100000+index),
                    category_path=[],group_id=group,source_status='pending',selected_at=1,updated_at=1))
                session.flush()
                session.add(NativeCollectionJob(id=str(uuid4()),candidate_id=candidate,task_id=jobs[index],
                    state='queued',item_status='queued',requested_browser_id=browser,created_at=1,updated_at=1))
        barrier=Barrier(3)
        def heartbeat(identity):
            browser,instance,secret=identity
            principal=Principal(token_id=secret,permissions=frozenset({'collection.worker'}))
            body=NativeWorkerSync(browserId=browser,instanceId=instance,name='window',state='ready')
            barrier.wait(timeout=15)
            with sessions() as session:
                try:
                    return ('ok',sync(SelectionService(session),principal,body)['task']['taskId'])
                except DomainError as error:
                    return ('error',error.status)
        identities=[(uuid4().hex,uuid4().hex,token),(uuid4().hex,uuid4().hex,token),
                    (other_id,other_instance,other_token)]
        with ThreadPoolExecutor(max_workers=3) as executor:
            results=list(executor.map(heartbeat,identities))
        assert sorted(result[0] for result in results)==['error','ok','ok']
        assert {result[1] for result in results if result[0]=='ok'}==set(jobs)
        assert [result[1] for result in results if result[0]=='error']==[409]
        with sessions() as session:
            rows=session.query(NativeCollectionJob).all()
            assert len(rows)==2 and {row.state for row in rows}=={'running'}
            assert {row.browser_id for row in rows}=={old_id,other_id}
            assert session.get(CollectionWorker,old_id) is not None
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
