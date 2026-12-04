"""Track marketing writes without replaying uncertain attempts."""
from alembic import op
import sqlalchemy as sa

revision = '0028_marketing_runs'
down_revision = '0027_product_pricing_plan'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('ops_rpa_tasks') as batch:
        batch.drop_constraint('ck_ops_rpa_kind', type_='check')
        batch.create_check_constraint('ck_ops_rpa_kind', "kind IN ('selection', 'store', 'marketing')")
    op.create_table('ops_marketing_runs',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('request_key', sa.String(36), nullable=False),
        sa.Column('device_id', sa.String(36), nullable=False),
        sa.Column('local_shop_id', sa.String(160), nullable=False),
        sa.Column('platform_shop_id', sa.String(160), nullable=False),
        sa.Column('operation', sa.String(16), nullable=False),
        sa.Column('activity_id', sa.String(64)),
        sa.Column('request', sa.JSON(), nullable=False),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('result', sa.JSON()),
        sa.Column('error_code', sa.String(64)),
        sa.Column('created_at', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.Integer(), nullable=False),
        sa.UniqueConstraint('request_key', name='uq_ops_marketing_request'),
        sa.CheckConstraint("operation IN ('list', 'add')", name='ck_ops_marketing_operation'),
        sa.CheckConstraint("state IN ('queued', 'running', 'succeeded', 'failed', 'unknown', 'resolved')",
                           name='ck_ops_marketing_state'),
        sa.CheckConstraint("operation <> 'add' OR activity_id IS NOT NULL", name='ck_ops_marketing_activity'))
    op.create_index('ix_ops_marketing_shop_created', 'ops_marketing_runs', ['platform_shop_id', 'created_at'])
    active = sa.text("operation = 'add' AND state IN ('queued', 'running', 'unknown')")
    op.create_index('uq_ops_marketing_active_activity', 'ops_marketing_runs',
                    ['platform_shop_id', 'activity_id'], unique=True,
                    postgresql_where=active, sqlite_where=active)


def downgrade():
    connection = op.get_bind()
    if connection.scalar(sa.text('SELECT 1 FROM ops_marketing_runs LIMIT 1')):
        raise RuntimeError('marketing history must be preserved')
    if connection.scalar(sa.text("SELECT 1 FROM ops_rpa_tasks WHERE kind = 'marketing' LIMIT 1")):
        raise RuntimeError('marketing tasks must be preserved')
    op.drop_index('uq_ops_marketing_active_activity', table_name='ops_marketing_runs')
    op.drop_index('ix_ops_marketing_shop_created', table_name='ops_marketing_runs')
    op.drop_table('ops_marketing_runs')
    with op.batch_alter_table('ops_rpa_tasks') as batch:
        batch.drop_constraint('ck_ops_rpa_kind', type_='check')
        batch.create_check_constraint('ck_ops_rpa_kind', "kind IN ('selection', 'store')")
