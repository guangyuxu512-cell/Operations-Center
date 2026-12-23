"""Disjoint promotion requests may overlap. Keep the previous fence for every other task."""
from contextlib import nullcontext

from alembic import op
import sqlalchemy as sa


revision = '0049_promotion_rounds'
down_revision = '0048_listing_trace'
branch_labels = depends_on = None
TABLE = 'ops_task_ledger'
KEYS = 'kind, source_scope, object_type, object_id, shop_id'
OLD = 'uq_ops_task_open_scope'
NEW = 'uq_ops_task_open_round'
TRACE = 'ix_ops_promotion_library'
SCOPE = "kind='promotion' AND detail ->> 'promotionRequestKey' IS NOT NULL"


def create(conn, name, columns, predicate, unique):
    pg = conn.dialect.name == 'postgresql'
    concurrently = 'CONCURRENTLY ' if pg else ''
    op.execute(f"CREATE {'UNIQUE ' if unique else ''}INDEX {concurrently}IF NOT EXISTS "
               f"{name} ON {TABLE} ({columns}) WHERE {predicate}")
    if pg:
        actual = conn.scalar(sa.text("""
            SELECT pg_get_indexdef(indexrelid) FROM pg_index
            WHERE indexrelid=to_regclass(:name) AND indrelid=to_regclass(:table)
              AND indisvalid AND indisready AND indisunique=:unique
        """), dict(name=name, table=TABLE, unique=unique))
        expected = f"USING btree ({columns}) WHERE {predicate}"
    else:
        actual = conn.scalar(sa.text("SELECT sql FROM sqlite_master WHERE type='index' AND name=:name"),
                             dict(name=name))
        expected = f"CREATE {'UNIQUE ' if unique else ''}INDEX {name} ON {TABLE} ({columns}) WHERE {predicate}"

    def canonical(value):
        return ''.join(c for c in value.replace('::text', '') if c not in ' ()')

    if not actual or not canonical(actual).endswith(canonical(expected)):
        raise RuntimeError('Invalid or conflicting index ' + name)


def upgrade():
    conn = op.get_bind()
    pg = conn.dialect.name == 'postgresql'
    with op.get_context().autocommit_block() if pg else nullcontext():
        create(conn, TRACE, "((detail ->> 'productLibraryId')), id", SCOPE, False)
        create(conn, NEW, KEYS + ", (COALESCE(detail ->> 'promotionRequestKey', ''))", 'closed_at IS NULL', True)
        # Never drop an existing constraint until its replacement is valid.
        op.drop_index(OLD, table_name=TABLE, if_exists=True, postgresql_concurrently=pg)


def downgrade():
    conn = op.get_bind()
    if conn.scalar(sa.text(f"SELECT 1 FROM {TABLE} WHERE {SCOPE} LIMIT 1")):
        raise RuntimeError('Preserve promotion history. Disable observation instead.')
    pg = conn.dialect.name == 'postgresql'
    with op.get_context().autocommit_block() if pg else nullcontext():
        create(conn, OLD, KEYS, 'closed_at IS NULL', True)
        for name in (NEW, TRACE):
            op.drop_index(name, table_name=TABLE, if_exists=True, postgresql_concurrently=pg)
