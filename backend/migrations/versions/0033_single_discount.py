"""Allow single-discount create/remove marketing runs and v3 queue claims."""
from alembic import op
import sqlalchemy as sa

revision = '0033_single_discount'
down_revision = '0032_native_attribute_backfill'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('ops_marketing_runs') as batch:
        batch.drop_constraint('ck_ops_marketing_operation', type_='check')
        batch.create_check_constraint('ck_ops_marketing_operation',
                                      "operation IN ('list', 'add', 'create', 'remove')")
        batch.drop_constraint('ck_ops_marketing_activity', type_='check')
        batch.create_check_constraint('ck_ops_marketing_activity',
                                      "operation NOT IN ('add', 'remove') OR activity_id IS NOT NULL")
    op.drop_index('uq_ops_marketing_active_activity', table_name='ops_marketing_runs')
    active_write = sa.text("operation IN ('add', 'remove') AND state IN ('queued', 'running', 'unknown')")
    op.create_index('uq_ops_marketing_active_activity', 'ops_marketing_runs',
                    ['platform_shop_id', 'activity_id'], unique=True,
                    postgresql_where=active_write, sqlite_where=active_write)
    active_create = sa.text("operation = 'create' AND state IN ('queued', 'running', 'unknown')")
    op.create_index('uq_ops_marketing_active_create', 'ops_marketing_runs',
                    ['platform_shop_id'], unique=True,
                    postgresql_where=active_create, sqlite_where=active_create)
    with op.batch_alter_table('ops_rpa_tasks') as batch:
        batch.drop_constraint('ck_ops_rpa_state', type_='check')
        batch.create_check_constraint('ck_ops_rpa_state',
                                      "state IN ('pending', 'pending_v2', 'pending_v3', 'running', 'done')")


def downgrade():
    connection = op.get_bind()
    if connection.scalar(sa.text(
            "SELECT 1 FROM ops_marketing_runs WHERE operation IN ('create', 'remove') LIMIT 1")):
        raise RuntimeError('single-discount marketing history must be preserved')
    if connection.scalar(sa.text("SELECT 1 FROM ops_rpa_tasks WHERE state = 'pending_v3' LIMIT 1")):
        raise RuntimeError('pending single-discount tasks must be preserved')
    with op.batch_alter_table('ops_rpa_tasks') as batch:
        batch.drop_constraint('ck_ops_rpa_state', type_='check')
        batch.create_check_constraint('ck_ops_rpa_state',
                                      "state IN ('pending', 'pending_v2', 'running', 'done')")
    op.drop_index('uq_ops_marketing_active_create', table_name='ops_marketing_runs')
    op.drop_index('uq_ops_marketing_active_activity', table_name='ops_marketing_runs')
    active = sa.text("operation = 'add' AND state IN ('queued', 'running', 'unknown')")
    op.create_index('uq_ops_marketing_active_activity', 'ops_marketing_runs',
                    ['platform_shop_id', 'activity_id'], unique=True,
                    postgresql_where=active, sqlite_where=active)
    with op.batch_alter_table('ops_marketing_runs') as batch:
        batch.drop_constraint('ck_ops_marketing_activity', type_='check')
        batch.create_check_constraint('ck_ops_marketing_activity',
                                      "operation <> 'add' OR activity_id IS NOT NULL")
        batch.drop_constraint('ck_ops_marketing_operation', type_='check')
        batch.create_check_constraint('ck_ops_marketing_operation', "operation IN ('list', 'add')")
