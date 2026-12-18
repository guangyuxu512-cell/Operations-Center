"""After old writers exit and 0040 validation, allow multiple shops."""
from alembic import op
import sqlalchemy as sa

revision = '0041_task_cutover'
down_revision = '0040_task_indexes'
branch_labels = depends_on = None


def upgrade():
    old = ('uq_ops_task_current', 'ix_ops_task_history', 'ix_ops_task_expiry')
    if op.get_bind().dialect.name == 'postgresql':
        with op.get_context().autocommit_block():
            op.execute("""DO $check$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_index WHERE indexrelid='uq_ops_task_open_scope'::regclass
                    AND indrelid='ops_task_ledger'::regclass AND indisvalid AND indisunique AND indisready)
                THEN RAISE EXCEPTION 'Scoped task index is not ready'; END IF; END $check$""")
            for name in old:
                op.drop_index(name, table_name='ops_task_ledger', postgresql_concurrently=True, if_exists=True)
    else:
        for name in old:
            op.drop_index(name, table_name='ops_task_ledger')


def downgrade():
    # Empty development databases only. Do not commit any intermediate downgrade.
    if op.get_bind().scalar(sa.text("SELECT 1 FROM ops_task_ledger LIMIT 1")):
        raise RuntimeError("Preserve task history. Disable intake instead.")
    active = sa.text('left_at IS NULL')
    finished = sa.text('finished_at IS NOT NULL')
    op.create_index('uq_ops_task_current', 'ops_task_ledger', ['kind', 'object_type', 'object_id'],
                    unique=True, sqlite_where=active, postgresql_where=active)
    op.create_index('ix_ops_task_history', 'ops_task_ledger', ['kind', 'object_type', 'object_id', 'created_at'])
    op.create_index('ix_ops_task_expiry', 'ops_task_ledger', ['finished_at'],
                    sqlite_where=finished, postgresql_where=finished)
