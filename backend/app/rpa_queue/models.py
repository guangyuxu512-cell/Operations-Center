"""Persist only non-sensitive dispatch metadata and fenced receipts."""
from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Index, Integer, JSON, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.selection.models import Base


class RpaTask(Base):
    __tablename__ = 'ops_rpa_tasks'
    __table_args__ = (
        UniqueConstraint('kind', 'dispatch_id', name='uq_ops_rpa_dispatch'),
        CheckConstraint("kind IN ('selection', 'store', 'marketing', 'warehouse', 'jiancent')", name='ck_ops_rpa_kind'),
        CheckConstraint("state IN ('pending', 'pending_v2', 'pending_v3', 'pending_wh', 'pending_jc', 'running', 'done')",
                        name='ck_ops_rpa_state'),
        Index('ix_ops_rpa_device_queue', 'device_id', 'state', 'created_at', 'id'),
        Index('ix_ops_rpa_device_shop_queue', 'device_id', 'state', 'platform_shop_id', 'created_at', 'id'),
        Index('ix_ops_rpa_jc_recent', 'device_id', 'kind', 'finished_at'),
        Index('ix_ops_rpa_jc_cursor', 'device_id', 'kind', 'platform_shop_id', 'page_key'),
        Index('ix_ops_rpa_state_lease', 'state', 'lease_until'),
        Index('ix_ops_rpa_shop_recent', 'platform_shop_id', 'finished_at'),
        Index('uq_ops_rpa_running_write_shop', 'platform_shop_id', unique=True,
              sqlite_where=text("state = 'running' AND (kind <> 'jiancent' OR "
                                "coalesce(request ->> 'executorMode', '') <> 'direct-v1')"),
              postgresql_where=text("state = 'running' AND (kind <> 'jiancent' OR "
                                    "coalesce(request ->> 'executorMode', '') <> 'direct-v1')")),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    dispatch_id: Mapped[str] = mapped_column(String(36), nullable=False)
    device_id: Mapped[str] = mapped_column(String(36), nullable=False)
    local_shop_id: Mapped[str] = mapped_column(String(160), nullable=False)
    platform_shop_id: Mapped[str] = mapped_column(String(160), nullable=False)
    skill_id: Mapped[str] = mapped_column(String(200), nullable=False)
    request: Mapped[dict] = mapped_column(JSON, nullable=False)
    shadow_result: Mapped[dict | None] = mapped_column(JSON, deferred=True)
    pace_scope: Mapped[str | None] = mapped_column(String(80))
    page_key: Mapped[int | None] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    credential_hash: Mapped[str | None] = mapped_column(String(64))
    lease_until: Mapped[int | None] = mapped_column(Integer)
    payload_sha256: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)
    finished_at: Mapped[int | None] = mapped_column(Integer)


class JiancentPoolSnapshot(Base):
    """Latest verified shop pairs only. No credentials, task data, names or history."""
    __tablename__ = 'ops_jiancent_pool'
    device_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(36), nullable=False)
    instance_id: Mapped[str] = mapped_column(String(36), nullable=False)
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    shops: Mapped[list | dict] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class RpaRetryReceipt(Base):
    """Fence retry acknowledgements even after a newer attempt is claimed."""
    __tablename__ = 'ops_rpa_retry_receipts'

    task_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_rpa_tasks.id', ondelete='CASCADE'), primary_key=True)
    attempt: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_id: Mapped[str] = mapped_column(String(36), nullable=False)
    credential_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
