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
from app.selection.capture_image_queue import _claim
from app.selection.models import Base, Candidate, CollectionWorker, Group, NativeCaptureImages, NativeCollectionJob
from app.selection.native_collector import sync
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
