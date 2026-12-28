"""Shared ledger. A reservation never dispatches or retries a business command."""
import logging
from contextlib import contextmanager
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import JSON, CheckConstraint, Index, Integer, String, and_, case, delete, func, literal_column, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, aliased, mapped_column

from app.ledger_rules import SOURCE
from app.selection.models import Base

log = logging.getLogger(__name__)
DAY = 86400

# The patrol reads unfinished individual work, even when the item moved groups.
# Keep this predicate literal so prepared statements can use the partial index.
OPEN_ITEMS = ("object_type <> 'batch' AND closed_at IS NULL "
              "AND state <> 'completed' AND state <> 'failed'")


class TaskType(Base):
    """The live, reusable definition only. Tasks keep their own acceptance snapshot."""
    __tablename__ = 'ops_ledger_types'
    kind: Mapped[str] = mapped_column(String(40), primary_key=True)
    name_key: Mapped[str] = mapped_column(String(256), unique=True)
    owner: Mapped[str] = mapped_column(String(64))
    definition: Mapped[dict] = mapped_column(JSON)
    updated_at: Mapped[int] = mapped_column(Integer)


class Task(Base):
    __tablename__ = 'ops_task_ledger'
    __table_args__ = (
        CheckConstraint("state in ('pending','running','retry','review','completed','failed')", name='ck_ops_task_state'),
        Index('uq_ops_task_open_round', 'kind', 'source_scope', 'object_type', 'object_id', 'shop_id',
              text("(COALESCE(detail ->> 'promotionRequestKey', ''))"),
              unique=True, sqlite_where=text('closed_at IS NULL'), postgresql_where=text('closed_at IS NULL')),
        Index('ix_ops_promotion_library', text("((detail ->> 'productLibraryId'))"), 'id',
              sqlite_where=text("kind='promotion' AND detail ->> 'promotionRequestKey' IS NOT NULL"),
              postgresql_where=text("kind='promotion' AND detail ->> 'promotionRequestKey' IS NOT NULL")),
        Index('ix_ops_task_created', 'created_at', 'id'),
        Index('ix_ops_task_open_progress', 'kind', 'step', 'reason', 'state', 'lease_until',
              postgresql_include=['progress_at', 'created_at', 'id'],
              postgresql_where=text(OPEN_ITEMS)).ddl_if(dialect='postgresql'),
        Index('ix_ops_task_object_time', 'object_id', 'created_at', 'id'),
        Index('ix_ops_task_listing_product', text("((detail ->> 'platformProductId'))"),
              sqlite_where=text("kind='listing'"), postgresql_where=text("kind='listing'")),
        Index('ix_ops_task_listing_shop', 'source_scope', 'shop_id', 'created_at', 'id',
              sqlite_where=text("kind='listing' AND detail ->> 'platformShopId' IS NOT NULL"),
              postgresql_where=text("kind='listing' AND detail ->> 'platformShopId' IS NOT NULL")),
        Index('uq_ops_task_batch_object', 'batch_id', 'object_id', unique=True,
              sqlite_where=text('batch_id IS NOT NULL'), postgresql_where=text('batch_id IS NOT NULL')),
        Index('ix_ops_task_live_summary', 'kind', 'state', 'step', 'result_type', 'reason', 'lease_until', 'shop_id',
              sqlite_where=text("object_type <> 'batch' AND (closed_at IS NULL OR state='running')"),
              postgresql_where=text("object_type <> 'batch' AND (closed_at IS NULL OR state='running')")),
        Index('ix_ops_task_summary', 'kind', 'source_scope', 'shop_id', 'state', 'step', 'result_type', 'reason', 'lease_until',
              sqlite_where=text("object_type <> 'batch'"), postgresql_where=text("object_type <> 'batch'")),
        Index('ix_ops_task_retire_parent', 'closed_at', 'id',
              sqlite_where=text("origin='batch' AND batch_id IS NULL AND summary_event_id IS NULL AND closed_at IS NOT NULL"),
              postgresql_where=text("origin='batch' AND batch_id IS NULL AND summary_event_id IS NULL AND closed_at IS NOT NULL")),
        Index('ix_ops_task_retire', 'closed_at', 'id',
              sqlite_where=text('batch_id IS NULL AND closed_at IS NOT NULL'),
              postgresql_where=text('batch_id IS NULL AND closed_at IS NOT NULL')),
        Index('ix_ops_task_shop_time', 'shop_id', 'created_at', 'id',
              sqlite_where=text("shop_id <> ''"), postgresql_where=text("shop_id <> ''")),
        Index('ix_ops_task_kind_state', 'kind', 'state', 'created_at', 'id'),
        Index('ix_ops_task_owner_state', 'owner_window', 'state', 'created_at', 'id'),
        Index('ix_ops_task_group', 'kind', 'group_id', 'state', 'finished_at'),
        Index('ix_ops_task_scope_history', 'kind', 'source_scope', 'object_type', 'object_id', 'shop_id', 'created_at'),
        Index('ix_ops_task_rollup', 'closed_at', 'id', sqlite_where=text('closed_at IS NOT NULL AND summary_event_id IS NULL'),
              postgresql_where=text('closed_at IS NOT NULL AND summary_event_id IS NULL')),
        Index('ix_ops_task_closed', 'closed_at', sqlite_where=text('closed_at IS NOT NULL'),
              postgresql_where=text('closed_at IS NOT NULL')),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(36), unique=True)
    kind: Mapped[str] = mapped_column(String(40))
    owner_window: Mapped[int | None] = mapped_column(Integer)
    source_scope: Mapped[str] = mapped_column(String(48), default=SOURCE, server_default=SOURCE)
    shop_id: Mapped[str] = mapped_column(String(40), default='', server_default='')
    rule_version: Mapped[int] = mapped_column(Integer, default=1, server_default='1')
    attempt_id: Mapped[str | None] = mapped_column(String(36))
    batch_id: Mapped[str | None] = mapped_column(String(36))
    lease_until: Mapped[int | None] = mapped_column(Integer)
    result_type: Mapped[str | None] = mapped_column(String(16))
    closed_at: Mapped[int | None] = mapped_column(Integer)
    summary_event_id: Mapped[str | None] = mapped_column(String(36))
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
def shadow_write(session, *, retry=None):
    # Flush business changes outside the savepoint: never swallow a business error.
    session.flush()
    try:
        connection = session.connection()
        if connection.dialect.name == 'sqlite' and not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql('BEGIN')
        with session.begin_nested():
            if connection.dialect.name == 'postgresql':
                prior = session.scalar(text('SHOW lock_timeout'))
                session.execute(text("SET LOCAL lock_timeout = '350ms'"))
            yield
            session.flush()
            if connection.dialect.name == 'postgresql':
                session.execute(text("SELECT set_config('lock_timeout', :prior, true)"), {'prior': prior})
    except Exception as exc:
        log.warning('Ledger observation deferred (%s)', type(exc).__name__)
        if retry and session.info.get('shared_ledger'):
            # Keep a local pointer, never a second business command or a copy of the capture.
            from app.ledger_recovery import defer
            with shadow_write(session):
                defer(session, retry)


def current(session, kind, object_type, object_id, source=SOURCE, shop=''):
    return session.scalar(select(Task).where(Task.kind == kind, Task.object_type == object_type,
        Task.object_id == object_id, Task.source_scope == source, Task.shop_id == shop, Task.closed_at.is_(None)).with_for_update())


def visible_state(now, batches=True):
    # A pre-submit lease expires without a sweep or a fabricated progress event.
    expired = and_(Task.state == 'running', Task.lease_until <= now)
    if not batches:
        expired = and_(expired, Task.origin == 'product-ai')
    return case((expired, 'pending'), else_=Task.state)


def registration(*, kind, window, object_type, object_id, group, origin, now, step, event):
    registration = str(uuid5(NAMESPACE_URL, f'ops:{kind}:{object_type}:{object_id}:{group}:{event}'))
    return Task(id=str(uuid4()), kind=kind, owner_window=window, object_type=object_type, object_id=object_id,
                event_id=registration, group_id=group, state='pending', step=step, origin=origin,
                progress_at=now if origin == 'entry' else None, created_at=now, detail={}, sequence=1, retries=0)


def advance(task, now, state, step, reason=None, *, evidence=None, retries=None, progress=True, force=False):
    """Record a changed observation only. Polling cannot keep an idle task alive."""
    if task.closed_at is not None or now < (task.progress_at or task.created_at):
        return
    changed = (task.state, task.step, task.reason) != (state, step, reason)
    if not force and not changed and (evidence or {}) == task.detail.get('evidence', {}):
        return
    task.sequence += 1
    task.state, task.step, task.reason = state, step, reason
    if progress:
        task.progress_at = now
    task.finished_at = now if state in ('completed', 'failed') else None
    if task.finished_at and task.origin != 'external':
        task.result_type = 'business'
        if task.left_at is not None:
            task.closed_at = now
    if retries is not None:
        task.retries = max(task.retries, retries)
    trail = list(task.detail.get('trail', []))
    # Identical progress samples are acknowledged via the outbox, not appended as transitions.
    if not trail or changed:
        trail.append(dict(at=now, seq=task.sequence, state=state, step=step, reason=reason))
    task.detail = {**task.detail, 'evidence': evidence or {}, 'trail': trail}


def expire(session, now, *, require_ack=False):
    from app.reporting.models import ReportingOutbox
    # Never retire a review, an unresolved request or an unacknowledged daily delta.
    settled = [Task.closed_at < now - 90 * DAY, Task.state.in_(('completed', 'failed')),
               func.coalesce(Task.detail['linkState'].as_string(), '').not_in(('pending','partial'))]
    acknowledged = Task.summary_event_id.in_(select(ReportingOutbox.event_id).where(ReportingOutbox.state=='sent'))
    eligible = acknowledged if require_ack else (
        acknowledged | ((Task.origin != 'external') & Task.summary_event_id.is_(None)))
    ids = list(session.scalars(select(Task.id).where(*settled, eligible, Task.batch_id.is_(None),
                          Task.object_type != 'batch').order_by(Task.closed_at, Task.id)
                          .limit(500).with_for_update(skip_locked=True)))
    # Missing receipts retain only their own batch, never block later batches.
    parent = aliased(Task)
    received = select(func.count()).where(Task.batch_id == parent.id, *settled, acknowledged).correlate(parent)
    # The constant keeps the partial-index predicate visible in prepared plans.
    group = session.scalar(select(parent).where(parent.batch_id.is_(None), parent.origin == literal_column("'batch'"),
        parent.summary_event_id.is_(None), parent.closed_at < now - 90 * DAY,
        received.scalar_subquery() == parent.detail['size'].as_integer())
        .order_by(parent.closed_at, parent.id).limit(1).with_for_update(skip_locked=True))
    if group and group.object_type == 'batch' and group.state == 'completed':
        children = session.scalars(select(Task.id).where(Task.batch_id == group.id)).all()
        if len(children) == group.detail['size']:
            ids.extend([group.id, *children])
    if ids:
        # Keep the compact first ACK as a replay fence, even when task details have expired.
        session.execute(delete(ReportingOutbox).where(ReportingOutbox.state=='recorded',
                        ReportingOutbox.state_sequence>1,
                        ReportingOutbox.ordering_key.in_(['ledger:'+i for i in ids])).execution_options(synchronize_session=False))
        session.execute(delete(Task).where(Task.id.in_(ids)).execution_options(synchronize_session=False))
