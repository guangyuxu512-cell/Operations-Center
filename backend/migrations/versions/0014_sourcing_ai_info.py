"""Extend existing supplier links and SKU matches with optional AI metadata."""
from alembic import op
import sqlalchemy as sa

revision = '0014_sourcing_ai_info'
down_revision = '0013_sourcing_presence'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('ops_source_offers', sa.Column('ai_info', sa.JSON(), nullable=True))
    op.add_column('ops_source_matches', sa.Column('ai_info', sa.JSON(), nullable=True))
    op.add_column('ops_source_matches', sa.Column('merchant_code', sa.String(200), nullable=True))
    op.create_index('ix_ops_source_matches_merchant_code', 'ops_source_matches', ['merchant_code'])


def downgrade():
    conn = op.get_bind()
    for table in ('ops_source_offers', 'ops_source_matches'):
        if conn.scalar(sa.text(f'SELECT count(*) FROM {table} WHERE ai_info IS NOT NULL')):
            raise RuntimeError('AI 货源和 SKU 匹配记录不为空，不能直接删除')
    if conn.scalar(sa.text('SELECT count(*) FROM ops_source_matches WHERE merchant_code IS NOT NULL')):
        raise RuntimeError('SKU 编码记录不为空，不能直接删除')
    op.drop_index('ix_ops_source_matches_merchant_code', table_name='ops_source_matches')
    op.drop_column('ops_source_matches', 'merchant_code')
    op.drop_column('ops_source_matches', 'ai_info')
    op.drop_column('ops_source_offers', 'ai_info')
