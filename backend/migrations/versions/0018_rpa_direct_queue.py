"""Add the Operations-owned execution queue without touching existing data."""
from alembic import op
import sqlalchemy as sa

revision = '0018_rpa_direct_queue'
down_revision = '0017_query_indexes'
branch_labels = None
depends_on = None


def upgrade():
    # Existing/uncertain submissions stay on their original route after the
    # cutover; only work created by the new mode uses the direct queue.
    op.add_column('ops_selection_dispatches', sa.Column('execution_owner', sa.String(12),
                  nullable=False, server_default='legacy'))
    op.add_column('ops_store_product_syncs', sa.Column('execution_owner', sa.String(12),
                  nullable=False, server_default='legacy'))
    op.create_table(
        'ops_rpa_tasks',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('dispatch_id', sa.String(36), nullable=False),
        sa.Column('device_id', sa.String(36), nullable=False),
        sa.Column('local_shop_id', sa.String(160), nullable=False),
        sa.Column('platform_shop_id', sa.String(160), nullable=False),
        sa.Column('skill_id', sa.String(200), nullable=False),
        sa.Column('request', sa.JSON(), nullable=False),
        sa.Column('pace_scope', sa.String(80)),
        sa.Column('page_key', sa.Integer()),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('attempt', sa.Integer(), nullable=False),
        sa.Column('credential_hash', sa.String(64)),
        sa.Column('lease_until', sa.Integer()),
        sa.Column('payload_sha256', sa.String(64)),
        sa.Column('created_at', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.Integer(), nullable=False),
        sa.Column('finished_at', sa.Integer()),
        sa.UniqueConstraint('kind', 'dispatch_id', name='uq_ops_rpa_dispatch'),
        sa.CheckConstraint("kind IN ('selection', 'store')", name='ck_ops_rpa_kind'),
        sa.CheckConstraint("state IN ('pending', 'running', 'done')", name='ck_ops_rpa_state'),
    )
    op.create_index('ix_ops_rpa_device_queue', 'ops_rpa_tasks', ['device_id', 'state', 'created_at', 'id'])
    op.create_index('ix_ops_rpa_device_shop_queue', 'ops_rpa_tasks',
                    ['device_id', 'state', 'platform_shop_id', 'created_at', 'id'])
    op.create_index('ix_ops_rpa_state_lease', 'ops_rpa_tasks', ['state', 'lease_until'])
    op.create_index('ix_ops_rpa_shop_recent', 'ops_rpa_tasks', ['platform_shop_id', 'finished_at'])
    op.create_index('uq_ops_rpa_running_shop', 'ops_rpa_tasks', ['platform_shop_id'], unique=True,
                    postgresql_where=sa.text("state = 'running'"), sqlite_where=sa.text("state = 'running'"))


def downgrade():
    # Retain queued tasks and receipts if any work has ever used this schema.
    if op.get_bind().scalar(sa.text('SELECT COUNT(*) FROM ops_rpa_tasks')):
        raise RuntimeError('cannot remove a queue containing task evidence')
    op.drop_index('uq_ops_rpa_running_shop', table_name='ops_rpa_tasks')
    op.drop_index('ix_ops_rpa_shop_recent', table_name='ops_rpa_tasks')
    op.drop_index('ix_ops_rpa_state_lease', table_name='ops_rpa_tasks')
    op.drop_index('ix_ops_rpa_device_shop_queue', table_name='ops_rpa_tasks')
    op.drop_index('ix_ops_rpa_device_queue', table_name='ops_rpa_tasks')
    op.drop_table('ops_rpa_tasks')
    op.drop_column('ops_store_product_syncs', 'execution_owner')
    op.drop_column('ops_selection_dispatches', 'execution_owner')
