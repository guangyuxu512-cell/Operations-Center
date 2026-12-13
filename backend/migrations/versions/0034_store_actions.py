"""Fence single-store product changes from legacy read-only executors."""
from alembic import op
import sqlalchemy as sa

revision = '0034_store_actions'
down_revision = '0033_single_discount'
branch_labels = None
depends_on = None


def _queue(include_actions):
    kinds = "'selection', 'store', 'marketing'"
    states = "'pending', 'pending_v2', 'pending_v3', 'running', 'done'"
    if include_actions:
        kinds += ", 'store_action'"
        states += ", 'pending_action'"
    with op.batch_alter_table('ops_rpa_tasks') as batch:
        if include_actions:
            batch.create_check_constraint('ck_ops_product_attempt',
                "(kind = 'store_action' AND state IN ('pending_action','running','done') AND attempt <= 1)"
                " OR (kind <> 'store_action' AND state <> 'pending_action')")
        else:
            batch.drop_constraint('ck_ops_product_attempt', type_='check')
        for field, values in (('kind', kinds), ('state', states)):
            name = 'ck_ops_rpa_' + field
            batch.drop_constraint(name, type_='check')
            batch.create_check_constraint(name, f'{field} IN ({values})')


def upgrade():
    _queue(True)
    op.create_table('ops_store_product_actions',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('request_key', sa.String(36), nullable=False),
        sa.Column('item_index', sa.Integer, nullable=False, server_default='0'),
        sa.UniqueConstraint('request_key', 'item_index', name='uq_store_action_request_item'),
        sa.Column('device_id', sa.String(36), nullable=False),
        sa.Column('local_shop_id', sa.String(160), nullable=False),
        sa.Column('platform_shop_id', sa.String(160), nullable=False),
        sa.Column('product_id', sa.String(32), nullable=False),
        sa.Column('operation', sa.String(16), nullable=False),
        sa.Column('actor', sa.String(64), nullable=False),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('result', sa.JSON),
        sa.Column('error_code', sa.String(64)),
        sa.Column('created_at', sa.Integer, nullable=False),
        sa.Column('updated_at', sa.Integer, nullable=False),
        sa.CheckConstraint("operation IN ('relist', 'delist', 'delete')", name='ck_store_action_operation'),
        sa.CheckConstraint("state IN ('queued', 'running', 'succeeded', 'failed', 'unknown', 'resolved')",
                           name='ck_store_action_state'))
    live = sa.text("state IN ('queued', 'running', 'unknown')")
    op.create_index('uq_store_action_live', 'ops_store_product_actions', ['platform_shop_id', 'product_id'],
                    unique=True, sqlite_where=live, postgresql_where=live)


def downgrade():
    db = op.get_bind()
    if (db.scalar(sa.text('SELECT 1 FROM ops_store_product_actions LIMIT 1'))
            or db.scalar(sa.text("SELECT 1 FROM ops_rpa_tasks WHERE kind='store_action' OR state='pending_action' LIMIT 1"))):
        raise RuntimeError('store product action history must be preserved')
    _queue(False)
    op.drop_table('ops_store_product_actions')
