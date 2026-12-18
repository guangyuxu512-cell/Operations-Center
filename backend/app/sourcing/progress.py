"""Read-only, aggregate sourcing progress for the existing administrator overview."""
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from sqlalchemy import and_, case, func, or_, select

from app.selection.models import Candidate, CapturedProduct
from app.sourcing.models import SourcingJob

GUEST_FRESH_SECONDS = 45
AGENT_FRESH_SECONDS = 90


class GuestRow(BaseModel):
    candidateId: UUID
    kind: Literal['search', 'detail']
    total: int = Field(strict=True, gt=0)
    done: int = Field(strict=True, ge=0)
    failed: int = Field(strict=True, ge=0)


class GuestSnapshot(BaseModel):
    version: Literal[1]
    observedAt: int = Field(strict=True)
    state: Literal['idle', 'running', 'blocked', 'stopped']
    rows: list[GuestRow] = Field(max_length=10000)


def guest_snapshot(file: Path | None, now: int):
    if file is None:
        return None
    try:
        if file.is_symlink() or not file.is_file() or file.stat().st_size > 2_000_000:
            return 'unknown'
        snap = GuestSnapshot.model_validate_json(file.read_bytes())
    except (OSError, ValueError):
        return 'unknown'
    if not 0 <= now - snap.observedAt < GUEST_FRESH_SECONDS:
        return 'unknown'
    if snap.state != 'running':
        return snap.state
    unique = {(r.candidateId, r.kind) for r in snap.rows}
    if len(unique) != len(snap.rows) or any(not r.failed <= r.done <= r.total for r in snap.rows):
        return 'unknown'
    return snap


def _guest(session, file: Path | None, now: int, groups):
    snap = guest_snapshot(file, now)
    if not isinstance(snap, GuestSnapshot):
        return snap
    memberships = dict(session.execute(select(Candidate.id, Candidate.group_id).where(
        Candidate.id.in_({str(r.candidateId) for r in snap.rows}))).all())
    for row in snap.rows:
        group = memberships.get(str(row.candidateId))
        if group is None:
            continue
        key = 'guestSearch' if row.kind == 'search' else 'guestDetail'
        counts = groups[group].setdefault(key, Counter())
        counts.update(total=row.total, done=row.done, failed=row.failed)
        counts['until'] = snap.observedAt + GUEST_FRESH_SECONDS
    return snap.state


def _queue_reason(agents, now):
    online = [a for a in agents if 0 <= now - a.last_seen_at <= AGENT_FRESH_SECONDS]
    if not online:
        return 'unconfirmed', None
    accounts = [a for row in online for a in row.accounts if a.get('sessionStatus') == 'valid']
    if not accounts:
        return 'account', None
    waits = [a.get('detailWait') or {} for a in accounts]
    if any(w.get('until', 0) <= now for w in waits):
        return 'queued', None
    earliest = min(waits, key=lambda w: w['until'])
    return earliest['reason'], earliest['until']


def sourcing_progress(session, file, agents, now):
    groups = defaultdict(dict)
    guest = _guest(session, file, now, groups)
    start = int(datetime.fromtimestamp(now, ZoneInfo('Asia/Shanghai')).replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp())
    job = SourcingJob
    # Pending work can cross midnight. Exclude terminal imports without a worker claim.
    state = case(
        (job.state.in_(('success', 'failed')), job.state),
        (or_(CapturedProduct.payload_sha256.is_(None),
             CapturedProduct.payload_sha256 != job.capture_sha256), 'unconfirmed'),
        (job.state == 'waiting', 'account'),
        (job.state == 'queued', 'queued'),
        (and_(job.worker_token_id.is_not(None), job.lease_until > now, job.updated_at > now - AGENT_FRESH_SECONDS, job.updated_at <= now), 'running'),
        else_='unconfirmed')
    query = (select(Candidate.group_id, state, func.count(), func.min(job.lease_until), func.min(job.updated_at))
             .select_from(job).join(Candidate, Candidate.id == job.candidate_id)
             .outerjoin(CapturedProduct, CapturedProduct.candidate_id == Candidate.id)
             .where(job.operation == 'detail', or_(job.state.in_(('queued', 'waiting', 'running')),
                    and_(job.worker_token_id.is_not(None), job.updated_at.between(start, now))))
             .group_by(Candidate.group_id, state))
    counts = defaultdict(Counter)
    deadlines = {}
    for group, status, count, lease, updated in session.execute(query):
        counts[group][status] += count
        if status == 'running':
            deadlines[group] = min(lease, updated + AGENT_FRESH_SECONDS)
    for group, values in counts.items():
        reason, wait_until = None, None
        if values['unconfirmed']:
            reason = 'unconfirmed'
        elif values['account']:
            reason = 'account'
        elif values['queued'] and not values['running']:
            reason, wait_until = _queue_reason(agents, now)
        groups[group]['loginDetail'] = dict(total=values.total(), done=values['success'] + values['failed'],
                                            failed=values['failed'], running=values['running'],
                                            reason=reason, until=deadlines.get(group), waitUntil=wait_until)
    return {'observedAt': now, 'guestState': guest, 'groups': dict(groups)}
