from decimal import Decimal

from sqlalchemy import (JSON, BigInteger, Boolean, CheckConstraint, ForeignKey, ForeignKeyConstraint, Index,
                        Integer, Numeric, String, UniqueConstraint, text)
from sqlalchemy.orm import Mapped, mapped_column

from app.selection.models import Base, partial_index


class SourceOffer(Base):
    __tablename__ = 'ops_source_offers'
    __table_args__ = (
        UniqueConstraint('id', 'candidate_id', name='uq_source_offer_candidate'),
        UniqueConstraint('candidate_id', 'url_hash', name='uq_source_candidate_url'),
        CheckConstraint("platform IN ('pinduoduo','1688','other')", name='ck_source_platform'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    candidate_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_candidates.id', ondelete='CASCADE'), nullable=False, index=True)
    platform: Mapped[str] = mapped_column(String(16), nullable=False)
    url: Mapped[str] = mapped_column(String(2048), nullable=False)
    url_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False, default='')
    ai_info: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SourceMatch(Base):
    __tablename__ = 'ops_source_matches'
    __table_args__ = (
        ForeignKeyConstraint(['offer_id', 'candidate_id'], ['ops_source_offers.id', 'ops_source_offers.candidate_id'], ondelete='CASCADE'),
        UniqueConstraint('offer_id', 'library_product_id', 'sku_id', 'source_spec', name='uq_source_match_spec'),
        CheckConstraint('quantity >= 1 AND quantity <= 100000', name='ck_source_match_quantity'),
        CheckConstraint('unit_price IS NULL OR unit_price >= 0', name='ck_source_match_price'),
        CheckConstraint('shipping IS NULL OR shipping >= 0', name='ck_source_match_shipping'),
        Index('uq_source_selected_sku', 'candidate_id', 'library_product_id', 'sku_id', unique=True,
              sqlite_where=text('selected = 1'), postgresql_where=text('selected IS TRUE')),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    offer_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    candidate_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    library_product_id: Mapped[str] = mapped_column(String(160), nullable=False)
    sku_id: Mapped[str] = mapped_column(String(200), nullable=False)
    merchant_code: Mapped[str | None] = mapped_column(String(200), index=True)
    sku_name: Mapped[str] = mapped_column(String(500), nullable=False)
    source_spec: Mapped[str] = mapped_column(String(300), nullable=False)
    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    shipping: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    price_recorded_at: Mapped[int | None] = mapped_column(Integer)
    selected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ai_info: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SourcingDraft(Base):
    """AI decisions are separate from the current local collection product."""
    __tablename__ = 'ops_sourcing_drafts'
    candidate_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_candidates.id', ondelete='CASCADE'), primary_key=True)
    capture_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SkuDeletionReceipt(Base):
    """Idempotency receipt for a caller's explicit batch deletion."""
    __tablename__ = 'ops_sku_deletion_receipts'
    candidate_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_candidates.id', ondelete='CASCADE'), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    result: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SourcingJob(Base):
    """One image search or one supplier detail read by a local account worker."""
    __tablename__ = 'ops_sourcing_jobs'
    __table_args__ = (
        Index('uq_ops_sourcing_worker_slot', 'worker_token_id', 'worker_slot', unique=True,
              sqlite_where=text("state = 'running'"), postgresql_where=text("state = 'running'")),
        partial_index('ix_ops_sourcing_poll', 'created_at', 'id', where="state IN ('queued','waiting','running')"),
        partial_index('ix_ops_sourcing_detail_time', 'updated_at',
                      where="operation = 'detail' AND worker_token_id IS NOT NULL"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    candidate_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_candidates.id', ondelete='CASCADE'), nullable=False, index=True)
    capture_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    offer_id: Mapped[str | None] = mapped_column(String(30))
    source_sku_id: Mapped[str | None] = mapped_column(String(200))
    source_image_url: Mapped[str | None] = mapped_column(String(4096))
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    worker_token_id: Mapped[str | None] = mapped_column(String(32))
    worker_slot: Mapped[str | None] = mapped_column(String(36))
    lease_id: Mapped[str | None] = mapped_column(String(36))
    lease_until: Mapped[int | None] = mapped_column(Integer)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    result: Mapped[dict | None] = mapped_column(JSON)
    result_sha256: Mapped[str | None] = mapped_column(String(64))
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SourcingAgentPresence(Base):
    """Non-sensitive account status reported by one independent local installation."""
    __tablename__ = 'ops_sourcing_agent_presence'
    worker_token_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    installation_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    device_name: Mapped[str] = mapped_column(String(100), nullable=False)
    app_version: Mapped[str] = mapped_column(String(32), nullable=False)
    accounts: Mapped[list] = mapped_column(JSON, nullable=False)
    last_seen_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SourcingTransfer(Base):
    __tablename__ = 'ops_sourcing_transfers'
    __table_args__ = (Index('ix_ops_sourcing_transfers_product_id', 'product_id',
                            sqlite_where=text('product_id IS NOT NULL'),
                            postgresql_where=text('product_id IS NOT NULL')),)
    candidate_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_candidates.id', ondelete='CASCADE'), primary_key=True)
    capture_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    draft_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    group_id: Mapped[str | None] = mapped_column(String(36))
    product_id: Mapped[str | None] = mapped_column(String(160))
    cost_snapshot: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SkuCodeSequence(Base):
    """One transactional counter for all newly assigned merchant codes."""
    __tablename__ = 'ops_sku_code_sequence'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_value: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)


class SkuCodeAssignment(Base):
    """Keep an assignment even if its candidate is later removed and recreated."""
    __tablename__ = 'ops_sku_code_assignments'
    __table_args__ = (UniqueConstraint('merchant_code', name='uq_ops_assigned_merchant_code'),)
    platform: Mapped[str] = mapped_column(String(24), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    sku_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    merchant_code: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)


class ProductPricingPlan(Base):
    """One promotion shared by every SKU of the candidate."""
    __tablename__ = 'ops_product_pricing_plans'
    __table_args__ = (CheckConstraint('discount_zhe > 0 AND discount_zhe <= 10', name='ck_product_plan_discount'),)
    candidate_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_candidates.id', ondelete='CASCADE'), primary_key=True)
    discount_zhe: Mapped[Decimal] = mapped_column(Numeric(4, 2), nullable=False)
    stages: Mapped[list] = mapped_column(JSON, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SkuPricingPlan(Base):
    """SKU prices and the promotion snapshot from before shared pricing."""
    __tablename__ = 'ops_sku_pricing_plans'
    __table_args__ = (
        CheckConstraint('normal_price > 0 AND listing_price > 0', name='ck_sku_plan_prices'),
        CheckConstraint('discount_zhe > 0 AND discount_zhe <= 10', name='ck_sku_plan_discount'),
    )
    candidate_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_candidates.id', ondelete='CASCADE'), primary_key=True)
    sku_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    capture_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    merchant_code: Mapped[str] = mapped_column(String(200), nullable=False)
    normal_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    discount_zhe: Mapped[Decimal] = mapped_column(Numeric(4, 2), nullable=False)
    listing_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    stages: Mapped[list] = mapped_column(JSON, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)
