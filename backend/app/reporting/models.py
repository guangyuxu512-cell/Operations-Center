from sqlalchemy import BigInteger, ForeignKey, Index, Integer, JSON, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.selection.models import Base


ACTIVITY_PREFIX = 'system-activity:'


class ReportingOutbox(Base):
    __tablename__ = 'ops_reporting_outbox'
    __table_args__ = (Index('ix_ops_reporting_pending', 'state', 'available_at', 'created_at'),
                      Index('ix_ops_reporting_order', 'ordering_key', 'state_sequence', 'state'),
                      Index('ix_ops_reporting_activity', 'ordering_key', 'state_sequence',
                            postgresql_where=text(f"ordering_key LIKE '{ACTIVITY_PREFIX}%'")
                            ).ddl_if(dialect='postgresql'))
    event_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    request_sha256: Mapped[str | None] = mapped_column(String(64))
    ordering_key: Mapped[str | None] = mapped_column(String(300))
    state_sequence: Mapped[int | None] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default='pending')
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    available_at: Mapped[int] = mapped_column(Integer, nullable=False)
    lease_id: Mapped[str | None] = mapped_column(String(36))
    lease_until: Mapped[int | None] = mapped_column(Integer)
    last_error: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    delivered_at: Mapped[int | None] = mapped_column(Integer)


class GroupActorState(Base):
    __tablename__ = 'ops_reporting_group_actors'
    group_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_groups.id', ondelete='CASCADE'), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    state_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    event_id: Mapped[str | None] = mapped_column(String(36))
    receipt: Mapped[dict | None] = mapped_column(JSON)


class GroupSnapshotState(Base):
    __tablename__ = 'ops_reporting_group_snapshots'
    collection: Mapped[str] = mapped_column(String(100), primary_key=True)
    sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    snapshot_id: Mapped[str] = mapped_column(String(36), nullable=False)
    part_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
