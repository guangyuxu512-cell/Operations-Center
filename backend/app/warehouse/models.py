"""Store only dispatch metadata and non-sensitive warehouse receipts."""
from sqlalchemy import CheckConstraint, Index, Integer, JSON, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.selection.models import Base


class WarehouseRun(Base):
    __tablename__ = 'ops_warehouse_runs'
    __table_args__ = (
        UniqueConstraint('request_key', name='uq_ops_warehouse_request'),
        CheckConstraint("operation IN ('online', 'offline')", name='ck_ops_warehouse_operation'),
        CheckConstraint("state IN ('queued', 'running', 'succeeded', 'failed', 'unknown', 'resolved')",
                        name='ck_ops_warehouse_state'),
        Index('ix_ops_warehouse_shop_created', 'platform_shop_id', 'created_at'),
        # One outstanding write per product: an uncertain result locks the
        # product (either direction) until a human reconciles it.
        Index('uq_ops_warehouse_active_product', 'platform_shop_id', 'product_id', unique=True,
              sqlite_where=text("state IN ('queued', 'running', 'unknown')"),
              postgresql_where=text("state IN ('queued', 'running', 'unknown')")),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    request_key: Mapped[str] = mapped_column(String(36), nullable=False)
    device_id: Mapped[str] = mapped_column(String(36), nullable=False)
    local_shop_id: Mapped[str] = mapped_column(String(160), nullable=False)
    platform_shop_id: Mapped[str] = mapped_column(String(160), nullable=False)
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False)
    request: Mapped[dict] = mapped_column(JSON, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    result: Mapped[dict | None] = mapped_column(JSON)
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)
