"""Versioned per-shop pricing. No changes to existing goods or receipts."""
from alembic import op
import sqlalchemy as sa

revision = '0056_shop_pricing'
down_revision = '0055_inspection_progress'
branch_labels = depends_on = None


def upgrade():
    op.add_column('ops_sourcing_transfers', sa.Column('cost_snapshot', sa.JSON(), nullable=True))
    op.create_table('ops_shop_pricing',
        sa.Column('platform_shop_id', sa.String(32), primary_key=True),
        sa.Column('version', sa.Integer(), primary_key=True),
        sa.Column('shop_name', sa.String(200), nullable=False),
        sa.Column('terms', sa.JSON(), nullable=True),
        sa.Column('updated_at', sa.Integer(), nullable=False),
        sa.Column('updated_by', sa.String(64), nullable=False))


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT 1 FROM ops_shop_pricing LIMIT 1')):
        raise RuntimeError('请保留已有店铺配置及修改历史，应用回滚无需降库')
    if op.get_bind().scalar(sa.text('SELECT 1 FROM ops_sourcing_transfers WHERE cost_snapshot IS NOT NULL LIMIT 1')):
        raise RuntimeError('请保留转入成本记录')
    op.drop_column('ops_sourcing_transfers', 'cost_snapshot')
    op.drop_table('ops_shop_pricing')
