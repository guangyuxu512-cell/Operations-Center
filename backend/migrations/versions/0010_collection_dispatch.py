"""Preserve existing collection jobs while adding multi-window routing."""
from alembic import op
import sqlalchemy as sa

revision = '0010_collection_dispatch'
down_revision = '0009_sourcing_matches'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('ops_collection_submissions', sa.Column('relay_mode', sa.String(12), nullable=False, server_default='legacy'))
    op.add_column('ops_collection_submissions', sa.Column('requested_browser_id', sa.String(32)))
    op.add_column('ops_collection_submissions', sa.Column('requested_group_id', sa.String(36)))
    op.add_column('ops_collection_submissions', sa.Column('browser_id', sa.String(32)))
    op.add_column('ops_collection_submissions', sa.Column('browser_name', sa.String(120)))
    op.add_column('ops_collection_submissions', sa.Column('message', sa.String(300)))
    op.add_column('ops_collection_submissions', sa.Column('relay_updated_at', sa.Integer()))


def downgrade():
    connection = op.get_bind()
    protected = connection.execute(sa.text("""SELECT COUNT(*) FROM ops_collection_submissions
        WHERE relay_mode <> 'legacy' OR requested_browser_id IS NOT NULL OR requested_group_id IS NOT NULL
        OR browser_id IS NOT NULL OR browser_name IS NOT NULL OR message IS NOT NULL OR relay_updated_at IS NOT NULL""")).scalar_one()
    if protected:
        raise RuntimeError('collection routing records must be preserved')
    with op.batch_alter_table('ops_collection_submissions') as batch:
        for name in ('relay_updated_at', 'message', 'browser_name', 'browser_id',
                     'requested_group_id', 'requested_browser_id', 'relay_mode'):
            batch.drop_column(name)
