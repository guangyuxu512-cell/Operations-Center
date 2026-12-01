"""Keep the original SKU identity with each optional SKU image search."""
from alembic import op
import sqlalchemy as sa

revision = '0021_sourcing_job_sku_image'
down_revision = '0020_rpa_retry_receipts'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('ops_sourcing_jobs', sa.Column('source_sku_id', sa.String(200), nullable=True))
    op.add_column('ops_sourcing_jobs', sa.Column('source_image_url', sa.String(4096), nullable=True))


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT COUNT(*) FROM ops_sourcing_jobs WHERE source_sku_id IS NOT NULL OR source_image_url IS NOT NULL')):
        raise RuntimeError('cannot remove SKU image search task identities')
    op.drop_column('ops_sourcing_jobs', 'source_image_url')
    op.drop_column('ops_sourcing_jobs', 'source_sku_id')
