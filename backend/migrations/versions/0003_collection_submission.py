"""Record explicit, idempotent submissions to the browser collector."""
from alembic import op
import sqlalchemy as sa

revision = '0003_collection_submission'
down_revision = '0002_selection_execution'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('ops_collection_submissions',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('candidate_id', sa.String(36), sa.ForeignKey('ops_candidates.id', ondelete='RESTRICT'),
                  nullable=False, unique=True),
        sa.Column('collector_task_id', sa.String(32), unique=True),
        sa.Column('state', sa.String(24), nullable=False),
        sa.Column('item_status', sa.String(32)),
        sa.Column('product_library_id', sa.String(160)),
        sa.Column('error_code', sa.String(64)),
        sa.Column('created_at', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.Integer(), nullable=False))


def downgrade():
    raise NotImplementedError('Removing collection records requires an explicit migration')
