"""Initial operations data."""
import time

from alembic import op
import sqlalchemy as sa

from app.selection.models import READY_GROUP_ID, SOURCE_GROUP_ID

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    groups = op.create_table(
        "ops_groups",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("name_key", sa.String(200), nullable=False),
        sa.Column("purpose", sa.String(16), nullable=False),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.CheckConstraint("purpose IN ('sourcing', 'ready', 'custom')", name="ck_group_purpose"),
        sa.UniqueConstraint("name_key", name="uq_group_name"),
    )
    op.create_table(
        "ops_candidates",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("platform", sa.String(24), nullable=False),
        sa.Column("product_id", sa.String(32), nullable=False),
        sa.Column("category_path", sa.JSON(), nullable=False),
        sa.Column("group_id", sa.String(36), sa.ForeignKey("ops_groups.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("source_status", sa.String(16), nullable=False),
        sa.Column("source_reference", sa.String(500)),
        sa.Column("source_note", sa.String(1000)),
        sa.Column("selected_at", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.Integer(), nullable=False),
        sa.CheckConstraint("source_status IN ('pending', 'approved', 'rejected')", name="ck_source_status"),
        sa.UniqueConstraint("platform", "product_id", name="uq_candidate_source"),
    )
    op.create_index("ix_ops_candidates_group_id", "ops_candidates", ["group_id"])
    op.create_index("ix_ops_candidates_selected_at", "ops_candidates", ["selected_at"])
    op.create_table(
        "ops_strategies",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("name_key", sa.String(200), nullable=False),
        sa.Column("conditions", sa.JSON(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.Integer(), nullable=False),
        sa.UniqueConstraint("name_key", name="uq_strategy_name"),
    )
    now = int(time.time())
    op.bulk_insert(groups, [
        {"id": SOURCE_GROUP_ID, "name": "找货源", "name_key": "找货源", "purpose": "sourcing", "created_at": now},
        {"id": READY_GROUP_ID, "name": "待采集", "name_key": "待采集", "purpose": "ready", "created_at": now},
    ])


def downgrade():
    raise NotImplementedError("Removing operations data requires an explicit migration")
