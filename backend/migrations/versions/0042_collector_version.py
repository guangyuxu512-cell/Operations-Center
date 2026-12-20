"""Keep the optional extension observation beside its window heartbeat."""
from alembic import op
import sqlalchemy as sa

revision = '0042_collector_version'
down_revision = '0041_task_cutover'
branch_labels = depends_on = None


def upgrade():
    op.add_column('ops_collection_workers', sa.Column('extension_status', sa.JSON(), nullable=True))


def downgrade():
    op.drop_column('ops_collection_workers', 'extension_status')
