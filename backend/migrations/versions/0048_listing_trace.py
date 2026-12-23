"""Look up an independent shop observation and reverse a verified platform number."""
from contextlib import nullcontext
from alembic import op
import sqlalchemy as sa

revision = '0048_listing_trace'
down_revision = '0047_ledger_object_time'
branch_labels = depends_on = None

INDEXES = [
    ('ix_ops_store_product_identity', 'ops_store_products', 'product_id, visible, platform_shop_id', ''),
    ('ix_ops_task_listing_product', 'ops_task_ledger', "((detail ->> 'platformProductId'))", "kind='listing'"),
    ('ix_ops_task_listing_shop', 'ops_task_ledger', 'source_scope, shop_id, created_at, id',
     "kind='listing' AND detail ->> 'platformShopId' IS NOT NULL"),
]


def upgrade():
    conn = op.get_bind()
    pg = conn.dialect.name == 'postgresql'
    with op.get_context().autocommit_block() if pg else nullcontext():
        for name, table, keys, where in INDEXES:
            concurrent = 'CONCURRENTLY IF NOT EXISTS ' if pg else ''
            clause = ' WHERE ' + where if where else ''
            op.execute(f"CREATE INDEX {concurrent}{name} ON {table} ({keys}){clause}")
            if pg:
                definition = conn.scalar(sa.text("""
                    SELECT pg_get_indexdef(indexrelid) FROM pg_index
                    WHERE indexrelid=to_regclass(:name) AND indrelid=to_regclass(:table)
                      AND indisvalid AND indisready AND NOT indisunique
                """), dict(name=name, table=table))
                def canonical(value):
                    return ''.join(c for c in value.replace('::text','') if c not in ' ()')
                if not definition or not canonical(definition).endswith(canonical('USING btree ' + keys + clause)):
                    raise RuntimeError('Invalid or conflicting index ' + name)


def downgrade():
    pg = op.get_bind().dialect.name == 'postgresql'
    with op.get_context().autocommit_block() if pg else nullcontext():
        for name, table, _, _ in reversed(INDEXES):
            op.drop_index(name, table_name=table, if_exists=True, postgresql_concurrently=pg)
