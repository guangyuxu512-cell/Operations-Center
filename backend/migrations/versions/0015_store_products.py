"""Keep merchant product snapshots and user-defined groups in Operations."""
from alembic import op
import sqlalchemy as sa

revision = '0015_store_products'
down_revision = '0014_sourcing_ai_info'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('ops_store_product_groups',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('name', sa.String(100), nullable=False),
        sa.Column('name_key', sa.String(200), nullable=False, unique=True),
        sa.Column('created_at', sa.Integer(), nullable=False))
    op.create_table('ops_store_products',
        sa.Column('platform_shop_id', sa.String(160), primary_key=True),
        sa.Column('product_id', sa.String(32), primary_key=True),
        sa.Column('state', sa.String(16), primary_key=True),
        sa.Column('name', sa.String(256), nullable=False),
        sa.Column('image_url', sa.String(900)), sa.Column('product_url', sa.String(900)),
        sa.Column('visible', sa.Boolean(), nullable=False), sa.Column('fetched_at', sa.Integer(), nullable=False))
    op.create_index('ix_ops_store_products_filter', 'ops_store_products',
                    ['platform_shop_id', 'visible', 'state'])
    op.create_table('ops_store_product_assignments',
        sa.Column('platform_shop_id', sa.String(160), primary_key=True),
        sa.Column('product_id', sa.String(32), primary_key=True),
        sa.Column('group_id', sa.String(36), sa.ForeignKey('ops_store_product_groups.id', ondelete='RESTRICT'), nullable=False))
    op.create_index('ix_ops_store_product_assignments_group_id', 'ops_store_product_assignments', ['group_id'])
    op.create_table('ops_store_product_syncs',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('request_key', sa.String(36), nullable=False, unique=True),
        sa.Column('device_id', sa.String(36), nullable=False),
        sa.Column('local_shop_id', sa.String(160), nullable=False),
        sa.Column('platform_shop_id', sa.String(160), nullable=False),
        sa.Column('state', sa.String(16), nullable=False), sa.Column('expected_total', sa.Integer()), sa.Column('error_code', sa.String(64)),
        sa.Column('created_at', sa.Integer(), nullable=False), sa.Column('updated_at', sa.Integer(), nullable=False))
    op.create_index('uq_ops_store_sync_active', 'ops_store_product_syncs', ['platform_shop_id'], unique=True,
        sqlite_where=sa.text("state IN ('queued', 'running')"), postgresql_where=sa.text("state IN ('queued', 'running')"))
    op.create_table('ops_store_product_dispatches',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('sync_id', sa.String(36), sa.ForeignKey('ops_store_product_syncs.id', ondelete='CASCADE'), nullable=False),
        sa.Column('product_state', sa.String(16), nullable=False), sa.Column('page', sa.Integer(), nullable=False),
        sa.Column('attempt', sa.Integer(), nullable=False), sa.Column('center_task_id', sa.String(36), unique=True),
        sa.Column('state', sa.String(16), nullable=False), sa.Column('payload_sha256', sa.String(64)),
        sa.Column('error_code', sa.String(64)), sa.Column('created_at', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.Integer(), nullable=False),
        sa.UniqueConstraint('sync_id', 'product_state', 'page', 'attempt', name='uq_ops_store_sync_page_attempt'))
    op.create_index('ix_ops_store_product_dispatches_sync_id', 'ops_store_product_dispatches', ['sync_id'])
    op.create_table('ops_store_product_observations',
        sa.Column('sync_id', sa.String(36), sa.ForeignKey('ops_store_product_syncs.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('state', sa.String(16), primary_key=True), sa.Column('product_id', sa.String(32), primary_key=True),
        sa.Column('name', sa.String(256), nullable=False), sa.Column('image_url', sa.String(900)),
        sa.Column('product_url', sa.String(900)))


def downgrade():
    conn = op.get_bind()
    for table in ('ops_store_product_groups', 'ops_store_products', 'ops_store_product_syncs'):
        if conn.scalar(sa.text(f'SELECT count(*) FROM {table}')):
            raise RuntimeError('店铺商品或分组数据不为空，不能直接删除')
    op.drop_table('ops_store_product_observations')
    op.drop_index('ix_ops_store_product_dispatches_sync_id', table_name='ops_store_product_dispatches')
    op.drop_table('ops_store_product_dispatches')
    op.drop_index('uq_ops_store_sync_active', table_name='ops_store_product_syncs')
    op.drop_table('ops_store_product_syncs')
    op.drop_index('ix_ops_store_product_assignments_group_id', table_name='ops_store_product_assignments')
    op.drop_table('ops_store_product_assignments')
    op.drop_index('ix_ops_store_products_filter', table_name='ops_store_products')
    op.drop_table('ops_store_products')
    op.drop_table('ops_store_product_groups')
