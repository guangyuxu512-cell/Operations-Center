"""Allow independent basic requests on one device while preserving shop exclusion."""
from alembic import op
import sqlalchemy as sa


revision = '0004_selection_basic_parallel'
down_revision = '0003_collection_submission'
branch_labels = None
depends_on = None


def upgrade():
    op.drop_index('uq_ops_selection_active_device', table_name='ops_selection_dispatches')
    predicate = sa.text("state IN ('creating','pending','running') AND operation <> 'basic'")
    op.create_index('uq_ops_selection_active_device', 'ops_selection_dispatches', ['device_id'],
                    unique=True, postgresql_where=predicate, sqlite_where=predicate)


def downgrade():
    # Multiple active basics must drain before restoring the old constraint.
    op.drop_index('uq_ops_selection_active_device', table_name='ops_selection_dispatches')
    predicate = sa.text("state IN ('creating','pending','running')")
    op.create_index('uq_ops_selection_active_device', 'ops_selection_dispatches', ['device_id'],
                    unique=True, postgresql_where=predicate, sqlite_where=predicate)
