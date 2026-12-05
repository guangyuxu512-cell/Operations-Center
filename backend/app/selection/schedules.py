"""Durable, idempotent selection schedules owned by Operations."""
import asyncio
from datetime import UTC, datetime, time as local_time, timedelta
import logging
import time
from uuid import UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.selection.execution import create_run
from app.selection.models import SelectionSchedule, SelectionScheduleRun, Strategy
from app.selection.schemas import ScheduleUpdate
from app.selection.service import DomainError


logger = logging.getLogger(__name__)
SHANGHAI = ZoneInfo('Asia/Shanghai')


def _iso(value: int | None) -> str | None:
    return datetime.fromtimestamp(value, UTC).isoformat() if value is not None else None


def _next(rule: ScheduleUpdate, now: int) -> int:
    if rule.kind == 'hourly':
        return (now // 3600 + 1) * 3600
    current = datetime.fromtimestamp(now, SHANGHAI)
    candidate = datetime.combine(current.date(), local_time.fromisoformat(rule.local_time), SHANGHAI)
    if candidate.timestamp() <= now:
        candidate += timedelta(days=1)
    return int(candidate.timestamp())


def read_schedule(session: Session, strategy: Strategy) -> dict | None:
    row = session.scalar(select(SelectionSchedule).where(SelectionSchedule.strategy_id == strategy.id))
    if row is None:
        return None
    return {'schedule_id': row.id, 'strategy_id': row.strategy_id, 'name': strategy.name,
            'enabled': row.enabled, 'kind': row.kind, 'local_time': row.local_time,
            'interval_hours': row.interval_hours, 'next_run_at': _iso(row.next_run_at)}


def update_schedule(session: Session, strategy: Strategy, rule: ScheduleUpdate, *, now: int | None = None) -> dict:
    now = int(time.time()) if now is None else now
    row = session.scalar(select(SelectionSchedule).where(SelectionSchedule.strategy_id == strategy.id).with_for_update())
    if row is None:
        row = SelectionSchedule(id=str(uuid4()), strategy_id=strategy.id, enabled=False,
                                kind=rule.kind, created_at=now, updated_at=now)
        session.add(row)
    changed = (row.kind, row.local_time, row.interval_hours) != (rule.kind, rule.local_time, rule.interval_hours)
    activating = not row.enabled
    row.kind, row.local_time, row.interval_hours = rule.kind, rule.local_time, rule.interval_hours
    if not rule.enabled:
        row.next_run_at = None
    elif activating or changed or row.next_run_at is None:
        row.next_run_at = _next(rule, now)
    row.enabled, row.updated_at = rule.enabled, now
    session.commit()
    return read_schedule(session, strategy)


def list_runs(session: Session, strategy_id: str) -> list[dict]:
    rows = session.scalars(select(SelectionScheduleRun).join(SelectionSchedule,
        SelectionSchedule.id == SelectionScheduleRun.schedule_id).where(SelectionSchedule.strategy_id == strategy_id)
        .order_by(SelectionScheduleRun.scheduled_for.desc(), SelectionScheduleRun.id.desc()).limit(30)).all()
    return [{'run_id': row.id, 'scheduled_for': _iso(row.scheduled_for), 'state': row.state,
             'attempts': 1, 'error_code': row.error_code, 'operations_run_id': row.operations_run_id} for row in rows]


def trigger_once(session: Session, settings, *, now: int | None = None) -> bool:
    if not settings.local_schedule_enabled or not settings.selection_enabled:
        return False
    now = int(time.time()) if now is None else now
    due = (SelectionSchedule.enabled.is_(True), SelectionSchedule.next_run_at <= now)
    # Schedule edits and deletion take the strategy lock before the schedule lock.
    strategy = session.scalar(select(Strategy).join(SelectionSchedule)
        .where(Strategy.deleted_at.is_(None), *due)
        .order_by(SelectionSchedule.next_run_at, SelectionSchedule.id)
        .with_for_update(of=Strategy, skip_locked=True).limit(1))
    if strategy is None:
        session.rollback()
        return False
    schedule = session.scalar(select(SelectionSchedule)
        .where(SelectionSchedule.strategy_id == strategy.id, *due).with_for_update())
    if schedule is None:
        session.rollback()
        return False
    step = 86400 if schedule.kind == 'daily' else schedule.interval_hours * 3600
    occurrence = schedule.next_run_at + ((now - schedule.next_run_at) // step) * step
    schedule.next_run_at, schedule.updated_at = occurrence + step, now
    key = str(uuid5(UUID(schedule.id), f'operations-selection:{occurrence}'))
    record = SelectionScheduleRun(id=str(uuid4()), schedule_id=schedule.id, scheduled_for=occurrence,
                                  submission_key=key, state='failed', created_at=now)
    session.add(record)
    if not strategy.enabled:
        record.error_code = 'STRATEGY_UNAVAILABLE'
    else:
        try:
            result = create_run(session, settings, strategy.id, key, strategy.version, commit=False)
            record.state, record.operations_run_id = 'sent', result['runId']
        except DomainError:
            record.error_code = 'STRATEGY_INVALID'
    session.commit()
    return True


async def run_forever(app) -> None:
    while True:
        try:
            for _ in range(20):
                with app.state.database.sessions() as session:
                    if not trigger_once(session, app.state.settings):
                        break
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning('Selection scheduler failed (%s)', type(error).__name__)
        await asyncio.sleep(10)
