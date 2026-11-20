"""Persist operations runs and their task-bound Worker deliveries."""
from alembic import op
import sqlalchemy as sa

revision = '0002_selection_execution'
down_revision = '0001_initial'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('ops_selection_runs',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('submission_key', sa.String(36), nullable=False),
        sa.Column('strategy_id', sa.String(36), sa.ForeignKey('ops_strategies.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('strategy_version', sa.Integer(), nullable=False),
        sa.Column('conditions', sa.JSON(), nullable=False),
        sa.Column('state', sa.String(24), nullable=False),
        sa.Column('error_code', sa.String(64)),
        sa.Column('created_at', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.Integer(), nullable=False),
        sa.UniqueConstraint('submission_key', name='uq_selection_submission'))
    op.create_index('ix_ops_selection_runs_created_at', 'ops_selection_runs', ['created_at'])
    op.create_table('ops_selection_dispatches',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('run_id', sa.String(36), sa.ForeignKey('ops_selection_runs.id', ondelete='RESTRICT')),
        sa.Column('center_task_id', sa.String(36)),
        sa.Column('device_id', sa.String(36), nullable=False),
        sa.Column('local_shop_id', sa.String(160), nullable=False),
        sa.Column('platform_shop_id', sa.String(160), nullable=False),
        sa.Column('operation', sa.String(16), nullable=False),
        sa.Column('request', sa.JSON(), nullable=False),
        sa.Column('state', sa.String(24), nullable=False),
        sa.Column('result', sa.JSON()),
        sa.Column('payload_sha256', sa.String(64)),
        sa.Column('error_code', sa.String(64)),
        sa.Column('error_message', sa.String(500)),
        sa.Column('created_at', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.Integer(), nullable=False),
        sa.UniqueConstraint('center_task_id', name='uq_selection_center_task'))
    op.create_index('ix_ops_selection_dispatches_run_id', 'ops_selection_dispatches', ['run_id'])
    active = sa.text("state IN ('creating','pending','running')")
    op.create_index('uq_ops_selection_active_device', 'ops_selection_dispatches', ['device_id'],
                    unique=True, sqlite_where=active, postgresql_where=active)
    op.create_index('uq_ops_selection_active_platform_shop', 'ops_selection_dispatches', ['platform_shop_id'],
                    unique=True, sqlite_where=active, postgresql_where=active)
    op.create_table('ops_selection_items',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('run_id', sa.String(36), sa.ForeignKey('ops_selection_runs.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('product_id', sa.String(32), nullable=False),
        sa.Column('rank', sa.Integer()),
        sa.Column('rank_data', sa.JSON(), nullable=False),
        sa.Column('category_path', sa.JSON()),
        sa.Column('basic_data', sa.JSON()),
        sa.Column('basic_state', sa.String(24), nullable=False),
        sa.Column('created_at', sa.Integer(), nullable=False),
        sa.UniqueConstraint('run_id', 'product_id', name='uq_selection_run_product'))
    op.create_index('ix_ops_selection_items_run_id', 'ops_selection_items', ['run_id'])


def downgrade():
    raise NotImplementedError('Removing operations data requires an explicit migration')
