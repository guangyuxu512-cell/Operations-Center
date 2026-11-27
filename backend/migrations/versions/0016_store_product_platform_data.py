"""Preserve product business fields and the page contract selected per sync."""
from alembic import op
import sqlalchemy as sa

revision = '0016_store_product_data'
down_revision = '0015_store_products'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('ops_store_products', sa.Column('platform_data', sa.JSON(none_as_null=True), nullable=True))
    op.add_column('ops_store_products', sa.Column('platform_data_fetched_at', sa.Integer(), nullable=True))
    op.add_column('ops_store_product_observations', sa.Column('platform_data', sa.JSON(none_as_null=True), nullable=True))
    op.add_column('ops_store_product_syncs', sa.Column('page_size', sa.Integer(), nullable=False, server_default='20'))
    op.add_column('ops_store_product_syncs', sa.Column('include_platform_data', sa.Boolean(), nullable=False,
                                                       server_default=sa.false()))


def downgrade():
    connection = op.get_bind()
    if connection.scalar(sa.text('SELECT count(*) FROM ops_store_products WHERE platform_data IS NOT NULL')):
        raise RuntimeError('已有商品业务数据，不能直接删除')
    if connection.scalar(sa.text('SELECT count(*) FROM ops_store_product_observations WHERE platform_data IS NOT NULL')):
        raise RuntimeError('已有商品业务数据，不能直接删除')
    if connection.scalar(sa.text("SELECT count(*) FROM ops_store_product_syncs WHERE state IN ('queued', 'running')")):
        raise RuntimeError('店铺商品同步仍在进行，不能回退')
    op.drop_column('ops_store_product_syncs', 'include_platform_data')
    op.drop_column('ops_store_product_syncs', 'page_size')
    op.drop_column('ops_store_product_observations', 'platform_data')
    op.drop_column('ops_store_products', 'platform_data_fetched_at')
    op.drop_column('ops_store_products', 'platform_data')
