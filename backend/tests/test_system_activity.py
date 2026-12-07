from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

# Import the application so every table referenced by the shared metadata is registered.
from app.main import create_app  # noqa: F401
from app.reporting.models import ReportingOutbox
from app.reporting.dispatcher import finish
from app.reporting.system_activity import ACTION, ORDER_PREFIX, collect, sample
from app.rpa_queue.models import RpaTask
from app.selection.models import (Base, Candidate, CapturedProduct, CollectionSubmission, CollectionWorker, Group,
                                  NativeAttributeBackfill, NativeCollectionJob, SelectionBasicRequest,
                                  SelectionDispatch, SelectionRun)
from app.sourcing.models import SourcingJob
from test_sourcing_postgres import sourcing_database_url  # noqa: F401


NOW = 1_800_000_000


def uid():
    return str(uuid4())


def database():
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)


def seed(session):
    group = Group(id=uid(), name='测试组', name_key=uid(), purpose='custom', created_at=NOW)
    candidate = Candidate(id=uid(), platform='douyin', product_id='12345', category_path=[],
                          group_id=group.id, source_status='pending', selected_at=NOW, updated_at=NOW)
    run = SelectionRun(id=uid(), submission_key=uid(), conditions={}, target_group_id=group.id,
                       state='running', writeback_state='pending', created_at=NOW, updated_at=NOW)
    # PostgreSQL enforces the group foreign key; no ORM relationship orders
    # these independent objects for us.
    session.add(group)
    session.flush()
    session.add_all([candidate, run])
    session.flush()
    return group, candidate, run


def acknowledge_all(session):
    for row in session.scalars(select(ReportingOutbox)).all():
        row.state = 'sent'
    session.flush()


def test_snapshot_combines_real_leases_and_never_confuses_old_observations():
    factory = database()
    with factory.begin() as session:
        group, candidate, run = seed(session)
        dispatch = SelectionDispatch(id=uid(), run_id=run.id, device_id=uid(), local_shop_id='local',
            platform_shop_id='shop', operation='rank', request={}, state='pending', created_at=NOW, updated_at=NOW)
        session.add(dispatch)
        session.flush()
        session.add(RpaTask(id=uid(), kind='selection', dispatch_id=dispatch.id, device_id=uid(),
            local_shop_id='local', platform_shop_id='shop', skill_id='selection', request={},
            state='running', attempt=1, credential_hash='f' * 64, lease_until=NOW + 40,
            created_at=NOW, updated_at=NOW))
        worker = CollectionWorker(browser_id='a' * 32, token_id='b' * 32, instance_id='c' * 32,
                                  name='采集窗口', state='busy', reason='', last_seen=NOW)
        session.add(worker)
        session.add(NativeCollectionJob(id=uid(), candidate_id=candidate.id, task_id='d' * 32,
            state='running', item_status='collecting', browser_id=worker.browser_id,
            created_at=NOW - 200, updated_at=NOW - 100))
        second = Candidate(id=uid(), platform='douyin', product_id='67890', category_path=[],
                           group_id=group.id, source_status='pending', selected_at=NOW, updated_at=NOW)
        session.add(second)
        session.flush()
        saved = NativeCollectionJob(id=uid(), candidate_id=second.id, task_id='e' * 32,
            state='completed', item_status='saved', created_at=NOW, updated_at=NOW)
        session.add(saved)
        session.flush()
        session.add(CapturedProduct(candidate_id=second.id, submission_id=saved.id, payload={},
                                    payload_sha256='e' * 64, captured_at=NOW))
        session.add(SourcingJob(id=uid(), candidate_id=second.id, capture_sha256='e' * 64,
            operation='search', state='running', lease_id=uid(), worker_token_id='f' * 32,
            worker_slot=uid(), lease_until=NOW + 80, attempts=1,
            created_at=NOW, updated_at=NOW))
        session.flush()
        activity = collect(session, NOW)[group.id]
        assert activity['counts']['selection'] == {'working': 1, 'waiting': 0, 'unknown': 0}
        assert activity['counts']['collection'] == {'working': 0, 'waiting': 0, 'unknown': 1}
        assert activity['counts']['sourcing'] == {'working': 1, 'waiting': 0, 'unknown': 0}
        assert activity['active_until'] == NOW + 80
        assert sample(session, NOW) == 1
    with factory() as session:
        row = session.scalar(select(ReportingOutbox).where(ReportingOutbox.ordering_key == ORDER_PREFIX + group.id))
        assert row.payload['action'] == ACTION and row.payload['status'] == 'working'
        assert row.payload['detail']['leaseUntil'].startswith('2027-01-15T08:01:20')
        assert row.payload['detail']['counts']['collection']['unknown'] == 1


def test_waiting_writeback_and_group_move_retire_old_activity_without_claiming_results():
    factory = database()
    with factory.begin() as session:
        first, candidate, run = seed(session)
        second = Group(id=uid(), name='另一个组', name_key=uid(), purpose='custom', created_at=NOW)
        session.add(second)
        run.state, run.writeback_state = 'succeeded', 'pending'
        session.flush()
        assert collect(session, NOW)[first.id]['counts']['writeback']['waiting'] == 1
        sample(session, NOW)
    with factory.begin() as session:
        acknowledge_all(session)
        run = session.get(SelectionRun, run.id)
        run.target_group_id = second.id
        session.flush()
        sample(session, NOW + 45)
    with factory() as session:
        rows = session.scalars(select(ReportingOutbox).where(
            ReportingOutbox.ordering_key.like(ORDER_PREFIX + '%')).order_by(ReportingOutbox.state_sequence)).all()
        old = [x for x in rows if x.ordering_key == ORDER_PREFIX + first.id]
        new = [x for x in rows if x.ordering_key == ORDER_PREFIX + second.id]
        assert len(old) == 2 and old[-1].payload['detail']['aggregateIdle'] is True
        assert old[-1].state_sequence == 2 and old[-1].payload['status'] == 'completed'
        assert len(new) == 1 and new[0].payload['status'] == 'waiting'
        assert new[0].payload['detail']['counts']['writeback']['waiting'] == 1


def test_backfill_uses_the_claimed_group_and_a_paused_worker_is_not_working():
    factory = database()
    with factory.begin() as session:
        first, candidate, run = seed(session)
        second = Group(id=uid(), name='移入的组', name_key=uid(), purpose='custom', created_at=NOW)
        session.add(second)
        session.flush()
        candidate.group_id = second.id
        saved = NativeCollectionJob(id=uid(), candidate_id=candidate.id, task_id='e' * 32,
            state='completed', item_status='saved', created_at=NOW, updated_at=NOW)
        session.add(saved)
        session.flush()
        session.add(CapturedProduct(candidate_id=candidate.id, submission_id=saved.id, payload={},
                                    payload_sha256='e' * 64, captured_at=NOW))
        session.add(CollectionWorker(browser_id='a' * 32, token_id='b' * 32, instance_id='c' * 32,
            name='采集窗口', state='paused', reason='', last_seen=NOW))
        session.add(NativeAttributeBackfill(candidate_id=candidate.id, task_id='f' * 32, state='running',
            browser_id='a' * 32, claimed_group_id=first.id, created_at=NOW, updated_at=NOW))
        session.flush()
        groups = collect(session, NOW)
        assert groups[first.id]['counts']['attributes']['unknown'] == 1
        assert second.id not in groups


def test_independent_basic_request_uses_parent_group_and_real_worker_lease():
    factory = database()
    with factory.begin() as session:
        group, _, run = seed(session)
        run.state, run.writeback_state = 'succeeded', 'disabled'
        basic = SelectionBasicRequest(id=uid(), request_key=uid(), run_id=run.id, state='running',
                                      created_at=NOW, updated_at=NOW)
        session.add(basic)
        session.flush()
        dispatch = SelectionDispatch(id=uid(), run_id=run.id, basic_request_id=basic.id, device_id=uid(),
            local_shop_id='local', platform_shop_id='shop-basic', operation='basic', request={},
            state='pending', created_at=NOW, updated_at=NOW)
        session.add(dispatch)
        session.flush()
        session.add(RpaTask(id=uid(), kind='selection', dispatch_id=dispatch.id, device_id=uid(),
            local_shop_id='local', platform_shop_id='shop-basic', skill_id='selection', request={},
            state='running', attempt=1, credential_hash='f' * 64, lease_until=NOW + 80,
            created_at=NOW, updated_at=NOW))
        session.flush()
        current = collect(session, NOW)[group.id]
        assert current['counts']['selection']['working'] == 1
        assert current['active_until'] == NOW + 80
        assert collect(session, NOW + 81)[group.id]['counts']['selection']['unknown'] == 1


def test_legacy_collection_requires_a_fresh_relay_observation():
    factory = database()
    with factory.begin() as session:
        group, candidate, run = seed(session)
        run.state, run.writeback_state = 'succeeded', 'disabled'
        other = Candidate(id=uid(), platform='douyin', product_id='67891', category_path=[],
                          group_id=group.id, source_status='pending', selected_at=NOW, updated_at=NOW)
        session.add(other)
        session.flush()
        session.add_all([
            CollectionSubmission(id=uid(), candidate_id=candidate.id, collector_task_id=uuid4().hex,
                state='running', item_status='collecting', relay_mode='legacy', relay_updated_at=NOW - 10,
                created_at=NOW - 30, updated_at=NOW - 20),
            CollectionSubmission(id=uid(), candidate_id=other.id, collector_task_id=uuid4().hex,
                state='running', item_status='collecting', relay_mode='legacy', relay_updated_at=None,
                created_at=NOW - 30, updated_at=NOW),
        ])
        session.flush()
        current = collect(session, NOW)[group.id]
        assert current['counts']['collection'] == {'working': 1, 'waiting': 0, 'unknown': 1}
        assert current['active_until'] == NOW + 70
        later = collect(session, NOW + 71)[group.id]
        assert later['counts']['collection'] == {'working': 0, 'waiting': 0, 'unknown': 2}


def test_thousands_of_queued_jobs_produce_one_snapshot_per_group():
    factory = database()
    with factory.begin() as session:
        groups = [Group(id=uid(), name=f'组{index}', name_key=uid(), purpose='custom', created_at=NOW)
                  for index in range(10)]
        session.add_all(groups)
        session.flush()
        candidates = [Candidate(id=uid(), platform='douyin', product_id=str(100000 + index), category_path=[],
            group_id=groups[index % 10].id, source_status='pending', selected_at=NOW, updated_at=NOW)
            for index in range(5000)]
        session.add_all(candidates)
        session.flush()
        session.add_all([NativeCollectionJob(id=uid(), candidate_id=item.id, task_id=uuid4().hex,
            state='queued', item_status='queued', created_at=NOW, updated_at=NOW) for item in candidates])
        session.flush()
        assert sample(session, NOW) == 10
    with factory() as session:
        snapshots = session.scalars(select(ReportingOutbox).where(
            ReportingOutbox.ordering_key.like(ORDER_PREFIX + '%'))).all()
        assert len(snapshots) == 10
        assert sum(row.payload['detail']['counts']['collection']['waiting'] for row in snapshots) == 5000


def test_multiple_samplers_do_not_flood_unchanged_status_but_changes_are_immediate():
    factory = database()
    with factory.begin() as session:
        group, candidate, run = seed(session)
        run.state = 'queued'
        session.flush()
        assert sample(session, NOW) == 1
    with factory.begin() as session:
        acknowledge_all(session)
        assert sample(session, NOW + 10) == 0
        row = session.get(SelectionRun, run.id)
        row.state, row.writeback_state = 'succeeded', 'pending'
        session.flush()
        assert sample(session, NOW + 11) == 1
    with factory() as session:
        rows = session.scalars(select(ReportingOutbox).where(
            ReportingOutbox.ordering_key == ORDER_PREFIX + group.id).order_by(ReportingOutbox.state_sequence)).all()
        assert [row.state_sequence for row in rows] == [1, 2]
        assert rows[0].payload['detail']['counts']['selection']['waiting'] == 1
        assert rows[1].payload['detail']['counts']['writeback']['waiting'] == 1


def test_a_shorter_source_lease_replaces_the_old_deadline_without_waiting_for_throttle():
    factory = database()
    with factory.begin() as session:
        group, _, run = seed(session)
        dispatch = SelectionDispatch(id=uid(), run_id=run.id, device_id=uid(), local_shop_id='local',
            platform_shop_id='shop', operation='rank', request={}, state='pending', created_at=NOW, updated_at=NOW)
        session.add(dispatch)
        session.flush()
        task = RpaTask(id=uid(), kind='selection', dispatch_id=dispatch.id, device_id=uid(),
            local_shop_id='local', platform_shop_id='shop', skill_id='selection', request={},
            state='running', attempt=1, credential_hash='f' * 64, lease_until=NOW + 100,
            created_at=NOW, updated_at=NOW)
        session.add(task)
        session.flush()
        assert sample(session, NOW) == 1
    with factory.begin() as session:
        acknowledge_all(session)
        session.get(RpaTask, task.id).lease_until = NOW + 15
        session.flush()
        assert sample(session, NOW + 10) == 1
    with factory() as session:
        rows = session.scalars(select(ReportingOutbox).where(
            ReportingOutbox.ordering_key == ORDER_PREFIX + group.id).order_by(ReportingOutbox.state_sequence)).all()
        assert [row.state_sequence for row in rows] == [1, 2]
        assert rows[0].payload['detail']['counts'] == rows[1].payload['detail']['counts']
        assert rows[1].payload['detail']['leaseUntil'].startswith('2027-01-15T08:00:15')


def test_outage_keeps_one_unconfirmed_snapshot_then_sends_current_state():
    factory = database()
    with factory.begin() as session:
        group, _, run = seed(session)
        run.state = 'queued'
        session.flush()
        assert sample(session, NOW) == 1
    with factory.begin() as session:
        run = session.get(SelectionRun, run.id)
        run.state, run.writeback_state = 'succeeded', 'pending'
        session.flush()
        for index in range(1, 101):
            assert sample(session, NOW + index * 45) == 0
        assert len(session.scalars(select(ReportingOutbox)).all()) == 1
        acknowledge_all(session)
        assert sample(session, NOW + 4545) == 1
    with factory() as session:
        rows = session.scalars(select(ReportingOutbox).order_by(ReportingOutbox.state_sequence)).all()
        assert len(rows) == 2
        assert rows[-1].payload['detail']['counts']['writeback']['waiting'] == 1
        assert rows[-1].state_sequence == 2


def test_ack_compacts_only_older_sent_system_snapshots():
    factory = database()
    with factory.begin() as session:
        group, _, run = seed(session)
        run.state = 'queued'
        session.flush()
        assert sample(session, NOW) == 1
        acknowledge_all(session)
        assert sample(session, NOW + 45) == 1
        session.flush()
        rows = session.scalars(select(ReportingOutbox).order_by(ReportingOutbox.state_sequence)).all()
        rows[-1].lease_id = 'test-lease'
        entry = {'eventId': rows[-1].event_id, 'leaseId': 'test-lease'}
    with factory() as session:
        assert finish(session, entry, now=NOW + 46) is True
    with factory() as session:
        rows = session.scalars(select(ReportingOutbox)).all()
        assert len(rows) == 1
        assert rows[0].ordering_key == ORDER_PREFIX + group.id
        assert rows[0].state_sequence == 2 and rows[0].state == 'sent'


def test_concurrent_postgres_samplers_create_only_one_sequence(sourcing_database_url):
    engine = create_engine(sourcing_database_url)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory.begin() as session:
        group, _, run = seed(session)
        run.state = 'queued'
    gate = Barrier(2)

    def run_sampler(_):
        gate.wait()
        with factory.begin() as session:
            return sample(session, NOW)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run_sampler, range(2)))
    with factory() as session:
        rows = session.scalars(select(ReportingOutbox).where(
            ReportingOutbox.ordering_key == ORDER_PREFIX + group.id)).all()
        assert sorted(results) == [0, 1]
        assert len(rows) == 1 and rows[0].state_sequence == 1
    engine.dispose()
