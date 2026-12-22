"""Publish bounded, non-sensitive snapshots of work the software can observe.

These snapshots are separate from AI presence and from individual business
results. A missing worker lease or an old observation is never a working claim.
"""
from collections import defaultdict
from datetime import UTC, datetime
import time

from sqlalchemy import and_, case, exists, func, literal, or_, select, union_all

from app.reporting.events import SOURCE, enqueue, event_id
from app.reporting.models import ACTIVITY_PREFIX as ORDER_PREFIX, ReportingOutbox
from app.rpa_queue.models import RpaTask
from app.selection.models import (Candidate, CollectionSubmission, CollectionWorker, NativeAttributeBackfill,
                                  CapturedProduct, NativeCaptureImages, NativeCollectionJob,
                                  SelectionBasicRequest, SelectionDispatch, SelectionRun)
from app.sourcing.models import SourcingJob


ACTION = 'system.activity'
TASK_PREFIX = 'operations-activity:'
LEASE_SECONDS = 120
OBSERVATION_SECONDS = 90
MIN_REPEAT_SECONDS = 30
_LOCK = 7790944500107


def _empty():
    return {name: {'working': 0, 'waiting': 0, 'unknown': 0}
            for name in ('selection', 'writeback', 'collection', 'attributes', 'sourcing')}


def _add(groups, group_id, name, state):
    groups[group_id]['counts'][name][state] += 1


def _working(groups, group_id, name, until):
    _add(groups, group_id, name, 'working')
    groups[group_id]['active_until'] = max(groups[group_id]['active_until'], until)


def collect(session, now):
    """Read all covered business states in one consistent database statement."""
    groups = defaultdict(lambda: {'counts': _empty(), 'active_until': 0})
    live_rpa = select(func.max(RpaTask.lease_until)).join(SelectionDispatch,
        and_(SelectionDispatch.id == RpaTask.dispatch_id, RpaTask.kind == 'selection')).where(
        SelectionDispatch.run_id == SelectionRun.id, RpaTask.state == 'running', RpaTask.credential_hash.is_not(None),
        RpaTask.lease_until > now).scalar_subquery()
    pending_rpa = exists(select(RpaTask.id).join(SelectionDispatch,
        and_(SelectionDispatch.id == RpaTask.dispatch_id, RpaTask.kind == 'selection')).where(
        SelectionDispatch.run_id == SelectionRun.id, RpaTask.state == 'pending'))
    writeback = SelectionRun.state.in_(('succeeded', 'partial'))
    selection = select(SelectionRun.target_group_id.label('group_id'),
        case((writeback, 'writeback'), else_='selection').label('domain'),
        case((and_(writeback, SelectionRun.writeback_state == 'pending'), 'waiting'),
             (writeback, 'unknown'), (SelectionRun.state == 'queued', 'waiting'),
             (and_(SelectionRun.state == 'running', live_rpa.is_not(None)), 'working'),
             (and_(SelectionRun.state == 'running', pending_rpa), 'waiting'),
             else_='unknown').label('observation'),
        case((and_(SelectionRun.state == 'running', live_rpa.is_not(None)), live_rpa),
             else_=0).label('deadline')).where(or_(
        SelectionRun.state.in_(('queued', 'running')),
        and_(writeback,
             SelectionRun.writeback_state.in_(('pending', 'running')))))

    # Basic-info requests can continue after their parent selection run has
    # finished, or exist without a parent. Never invent a group for the latter.
    basic_live = select(func.max(RpaTask.lease_until)).join(SelectionDispatch,
        and_(SelectionDispatch.id == RpaTask.dispatch_id, RpaTask.kind == 'selection')).where(
        SelectionDispatch.basic_request_id == SelectionBasicRequest.id, RpaTask.state == 'running',
        RpaTask.credential_hash.is_not(None), RpaTask.lease_until > now).scalar_subquery()
    basic_pending = exists(select(RpaTask.id).join(SelectionDispatch,
        and_(SelectionDispatch.id == RpaTask.dispatch_id, RpaTask.kind == 'selection')).where(
        SelectionDispatch.basic_request_id == SelectionBasicRequest.id, RpaTask.state == 'pending'))
    basics = select(SelectionRun.target_group_id, literal('selection'),
        case((SelectionBasicRequest.state == 'queued', 'waiting'),
             (basic_live.is_not(None), 'working'), (basic_pending, 'waiting'), else_='unknown'),
        case((basic_live.is_not(None), basic_live), else_=0)).select_from(SelectionBasicRequest).outerjoin(
        SelectionRun, SelectionRun.id == SelectionBasicRequest.run_id).where(
        SelectionBasicRequest.state.in_(('queued', 'running')))

    collection_live = and_(NativeCollectionJob.state == 'running', CollectionWorker.state.in_(('ready', 'busy')),
        CollectionWorker.last_seen <= now, CollectionWorker.last_seen > now - OBSERVATION_SECONDS,
        NativeCollectionJob.updated_at <= now, NativeCollectionJob.updated_at > now - OBSERVATION_SECONDS)
    image_live = and_(NativeCollectionJob.state == 'processing_images', NativeCaptureImages.lease_id.is_not(None),
                      NativeCaptureImages.lease_until > now)
    collection_deadline = case((CollectionWorker.last_seen < NativeCollectionJob.updated_at,
                                CollectionWorker.last_seen), else_=NativeCollectionJob.updated_at) + OBSERVATION_SECONDS
    collections = select(Candidate.group_id, literal('collection'),
        case((NativeCollectionJob.state == 'queued', 'waiting'), (or_(collection_live, image_live), 'working'),
             else_='unknown'),
        case((image_live, NativeCaptureImages.lease_until), (collection_live, collection_deadline), else_=0)).join(
        Candidate, Candidate.id == NativeCollectionJob.candidate_id).outerjoin(
        CollectionWorker, CollectionWorker.browser_id == NativeCollectionJob.browser_id).outerjoin(
        NativeCaptureImages, NativeCaptureImages.task_id == NativeCollectionJob.task_id).where(
        NativeCollectionJob.state.in_(('queued', 'running', 'processing_images')))

    # Older collector relays expose their own observation timestamp. Re-reading
    # an unchanged relay response does not refresh the underlying evidence.
    relay_fresh = and_(CollectionSubmission.collector_task_id.is_not(None),
        CollectionSubmission.relay_updated_at <= now,
        CollectionSubmission.relay_updated_at > now - OBSERVATION_SECONDS,
        CollectionSubmission.updated_at <= now, CollectionSubmission.updated_at > now - OBSERVATION_SECONDS)
    relay_working = and_(CollectionSubmission.state == 'running', relay_fresh,
        CollectionSubmission.item_status.in_(('collecting', 'checking', 'creating', 'verifying')))
    relay_deadline = case((CollectionSubmission.relay_updated_at < CollectionSubmission.updated_at,
                           CollectionSubmission.relay_updated_at), else_=CollectionSubmission.updated_at) + OBSERVATION_SECONDS
    relays = select(Candidate.group_id, literal('collection'),
        case((relay_working, 'working'),
             (and_(CollectionSubmission.state == 'queued', relay_fresh), 'waiting'), else_='unknown'),
        case((relay_working, relay_deadline), else_=0)).select_from(
        CollectionSubmission).join(
        Candidate, Candidate.id == CollectionSubmission.candidate_id).where(
        CollectionSubmission.state.in_(('submitting', 'queued', 'running')))

    backfill_live = and_(NativeAttributeBackfill.state == 'running', CollectionWorker.state.in_(('ready', 'busy')),
        CollectionWorker.last_seen <= now, CollectionWorker.last_seen > now - OBSERVATION_SECONDS,
        NativeAttributeBackfill.updated_at <= now, NativeAttributeBackfill.updated_at > now - OBSERVATION_SECONDS)
    backfill_deadline = case((CollectionWorker.last_seen < NativeAttributeBackfill.updated_at,
                              CollectionWorker.last_seen), else_=NativeAttributeBackfill.updated_at) + OBSERVATION_SECONDS
    backfills = select(case((NativeAttributeBackfill.state == 'running', NativeAttributeBackfill.claimed_group_id),
                            else_=Candidate.group_id), literal('attributes'),
        case((NativeAttributeBackfill.state == 'queued', 'waiting'), (backfill_live, 'working'), else_='unknown'),
        case((backfill_live, backfill_deadline), else_=0)).join(
        Candidate, Candidate.id == NativeAttributeBackfill.candidate_id).outerjoin(
        CollectionWorker, CollectionWorker.browser_id == NativeAttributeBackfill.browser_id).where(
        NativeAttributeBackfill.state.in_(('queued', 'running')))

    capture_matches = and_(CapturedProduct.payload_sha256.is_not(None),
                           CapturedProduct.payload_sha256 == SourcingJob.capture_sha256)
    source_live = and_(SourcingJob.state == 'running', SourcingJob.lease_id.is_not(None),
        SourcingJob.worker_token_id.is_not(None), SourcingJob.worker_slot.is_not(None), SourcingJob.lease_until > now,
        SourcingJob.updated_at <= now, SourcingJob.updated_at > now - OBSERVATION_SECONDS, capture_matches)
    source_deadline = case((SourcingJob.lease_until < SourcingJob.updated_at + OBSERVATION_SECONDS,
                            SourcingJob.lease_until), else_=SourcingJob.updated_at + OBSERVATION_SECONDS)
    sourcing = select(Candidate.group_id, literal('sourcing'),
        case((and_(capture_matches, SourcingJob.state.in_(('queued', 'waiting'))), 'waiting'),
             (source_live, 'working'), else_='unknown'),
        case((source_live, source_deadline), else_=0)).join(
        Candidate, Candidate.id == SourcingJob.candidate_id).outerjoin(
        CapturedProduct, CapturedProduct.candidate_id == SourcingJob.candidate_id).where(
        SourcingJob.state.in_(('queued', 'waiting', 'running')))
    for group_id, domain, observed, deadline in session.execute(
            union_all(selection, basics, collections, relays, backfills, sourcing).execution_options(yield_per=500)):
        if observed == 'working':
            _working(groups, group_id, domain, deadline)
        else:
            _add(groups, group_id, domain, observed)
    return groups


def sample(session, now=None):
    """Persist one ordered snapshot per active group; idle retires the snapshot."""
    now = int(time.time()) if now is None else now
    if session.get_bind().dialect.name == 'postgresql':
        session.execute(select(func.pg_advisory_xact_lock(_LOCK)))
    groups = collect(session, now)
    # A bound LIKE pattern cannot prove a partial-index predicate in a generic plan.
    pattern = literal(ORDER_PREFIX + '%', literal_execute=True)
    latest = select(ReportingOutbox.ordering_key, func.max(ReportingOutbox.state_sequence).label('seq')).where(
        ReportingOutbox.ordering_key.like(pattern)).group_by(ReportingOutbox.ordering_key).subquery()
    previous = {row.ordering_key: row for row in session.scalars(select(ReportingOutbox).join(
        latest, and_(ReportingOutbox.ordering_key == latest.c.ordering_key,
                     ReportingOutbox.state_sequence == latest.c.seq))).all()}
    keys = {ORDER_PREFIX + (group_id or 'unassigned') for group_id in groups}
    keys.update(key for key, row in previous.items() if not row.payload.get('detail', {}).get('aggregateIdle'))
    observed = datetime.fromtimestamp(now, UTC)
    emitted = 0
    for key in sorted(keys):
        group_key = key.removeprefix(ORDER_PREFIX)
        group_id = None if group_key == 'unassigned' else group_key
        activity = groups.get(group_id)
        idle = activity is None
        counts = activity['counts'] if activity else _empty()
        total = lambda state: sum(value[state] for value in counts.values())
        status = 'completed' if idle else 'working' if total('working') else 'waiting'
        deadline = None if idle else now + LEASE_SECONDS
        if status == 'working':
            deadline = min(deadline, activity['active_until'])
        previous_row = previous.get(key)
        # Do not create an unbounded queue of transient heartbeats during an
        # outage. Once the existing snapshot is acknowledged, sample the
        # actual current state again; an expired snapshot never looks live.
        if previous_row is not None and previous_row.state != 'sent':
            continue
        if previous_row is not None and not idle:
            old = previous_row.payload if isinstance(previous_row.payload, dict) else {}
            old_detail = old.get('detail') if isinstance(old.get('detail'), dict) else {}
            try:
                old_at = datetime.fromisoformat(old['occurredAt']).timestamp()
                old_until = datetime.fromisoformat(old_detail['leaseUntil']).timestamp()
            except (KeyError, TypeError, ValueError):
                old_at, old_until = 0, 0
            if (old.get('status') == status and old_detail.get('counts') == counts
                    and 0 <= now - old_at < MIN_REPEAT_SECONDS and old_until > now + 15
                    and old_until <= deadline):
                continue
        sequence = (previous_row.state_sequence if previous_row and previous_row.state_sequence else 0) + 1
        detail = {'stateSequence': sequence, 'aggregateIdle': idle, 'counts': counts}
        if not idle:
            detail['leaseUntil'] = datetime.fromtimestamp(deadline, UTC).isoformat()
        payload = {'schemaVersion': '1.0', 'eventId': event_id(key + ':' + str(sequence)),
                   'eventType': 'work.status', 'source': SOURCE, 'occurredAt': observed.isoformat(),
                   'subject': {'type': 'system-activity', 'id': group_key},
                   'group': {'id': group_id} if group_id else None,
                   'action': ACTION, 'taskId': TASK_PREFIX + group_key, 'status': status, 'detail': detail}
        if enqueue(session, payload, ordering_key=key, state_sequence=sequence):
            emitted += 1
    return emitted
