from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Integer, JSON, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


SOURCE_GROUP_ID = str(uuid5(NAMESPACE_URL, "siyuai:operations:source-group:v1"))
READY_GROUP_ID = str(uuid5(NAMESPACE_URL, "siyuai:operations:ready-group:v1"))


class Base(DeclarativeBase):
    pass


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
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)


class Candidate(Base):
    __tablename__ = "ops_candidates"
    __table_args__ = (
        UniqueConstraint("platform", "product_id", name="uq_candidate_source"),
        CheckConstraint("source_status IN ('pending', 'approved', 'rejected')", name="ck_source_status"),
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
    selected_at: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class Strategy(Base):
    __tablename__ = "ops_strategies"
    __table_args__ = (UniqueConstraint("name_key", name="uq_strategy_name"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    name_key: Mapped[str] = mapped_column(String(200), nullable=False)
    conditions: Mapped[dict] = mapped_column(JSON, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)
