"""Shared shadow ledger. No dispatch, claims, synthetic heartbeats or business retries."""
import logging
from contextlib import contextmanager
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import JSON, CheckConstraint, Index, Integer, String, delete, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.selection.models import Base

log = logging.getLogger(__name__)
DAY = 86400


class Task(Base):
    __tablename__ = 'ops_task_ledger'
    __table_args__ = (
        CheckConstraint("state in ('pending','running','retry','review','completed')", name='ck_ops_task_state'),
        Index('uq_ops_task_current', 'kind', 'object_type', 'object_id', unique=True,
              sqlite_where=text('left_at IS NULL'), postgresql_where=text('left_at IS NULL')),
        Index('ix_ops_task_owner_state', 'owner_window', 'state', 'created_at', 'id'),
        Index('ix_ops_task_group', 'kind', 'group_id', 'state', 'finished_at'),
        Index('ix_ops_task_history', 'kind', 'object_type', 'object_id', 'created_at'),
        Index('ix_ops_task_expiry', 'finished_at', sqlite_where=text('finished_at IS NOT NULL'),
              postgresql_where=text('finished_at IS NOT NULL')),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(36), unique=True)
    kind: Mapped[str] = mapped_column(String(40))
    owner_window: Mapped[int] = mapped_column(Integer)
    object_type: Mapped[str] = mapped_column(String(32))
    object_id: Mapped[str] = mapped_column(String(160))
    group_id: Mapped[str] = mapped_column(String(36))
    origin: Mapped[str] = mapped_column(String(16))
    state: Mapped[str] = mapped_column(String(16))
    step: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str | None] = mapped_column(String(64))
    retries: Mapped[int] = mapped_column(Integer, default=0)
    sequence: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[int] = mapped_column(Integer)
    progress_at: Mapped[int | None] = mapped_column(Integer)
    finished_at: Mapped[int | None] = mapped_column(Integer)
    left_at: Mapped[int | None] = mapped_column(Integer)
    detail: Mapped[dict] = mapped_column(JSON().with_variant(JSONB(), 'postgresql'), default=dict)


@contextmanager
def shadow_write(session):
    # Flush business changes outside the savepoint: never swallow a business error.
    session.flush()
    try:
        connection = session.connection()
        if connection.dialect.name == 'sqlite' and not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql('BEGIN')
        with session.begin_nested():
            yield
    except Exception as exc:
        log.warning('Ledger observation deferred (%s)', type(exc).__name__)


def current(session, kind, object_type, object_id):
    return session.scalar(select(Task).where(Task.kind == kind, Task.object_type == object_type,
        Task.object_id == object_id, Task.left_at.is_(None)).with_for_update())


def registration(*, kind, window, object_type, object_id, group, origin, now, step, event):
    registration = str(uuid5(NAMESPACE_URL, f'ops:{kind}:{object_type}:{object_id}:{group}:{event}'))
    return Task(id=str(uuid4()), kind=kind, owner_window=window, object_type=object_type, object_id=object_id,
                event_id=registration, group_id=group, state='pending', step=step, origin=origin,
                progress_at=now if origin == 'entry' else None, created_at=now, detail={}, sequence=1, retries=0)


def advance(task, now, state, step, reason=None, *, evidence=None, retries=None, progress=True):
    """Record a changed observation only. Polling cannot keep an idle task alive."""
    if task.left_at is not None or now < (task.progress_at or task.created_at):
        return
    changed = (task.state, task.step, task.reason) != (state, step, reason)
    if not changed and (evidence or {}) == task.detail.get('evidence', {}):
        return
    task.sequence += 1
    task.state, task.step, task.reason = state, step, reason
    if progress:
        task.progress_at = now
    task.finished_at = now if state == 'completed' else None
    if retries is not None:
        task.retries = max(task.retries, retries)
    trail = [e for e in task.detail.get('trail', []) if e['at'] > now - 30 * DAY]
    trail.append(dict(at=now, seq=task.sequence, state=state, step=step, reason=reason))
    task.detail = {'evidence': evidence or {}, 'trail': trail[-32:]}


def expire(session, now):
    # Keep outstanding reviews and current membership (including completed items).
    ids = select(Task.id).where(Task.left_at.is_not(None), Task.state == 'completed',
        Task.finished_at < now - 90 * DAY, Task.left_at < now - 90 * DAY).limit(500)
    session.execute(delete(Task).where(Task.id.in_(ids)).execution_options(synchronize_session=False))
    stale = select(Task).where(Task.created_at <= now - 30 * DAY,
        Task.detail['trail'][0]['at'].as_integer() <= now - 30 * DAY).limit(500).with_for_update(skip_locked=True)
    for task in session.scalars(stale):
        task.detail = {**task.detail, 'trail': [e for e in task.detail['trail'] if e['at'] > now - 30 * DAY]}
