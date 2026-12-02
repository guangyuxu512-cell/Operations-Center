"""Keep original collector receipt identity when locally deleting captured SKUs."""
from alembic import op
import sqlalchemy as sa

revision = '0023_capture_edit_receipt'
down_revision = '0022_sku_pricing_and_codes'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('ops_captured_products', sa.Column('original_payload_sha256', sa.String(64), nullable=True))
    op.create_table('ops_sku_deletion_receipts',
        sa.Column('candidate_id', sa.String(36), sa.ForeignKey('ops_candidates.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('request_id', sa.String(36), primary_key=True),
        sa.Column('request_sha256', sa.String(64), nullable=False),
        sa.Column('result', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.Integer(), nullable=False))


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT COUNT(*) FROM ops_sku_deletion_receipts')):
        raise RuntimeError('SKU deletion receipts must be preserved')
    if op.get_bind().scalar(sa.text('SELECT COUNT(*) FROM ops_captured_products WHERE original_payload_sha256 IS NOT NULL')):
        raise RuntimeError('original collection receipt identities must be preserved')
    op.drop_table('ops_sku_deletion_receipts')
    op.drop_column('ops_captured_products', 'original_payload_sha256')
