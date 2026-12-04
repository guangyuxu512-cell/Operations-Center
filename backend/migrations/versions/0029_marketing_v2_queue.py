"""Keep v2 gift tasks invisible to older queue readers."""
from alembic import op
import sqlalchemy as sa

revision = '0029_marketing_v2_queue'
down_revision = '0028_marketing_runs'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('ops_rpa_tasks') as batch:
        batch.drop_constraint('ck_ops_rpa_state', type_='check')
        batch.create_check_constraint('ck_ops_rpa_state', "state IN ('pending', 'pending_v2', 'running', 'done')")


def downgrade():
    connection = op.get_bind()
    if connection.scalar(sa.text("SELECT 1 FROM ops_rpa_tasks WHERE state = 'pending_v2' "
                                 "OR (kind = 'marketing' AND (state = 'running' "
                                 "OR (state = 'done' AND payload_sha256 IS NULL))) LIMIT 1")):
        raise RuntimeError('queued v2, running marketing or unconfirmed receipts must be preserved')
    with op.batch_alter_table('ops_rpa_tasks') as batch:
        batch.drop_constraint('ck_ops_rpa_state', type_='check')
        batch.create_check_constraint('ck_ops_rpa_state', "state IN ('pending', 'running', 'done')")
