"""Look up an object's whole history without guessing its kind or shop."""
from alembic import op
import sqlalchemy as sa

revision = '0047_ledger_object_time'
down_revision = '0046_ledger_types'
branch_labels = depends_on = None

INDEX = 'ix_ops_task_object_time'
TABLE = 'ops_task_ledger'
COLUMNS = ['object_id', 'created_at', 'id']


def upgrade():
    conn = op.get_bind()
    if conn.dialect.name != 'postgresql':
        op.create_index(INDEX, TABLE, COLUMNS)
        return
    with op.get_context().autocommit_block():
        op.create_index(INDEX, TABLE, COLUMNS, if_not_exists=True, postgresql_concurrently=True)
        definition = conn.scalar(sa.text("""
            SELECT pg_get_indexdef(indexrelid) FROM pg_index
            WHERE indexrelid=to_regclass(:name) AND indrelid=to_regclass(:table)
            AND indisvalid AND indisready AND NOT indisunique
        """), dict(name=INDEX, table=TABLE))
        if not definition or not definition.endswith(' USING btree (' + ', '.join(COLUMNS) + ')'):
            raise RuntimeError(f'Invalid or conflicting index {INDEX}')


def downgrade():
    if op.get_bind().dialect.name == 'postgresql':
        with op.get_context().autocommit_block():
            op.drop_index(INDEX, table_name=TABLE, if_exists=True, postgresql_concurrently=True)
    else:
        op.drop_index(INDEX, table_name=TABLE)
