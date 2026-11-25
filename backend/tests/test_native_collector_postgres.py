"""Run real PostgreSQL row-lock concurrency only in the disposable CI database."""
from concurrent.futures import ThreadPoolExecutor
import os
import re
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.security.scoped_tokens import Principal
from app.selection.models import Base, Candidate, Group, NativeCollectionJob
from app.selection.native_collector import sync
from app.selection.native_schemas import NativeWorkerSync
from app.selection.service import SelectionService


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
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
