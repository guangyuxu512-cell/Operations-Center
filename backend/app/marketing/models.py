"""Store only dispatch metadata and non-sensitive marketing receipts."""
from sqlalchemy import CheckConstraint, Index, Integer, JSON, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.selection.models import Base


LEDGER_PENDING = "operation <> 'list' AND (ledger_state IS NULL OR ledger_state <> state)"


class ShopPricing(Base):
    """One revision per actual Douyin shop. Device and window are deliberately absent."""
    __tablename__ = 'ops_shop_pricing'
    platform_shop_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    shop_name: Mapped[str] = mapped_column(String(200), nullable=False)
    terms: Mapped[dict | None] = mapped_column(JSON)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False)


class MarketingRun(Base):
    __tablename__ = 'ops_marketing_runs'
    __table_args__ = (
        UniqueConstraint('request_key', name='uq_ops_marketing_request'),
        CheckConstraint("operation IN ('list', 'add', 'create', 'remove')", name='ck_ops_marketing_operation'),
        CheckConstraint("state IN ('queued', 'running', 'succeeded', 'failed', 'unknown', 'resolved')",
                        name='ck_ops_marketing_state'),
        CheckConstraint("operation NOT IN ('add', 'remove') OR activity_id IS NOT NULL",
                        name='ck_ops_marketing_activity'),
        Index('ix_ops_marketing_ledger_pending', 'platform_shop_id', 'created_at', 'id',
              postgresql_where=text(LEDGER_PENDING), sqlite_where=text(LEDGER_PENDING)),
        Index('ix_ops_marketing_shop_created', 'platform_shop_id', 'created_at'),
        Index('uq_ops_marketing_active_activity', 'platform_shop_id', 'activity_id', unique=True,
              sqlite_where=text("operation IN ('add', 'remove') AND state IN ('queued', 'running', 'unknown')"),
              postgresql_where=text("operation IN ('add', 'remove') AND state IN ('queued', 'running', 'unknown')")),
        Index('uq_ops_marketing_active_create', 'platform_shop_id', unique=True,
              sqlite_where=text("operation = 'create' AND state IN ('queued', 'running', 'unknown')"),
              postgresql_where=text("operation = 'create' AND state IN ('queued', 'running', 'unknown')")),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    request_key: Mapped[str] = mapped_column(String(36), nullable=False)
    device_id: Mapped[str] = mapped_column(String(36), nullable=False)
    local_shop_id: Mapped[str] = mapped_column(String(160), nullable=False)
    platform_shop_id: Mapped[str] = mapped_column(String(160), nullable=False)
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    activity_id: Mapped[str | None] = mapped_column(String(64))
    request: Mapped[dict] = mapped_column(JSON, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    ledger_state: Mapped[str | None] = mapped_column(String(16), deferred=True)
    result: Mapped[dict | None] = mapped_column(JSON)
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)
