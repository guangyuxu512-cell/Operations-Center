from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


SOURCE_GROUP_ID = str(uuid5(NAMESPACE_URL, "siyuai:operations:source-group:v1"))
READY_GROUP_ID = str(uuid5(NAMESPACE_URL, "siyuai:operations:ready-group:v1"))


class Base(DeclarativeBase):
    pass


def partial_index(name, *columns, where):
    predicate = text(where)
    return Index(name, *columns, postgresql_where=predicate, sqlite_where=predicate)


class Group(Base):
    __tablename__ = "ops_groups"
    __table_args__ = (
        CheckConstraint("purpose IN ('sourcing', 'ready', 'custom')", name="ck_group_purpose"),
        UniqueConstraint("name_key", name="uq_group_name"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    name_key: Mapped[str] = mapped_column(String(200), nullable=False)
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)
    ledger_rule: Mapped[str | None] = mapped_column(String(48))
    ledger_window: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)


class Candidate(Base):
    __tablename__ = "ops_candidates"
    __table_args__ = (
        UniqueConstraint("platform", "product_id", name="uq_candidate_source"),
        CheckConstraint("source_status IN ('pending', 'approved', 'rejected')", name="ck_source_status"),
        Index('ix_ops_candidate_group_order', 'group_id', text('selected_at DESC'), 'id'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    platform: Mapped[str] = mapped_column(String(24), nullable=False)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False)
    category_path: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    group_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("ops_groups.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    source_status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    source_reference: Mapped[str | None] = mapped_column(String(500))
    source_note: Mapped[str | None] = mapped_column(String(1000))
    selection_context: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    selected_at: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class Strategy(Base):
    __tablename__ = "ops_strategies"
    __table_args__ = (
        UniqueConstraint("name_key", name="uq_strategy_name"),
        CheckConstraint(
            "(deleted_at IS NULL AND name_key IS NOT NULL) OR "
            "(deleted_at IS NOT NULL AND NOT enabled AND name_key IS NULL AND target_group_id IS NULL)",
            name="ck_ops_strategy_deleted",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    name_key: Mapped[str | None] = mapped_column(String(200))
    deleted_at: Mapped[int | None] = mapped_column(Integer)
    conditions: Mapped[dict] = mapped_column(JSON, nullable=False)
    target_group_id: Mapped[str | None] = mapped_column(String(36), ForeignKey('ops_groups.id', ondelete='RESTRICT'))
    auto_writeback: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text('false'))
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SelectionSchedule(Base):
    __tablename__ = 'ops_selection_schedules'
    __table_args__ = (
        UniqueConstraint('strategy_id', name='uq_ops_schedule_strategy'),
        CheckConstraint("kind IN ('daily', 'hourly')", name='ck_ops_schedule_kind'),
        Index('ix_ops_schedule_due', 'enabled', 'next_run_at'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    strategy_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_strategies.id', ondelete='RESTRICT'), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    local_time: Mapped[str | None] = mapped_column(String(5))
    interval_hours: Mapped[int | None] = mapped_column(Integer)
    next_run_at: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SelectionScheduleRun(Base):
    __tablename__ = 'ops_selection_schedule_runs'
    __table_args__ = (
        UniqueConstraint('schedule_id', 'scheduled_for', name='uq_ops_schedule_occurrence'),
        UniqueConstraint('submission_key', name='uq_ops_schedule_submission'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    schedule_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_selection_schedules.id', ondelete='RESTRICT'), nullable=False, index=True)
    scheduled_for: Mapped[int] = mapped_column(Integer, nullable=False)
    submission_key: Mapped[str] = mapped_column(String(36), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    operations_run_id: Mapped[str | None] = mapped_column(String(36), ForeignKey('ops_selection_runs.id', ondelete='RESTRICT'))
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SelectionRun(Base):
    __tablename__ = "ops_selection_runs"
    __table_args__ = (
        UniqueConstraint("submission_key", name="uq_selection_submission"),
        partial_index('ix_ops_selection_poll', 'created_at', 'id', where="state IN ('queued','running')"),
        partial_index('ix_ops_selection_writeback_poll', 'writeback_state',
                      where="state IN ('succeeded','partial') AND writeback_state IN ('pending','running')"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    submission_key: Mapped[str] = mapped_column(String(36), nullable=False)
    strategy_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("ops_strategies.id", ondelete="RESTRICT"))
    strategy_version: Mapped[int | None] = mapped_column(Integer)
    conditions: Mapped[dict] = mapped_column(JSON, nullable=False)
    # Historical runs retain the group identity after that group is removed.
    target_group_id: Mapped[str | None] = mapped_column(String(36))
    writeback_state: Mapped[str] = mapped_column(String(24), nullable=False, default='disabled', server_default='disabled')
    writeback_written: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default='0')
    writeback_dup: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default='0')
    writeback_skipped_terminal: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default='0')
    writeback_failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default='0')
    writeback_at: Mapped[int | None] = mapped_column(Integer)
    writeback_error: Mapped[str | None] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SelectionBasicRequest(Base):
    __tablename__ = 'ops_selection_basic_requests'
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    request_key: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    run_id: Mapped[str | None] = mapped_column(String(36), ForeignKey('ops_selection_runs.id', ondelete='RESTRICT'))
    platform_shop_id: Mapped[str | None] = mapped_column(String(160))
    state: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SelectionBasicItem(Base):
    __tablename__ = 'ops_selection_basic_items'
    __table_args__ = (
        UniqueConstraint('request_id', 'product_id', name='uq_ops_basic_request_product'),
        Index('uq_ops_basic_active_product', 'product_id', unique=True,
              sqlite_where=text("state = 'pending'"), postgresql_where=text("state = 'pending'")),
        Index('ix_ops_basic_product_cache', 'product_id', 'state', 'updated_at'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_selection_basic_requests.id', ondelete='RESTRICT'), nullable=False, index=True)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False)
    category_id: Mapped[str | None] = mapped_column(String(160))
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    data: Mapped[dict | None] = mapped_column(JSON)
    error_code: Mapped[str | None] = mapped_column(String(64))
    source_shop_id: Mapped[str | None] = mapped_column(String(160))
    from_cache: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SelectionDispatch(Base):
    __tablename__ = "ops_selection_dispatches"
    __table_args__ = (
        UniqueConstraint("center_task_id", name="uq_selection_center_task"),
        Index("uq_ops_selection_active_platform_shop", "platform_shop_id", unique=True,
              sqlite_where=text("state IN ('creating','pending','running')"),
              postgresql_where=text("state IN ('creating','pending','running')")),
        partial_index('ix_ops_dispatch_shop_latest', 'platform_shop_id', text('updated_at DESC'), text('id DESC'),
                      where='center_task_id IS NOT NULL'),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("ops_selection_runs.id", ondelete="RESTRICT"), index=True)
    basic_request_id: Mapped[str | None] = mapped_column(String(36), ForeignKey('ops_selection_basic_requests.id', ondelete='RESTRICT'), index=True)
    center_task_id: Mapped[str | None] = mapped_column(String(36))
    execution_owner: Mapped[str] = mapped_column(String(12), nullable=False, default='legacy', server_default='legacy')
    device_id: Mapped[str] = mapped_column(String(36), nullable=False)
    local_shop_id: Mapped[str] = mapped_column(String(160), nullable=False)
    platform_shop_id: Mapped[str] = mapped_column(String(160), nullable=False)
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    request: Mapped[dict] = mapped_column(JSON, nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    result: Mapped[dict | None] = mapped_column(JSON)
    payload_sha256: Mapped[str | None] = mapped_column(String(64))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SelectionItem(Base):
    __tablename__ = "ops_selection_items"
    __table_args__ = (UniqueConstraint("run_id", "product_id", name="uq_selection_run_product"),
                      Index('ix_ops_selection_items_product_created', 'product_id', 'created_at'),
                      Index('ix_ops_selection_run_rank_product', 'run_id', 'rank', 'product_id'))
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(36), ForeignKey("ops_selection_runs.id", ondelete="RESTRICT"), nullable=False, index=True)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False)
    rank: Mapped[int | None] = mapped_column(Integer)
    rank_dispatch_id: Mapped[str | None] = mapped_column(String(36))
    rank_data: Mapped[dict] = mapped_column(JSON, nullable=False)
    category_path: Mapped[list[str] | None] = mapped_column(JSON)
    basic_data: Mapped[dict | None] = mapped_column(JSON)
    basic_state: Mapped[str] = mapped_column(String(24), nullable=False)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)


class CandidateTerminal(Base):
    __tablename__ = 'ops_candidate_terminals'
    platform: Mapped[str] = mapped_column(String(24), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SelectionWriteback(Base):
    __tablename__ = 'ops_selection_writebacks'
    __table_args__ = (CheckConstraint("outcome IN ('written','dup','skipped_terminal','failed')", name='ck_ops_writeback_outcome'),)
    run_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_selection_runs.id', ondelete='CASCADE'), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False)
    candidate_id: Mapped[str | None] = mapped_column(String(36))
    error_code: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class CollectionSubmission(Base):
    __tablename__ = 'ops_collection_submissions'
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    candidate_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_candidates.id', ondelete='RESTRICT'),
                                               nullable=False, unique=True)
    collector_task_id: Mapped[str | None] = mapped_column(String(32), unique=True)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    item_status: Mapped[str | None] = mapped_column(String(32))
    product_library_id: Mapped[str | None] = mapped_column(String(160))
    error_code: Mapped[str | None] = mapped_column(String(64))
    relay_mode: Mapped[str] = mapped_column(String(12), nullable=False, default='legacy', server_default='legacy')
    requested_browser_id: Mapped[str | None] = mapped_column(String(32))
    requested_group_id: Mapped[str | None] = mapped_column(String(36))
    browser_id: Mapped[str | None] = mapped_column(String(32))
    browser_name: Mapped[str | None] = mapped_column(String(120))
    message: Mapped[str | None] = mapped_column(String(300))
    relay_updated_at: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class CollectionWorker(Base):
    __tablename__ = 'ops_collection_workers'
    browser_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    token_id: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    instance_id: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(String(200), nullable=False, default='')
    group_id: Mapped[str | None] = mapped_column(String(36), ForeignKey('ops_groups.id', ondelete='SET NULL'))
    last_seen: Mapped[int] = mapped_column(Integer, nullable=False)
    extension_status: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class NativeCollectionJob(Base):
    __tablename__ = 'ops_native_collection_jobs'
    __table_args__ = (
        partial_index('ix_ops_native_poll', 'state', 'created_at', 'id',
                      where="state IN ('queued','running','processing_images')"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    candidate_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_candidates.id', ondelete='RESTRICT'),
                                               nullable=False, unique=True)
    task_id: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    item_status: Mapped[str | None] = mapped_column(String(32))
    requested_browser_id: Mapped[str | None] = mapped_column(String(32))
    requested_group_id: Mapped[str | None] = mapped_column(String(36))
    browser_id: Mapped[str | None] = mapped_column(String(32))
    browser_name: Mapped[str | None] = mapped_column(String(80))
    message: Mapped[str | None] = mapped_column(String(300))
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class CapturedProduct(Base):
    __tablename__ = 'ops_captured_products'
    candidate_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_candidates.id', ondelete='CASCADE'), primary_key=True)
    submission_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_native_collection_jobs.id', ondelete='CASCADE'),
                                               nullable=False, unique=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    payload_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    # The original collector receipt keeps its digest when the local SKU list is edited.
    original_payload_sha256: Mapped[str | None] = mapped_column(String(64))
    captured_at: Mapped[int] = mapped_column(Integer, nullable=False)


class CaptureImageLink(Base):
    __tablename__ = 'ops_capture_image_links'
    source_url: Mapped[str] = mapped_column(Text, primary_key=True)
    cdn_url: Mapped[str] = mapped_column(Text, nullable=False)
    verified_at: Mapped[int] = mapped_column(Integer, nullable=False)


class CaptureCorrection(Base):
    """A durable audit of the empty fields, without storing another copy of the product."""
    __tablename__ = 'ops_capture_corrections'
    candidate_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    request_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(32), nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    captured_at: Mapped[int] = mapped_column(Integer, nullable=False)
    recorded_at: Mapped[int] = mapped_column(Integer, nullable=False)
    previous_fields: Mapped[dict] = mapped_column(JSON, nullable=False)
    before_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    after_sha256: Mapped[str] = mapped_column(String(64), nullable=False)


class NativeCollectionReceipt(Base):
    __tablename__ = 'ops_native_collection_receipts'
    task_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    candidate_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_candidates.id', ondelete='CASCADE'), nullable=False)
    job_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_native_collection_jobs.id', ondelete='CASCADE'), nullable=False)
    browser_id: Mapped[str] = mapped_column(String(32), nullable=False)
    item_status: Mapped[str] = mapped_column(String(32), nullable=False)
    payload_sha256: Mapped[str | None] = mapped_column(String(64))
    received_at: Mapped[int] = mapped_column(Integer, nullable=False)


class NativeAttributeBackfill(Base):
    __tablename__ = 'ops_native_attribute_backfills'
    __table_args__ = (Index('ix_ops_native_attribute_backfills_queue', 'state', 'created_at'),)

    candidate_id: Mapped[str] = mapped_column(
        String(36), ForeignKey('ops_captured_products.candidate_id', ondelete='CASCADE'), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    requested_browser_id: Mapped[str | None] = mapped_column(String(32))
    browser_id: Mapped[str | None] = mapped_column(String(32))
    claimed_group_id: Mapped[str | None] = mapped_column(String(36))
    error_code: Mapped[str | None] = mapped_column(String(64))
    attributes: Mapped[list[dict] | None] = mapped_column(JSON(none_as_null=True))
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class NativeCaptureImages(Base):
    __tablename__ = 'ops_native_capture_images'
    __table_args__ = (Index('ix_ops_native_capture_images_ready', 'available_at', 'lease_until'),)
    task_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(36), ForeignKey('ops_native_collection_jobs.id', ondelete='CASCADE'),
                                        nullable=False, unique=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    resolved: Mapped[dict] = mapped_column(JSON, nullable=False)
    available_at: Mapped[int] = mapped_column(Integer, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    lease_id: Mapped[str | None] = mapped_column(String(32))
    lease_until: Mapped[int] = mapped_column(Integer, nullable=False)
