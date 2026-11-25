"""Keep supplier links and SKU matches separately from product data."""
from alembic import op
import sqlalchemy as sa

revision = '0009_sourcing_matches'
down_revision = '0008_candidate_selection_context'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('ops_source_offers',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('candidate_id', sa.String(36), sa.ForeignKey('ops_candidates.id', ondelete='CASCADE'), nullable=False),
        sa.Column('platform', sa.String(16), nullable=False),
        sa.Column('url', sa.String(2048), nullable=False),
        sa.Column('url_hash', sa.String(64), nullable=False),
        sa.Column('title', sa.String(200), nullable=False),
        sa.Column('created_at', sa.Integer(), nullable=False), sa.Column('updated_at', sa.Integer(), nullable=False),
        sa.UniqueConstraint('id', 'candidate_id', name='uq_source_offer_candidate'),
        sa.UniqueConstraint('candidate_id', 'url_hash', name='uq_source_candidate_url'),
        sa.CheckConstraint("platform IN ('pinduoduo','1688','other')", name='ck_source_platform'))
    op.create_index('ix_ops_source_offers_candidate_id', 'ops_source_offers', ['candidate_id'])
    op.create_table('ops_source_matches',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('offer_id', sa.String(36), nullable=False), sa.Column('candidate_id', sa.String(36), nullable=False),
        sa.Column('library_product_id', sa.String(160), nullable=False), sa.Column('sku_id', sa.String(200), nullable=False),
        sa.Column('sku_name', sa.String(500), nullable=False), sa.Column('source_spec', sa.String(300), nullable=False),
        sa.Column('unit_price', sa.Numeric(12, 2)), sa.Column('quantity', sa.Integer(), nullable=False),
        sa.Column('shipping', sa.Numeric(12, 2)), sa.Column('price_recorded_at', sa.Integer()),
        sa.Column('selected', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.Integer(), nullable=False), sa.Column('updated_at', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(['offer_id', 'candidate_id'], ['ops_source_offers.id', 'ops_source_offers.candidate_id'], ondelete='CASCADE'),
        sa.UniqueConstraint('offer_id', 'library_product_id', 'sku_id', 'source_spec', name='uq_source_match_spec'),
        sa.CheckConstraint('quantity >= 1 AND quantity <= 100000', name='ck_source_match_quantity'),
        sa.CheckConstraint('unit_price IS NULL OR unit_price >= 0', name='ck_source_match_price'),
        sa.CheckConstraint('shipping IS NULL OR shipping >= 0', name='ck_source_match_shipping'))
    op.create_index('ix_ops_source_matches_offer_id', 'ops_source_matches', ['offer_id'])
    op.create_index('ix_ops_source_matches_candidate_id', 'ops_source_matches', ['candidate_id'])
    op.create_index('uq_source_selected_sku', 'ops_source_matches', ['candidate_id', 'library_product_id', 'sku_id'],
                    unique=True, sqlite_where=sa.text('selected = 1'), postgresql_where=sa.text('selected IS TRUE'))


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT count(*) FROM ops_source_offers')):
        raise RuntimeError('Supplier links and matches must be preserved')
    op.drop_index('uq_source_selected_sku', table_name='ops_source_matches')
    op.drop_table('ops_source_matches')
    op.drop_table('ops_source_offers')
