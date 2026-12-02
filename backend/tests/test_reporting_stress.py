"""Large isolated outbox backlog, concurrent delivery, and network retry."""
import os
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.reporting.dispatcher import finish, reserve
from app.reporting.models import ReportingOutbox
from test_sourcing_postgres import sourcing_database_url

pytestmark = pytest.mark.skipif(os.environ.get('OPS_RUN_100K_STRESS') != '1', reason='isolated stress test is opt-in')


def test_100k_reporting_backlog_concurrent_delivery_and_retry(sourcing_database_url):
    engine = create_engine(sourcing_database_url, pool_size=10, max_overflow=10)
    sessions = sessionmaker(engine, expire_on_commit=False)
    now = int(time.time())
    for start in range(0,100000,2000):
        rows = []
        for i in range(start,start+2000):
            event_id = str(uuid4())
            rows.append({'event_id':event_id,'payload':{'eventId':event_id,'sequence':i},'state':'pending',
                'attempts':0,'available_at':now,'created_at':now})
        with engine.begin() as db:
            db.execute(ReportingOutbox.__table__.insert(),rows)
    def consume(_):
        delivered = []
        with sessions() as session:
            for _ in range(10):
                item = reserve(session,now)
                assert item is not None
                delivered.append(item['eventId'])
                assert finish(session,item,now=now)
        return delivered
    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = [event for batch in pool.map(consume,range(8)) for event in batch]
    assert len(ids) == len(set(ids)) == 80
    with sessions() as session:
        retry = reserve(session,now)
        assert finish(session,retry,'receiver_unavailable',now=now)
        # The retry remains pending and keeps the original immutable payload.
        row = session.get(ReportingOutbox,retry['eventId'])
        assert row.state == 'pending' and row.attempts == 1 and row.payload == retry['payload']
        row.available_at = now
        session.commit()
        row = session.get(ReportingOutbox,retry['eventId'])
        row.created_at = now - 1
        session.commit()
        repeated = reserve(session,now)
        assert repeated['eventId'] == retry['eventId'] and repeated['payload'] == retry['payload']
        assert finish(session,repeated,now=now)
        assert session.scalar(select(func.count()).select_from(ReportingOutbox)) == 100000
        assert session.scalar(select(func.count()).select_from(ReportingOutbox).where(ReportingOutbox.state == 'sent')) == 81
    engine.dispose()
