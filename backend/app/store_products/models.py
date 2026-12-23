from sqlalchemy import JSON, Boolean, ForeignKey, Index, Integer, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.selection.models import Base


class StoreProductGroup(Base):
    __tablename__ = 'ops_store_product_groups'
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    name_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)


class StoreProduct(Base):
    __tablename__ = 'ops_store_products'
    __table_args__ = (Index('ix_ops_store_product_identity', 'product_id', 'visible', 'platform_shop_id'),
                      Index('ix_ops_store_products_filter', 'platform_shop_id', 'visible', 'state'),
                      Index('ix_ops_store_products_order', 'platform_shop_id', 'visible', 'product_id', 'state'))
    platform_shop_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    state: Mapped[str] = mapped_column(String(16), primary_key=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    image_url: Mapped[str | None] = mapped_column(String(900))
    product_url: Mapped[str | None] = mapped_column(String(900))
    platform_data: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    platform_data_fetched_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    visible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    fetched_at: Mapped[int] = mapped_column(Integer, nullable=False)


class StoreProductAssignment(Base):
    __tablename__ = 'ops_store_product_assignments'
    __table_args__ = (Index('ix_ops_store_assign_group_shop_product', 'group_id', 'platform_shop_id', 'product_id'),)
    platform_shop_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    group_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_store_product_groups.id', ondelete='RESTRICT'),
                                          nullable=False, index=True)


class StoreSync(Base):
    __tablename__ = 'ops_store_product_syncs'
    __table_args__ = (
        Index('uq_ops_store_sync_active', 'platform_shop_id', unique=True,
              sqlite_where=text("state IN ('queued', 'running')"),
              postgresql_where=text("state IN ('queued', 'running')")),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    request_key: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    device_id: Mapped[str] = mapped_column(String(36), nullable=False)
    local_shop_id: Mapped[str] = mapped_column(String(160), nullable=False)
    platform_shop_id: Mapped[str] = mapped_column(String(160), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    execution_owner: Mapped[str] = mapped_column(String(12), nullable=False, default='legacy', server_default='legacy')
    expected_total: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(64))
    page_size: Mapped[int] = mapped_column(Integer, nullable=False, default=20, server_default=text('20'))
    include_platform_data: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text('false'))
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class StoreDispatch(Base):
    __tablename__ = 'ops_store_product_dispatches'
    __table_args__ = (UniqueConstraint('sync_id', 'product_state', 'page', 'attempt', name='uq_ops_store_sync_page_attempt'),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    sync_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_store_product_syncs.id', ondelete='CASCADE'), nullable=False, index=True)
    product_state: Mapped[str] = mapped_column(String(16), nullable=False)
    page: Mapped[int] = mapped_column(Integer, nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    center_task_id: Mapped[str | None] = mapped_column(String(36), unique=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    payload_sha256: Mapped[str | None] = mapped_column(String(64))
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class StoreObservation(Base):
    __tablename__ = 'ops_store_product_observations'
    sync_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_store_product_syncs.id', ondelete='CASCADE'), primary_key=True)
    state: Mapped[str] = mapped_column(String(16), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    image_url: Mapped[str | None] = mapped_column(String(900))
    product_url: Mapped[str | None] = mapped_column(String(900))
    platform_data: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
