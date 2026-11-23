"""Allow different shops on one device to run selection in parallel."""
from alembic import op
import sqlalchemy as sa

revision = '0007_selection_multi_shop_parallel'
down_revision = '0006_selection_direct_runs'
branch_labels = None
depends_on = None


def upgrade():
    # The existing active-platform-shop unique index remains in place.
    op.drop_index('uq_ops_selection_active_device', table_name='ops_selection_dispatches')


def downgrade():
    # The old index can only be restored after parallel non-basic work drains.
    predicate = sa.text("state IN ('creating','pending','running') AND operation <> 'basic'")
    op.create_index('uq_ops_selection_active_device', 'ops_selection_dispatches', ['device_id'],
                    unique=True, postgresql_where=predicate, sqlite_where=predicate)
