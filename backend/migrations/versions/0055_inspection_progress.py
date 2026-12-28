"""Cover open item counts and oldest progress without fetching closed task payloads."""
from alembic import op
import sqlalchemy as sa

revision = '0055_inspection_progress'
down_revision = '0054_jiancent_pool'
branch_labels = depends_on = None

INDEX = 'ix_ops_task_open_progress'
TABLE = 'ops_task_ledger'
COLUMNS = ['kind', 'step', 'reason', 'state', 'lease_until']
INCLUDE = ['progress_at', 'created_at', 'id']
PREDICATE = ("object_type <> 'batch' AND closed_at IS NULL "
             "AND state <> 'completed' AND state <> 'failed'")


def _canonical(value):
    return ''.join(c for c in value.replace('::text', '') if c not in ' ()')


def upgrade():
    conn = op.get_bind()
    if conn.dialect.name != 'postgresql':
        return
    with op.get_context().autocommit_block():
        op.create_index(INDEX, TABLE, COLUMNS, if_not_exists=True, postgresql_concurrently=True,
                        postgresql_include=INCLUDE, postgresql_where=sa.text(PREDICATE))
        definition = conn.scalar(sa.text("""
            SELECT pg_get_indexdef(indexrelid) FROM pg_index
            WHERE indexrelid=to_regclass(:name) AND indrelid=to_regclass(:table)
              AND indisvalid AND indisready AND indislive AND NOT indisunique
        """), dict(name=INDEX, table=TABLE))
        expected = f"USING btree ({', '.join(COLUMNS)}) INCLUDE ({', '.join(INCLUDE)}) WHERE {PREDICATE}"
        if not definition or not _canonical(definition).endswith(_canonical(expected)):
            raise RuntimeError('Invalid or conflicting index ' + INDEX)


def downgrade():
    if op.get_bind().dialect.name == 'postgresql':
        with op.get_context().autocommit_block():
            op.drop_index(INDEX, table_name=TABLE, if_exists=True, postgresql_concurrently=True)
