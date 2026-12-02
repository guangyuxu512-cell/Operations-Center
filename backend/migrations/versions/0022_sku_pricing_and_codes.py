"""Persist new short merchant codes and independent SKU pricing plans."""
from alembic import op
import sqlalchemy as sa

revision = '0022_sku_pricing_and_codes'
down_revision = '0021_sourcing_job_sku_image'
branch_labels = None
depends_on = None


def upgrade():
    op.create_index('ix_ops_sourcing_transfers_product_id', 'ops_sourcing_transfers', ['product_id'],
                    sqlite_where=sa.text('product_id IS NOT NULL'),
                    postgresql_where=sa.text('product_id IS NOT NULL'))
    op.create_table('ops_sku_code_sequence',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('last_value', sa.BigInteger(), nullable=False))
    op.bulk_insert(sa.table('ops_sku_code_sequence', sa.column('id', sa.Integer()),
                            sa.column('last_value', sa.BigInteger())), [{'id': 1, 'last_value': 0}])
    op.create_table('ops_sku_code_assignments',
        sa.Column('platform', sa.String(24), primary_key=True),
        sa.Column('product_id', sa.String(32), primary_key=True),
        sa.Column('sku_id', sa.String(200), primary_key=True),
        sa.Column('merchant_code', sa.String(200), nullable=False),
        sa.Column('created_at', sa.Integer(), nullable=False),
        sa.UniqueConstraint('merchant_code', name='uq_ops_assigned_merchant_code'))
    op.create_table('ops_sku_pricing_plans',
        sa.Column('candidate_id', sa.String(36), sa.ForeignKey('ops_candidates.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('sku_id', sa.String(200), primary_key=True),
        sa.Column('capture_sha256', sa.String(64), nullable=False),
        sa.Column('merchant_code', sa.String(200), nullable=False),
        sa.Column('normal_price', sa.Numeric(12, 2), nullable=False),
        sa.Column('discount_zhe', sa.Numeric(4, 2), nullable=False),
        sa.Column('listing_price', sa.Numeric(12, 2), nullable=False),
        sa.Column('stages', sa.JSON(), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.Integer(), nullable=False),
        sa.CheckConstraint('normal_price > 0 AND listing_price > 0', name='ck_sku_plan_prices'),
        sa.CheckConstraint('discount_zhe > 0 AND discount_zhe <= 10', name='ck_sku_plan_discount'))


def downgrade():
    bind = op.get_bind()
    if (bind.scalar(sa.text('SELECT COUNT(*) FROM ops_sku_code_assignments')) or
            bind.scalar(sa.text('SELECT COUNT(*) FROM ops_sku_pricing_plans'))):
        raise RuntimeError('SKU codes and pricing plans must be preserved')
    op.drop_table('ops_sku_pricing_plans')
    op.drop_table('ops_sku_code_assignments')
    op.drop_table('ops_sku_code_sequence')
    op.drop_index('ix_ops_sourcing_transfers_product_id', table_name='ops_sourcing_transfers')
