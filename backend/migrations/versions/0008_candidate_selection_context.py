"""Keep the actual selection criteria with a candidate."""
from alembic import op
import sqlalchemy as sa

revision = '0008_candidate_selection_context'
down_revision = '0007_selection_multishop'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('ops_candidates', sa.Column('selection_context', sa.JSON(none_as_null=True), nullable=True))


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT count(*) FROM ops_candidates WHERE selection_context IS NOT NULL')):
        raise RuntimeError('Candidate selection context must be preserved')
    op.drop_column('ops_candidates', 'selection_context')
