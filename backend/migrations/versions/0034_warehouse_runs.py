"""Track warehouse online/offline writes without replaying uncertain attempts.

Rollback: downgrade refuses while any warehouse run or warehouse queue task
exists, because that history is the accounting/reconciliation record for
platform writes. With no warehouse history it drops the table and restores
the previous queue kind/state constraints.
"""
from alembic import op
import sqlalchemy as sa

revision = '0034_warehouse_runs'
down_revision = '0033_single_discount'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('ops_rpa_tasks') as batch:
        batch.drop_constraint('ck_ops_rpa_kind', type_='check')
        batch.create_check_constraint('ck_ops_rpa_kind',
                                      "kind IN ('selection', 'store', 'marketing', 'warehouse')")
        batch.drop_constraint('ck_ops_rpa_state', type_='check')
        batch.create_check_constraint('ck_ops_rpa_state',
                                      "state IN ('pending', 'pending_v2', 'pending_v3', 'pending_wh', 'running', 'done')")
    op.create_table('ops_warehouse_runs',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('request_key', sa.String(36), nullable=False),
        sa.Column('device_id', sa.String(36), nullable=False),
        sa.Column('local_shop_id', sa.String(160), nullable=False),
        sa.Column('platform_shop_id', sa.String(160), nullable=False),
        sa.Column('operation', sa.String(16), nullable=False),
        sa.Column('product_id', sa.String(32), nullable=False),
        sa.Column('request', sa.JSON(), nullable=False),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('result', sa.JSON()),
        sa.Column('error_code', sa.String(64)),
        sa.Column('created_at', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.Integer(), nullable=False),
        sa.UniqueConstraint('request_key', name='uq_ops_warehouse_request'),
        sa.CheckConstraint("operation IN ('online', 'offline')", name='ck_ops_warehouse_operation'),
        sa.CheckConstraint("state IN ('queued', 'running', 'succeeded', 'failed', 'unknown', 'resolved')",
                           name='ck_ops_warehouse_state'))
    op.create_index('ix_ops_warehouse_shop_created', 'ops_warehouse_runs', ['platform_shop_id', 'created_at'])
    active = sa.text("state IN ('queued', 'running', 'unknown')")
    op.create_index('uq_ops_warehouse_active_product', 'ops_warehouse_runs',
                    ['platform_shop_id', 'product_id'], unique=True,
                    postgresql_where=active, sqlite_where=active)
    # Production migrations may run as a superuser while the app connects as
    # operations_center_app; without this grant the API 500s on first use
    # (observed 2026-12-14). No-op where the role does not exist (tests/dev).
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("""DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'operations_center_app') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON ops_warehouse_runs TO operations_center_app;
            END IF;
        END $$""")


def downgrade():
    connection = op.get_bind()
    if connection.scalar(sa.text('SELECT 1 FROM ops_warehouse_runs LIMIT 1')):
        raise RuntimeError('warehouse history must be preserved')
    if connection.scalar(sa.text("SELECT 1 FROM ops_rpa_tasks WHERE kind = 'warehouse' "
                                 "OR state = 'pending_wh' LIMIT 1")):
        raise RuntimeError('warehouse tasks must be preserved')
    op.drop_index('uq_ops_warehouse_active_product', table_name='ops_warehouse_runs')
    op.drop_index('ix_ops_warehouse_shop_created', table_name='ops_warehouse_runs')
    op.drop_table('ops_warehouse_runs')
    with op.batch_alter_table('ops_rpa_tasks') as batch:
        batch.drop_constraint('ck_ops_rpa_state', type_='check')
        batch.create_check_constraint('ck_ops_rpa_state',
                                      "state IN ('pending', 'pending_v2', 'pending_v3', 'running', 'done')")
        batch.drop_constraint('ck_ops_rpa_kind', type_='check')
        batch.create_check_constraint('ck_ops_rpa_kind', "kind IN ('selection', 'store', 'marketing')")
