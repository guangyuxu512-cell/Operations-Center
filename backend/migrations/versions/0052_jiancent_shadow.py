"""Opt-in read-only quotes share the existing device queue and receipt fence."""
from alembic import op
import sqlalchemy as sa

revision = '0052_jiancent_shadow'
down_revision = '0051_ledger_counts'
branch_labels = None
depends_on = None


def _change(add):
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("SET LOCAL lock_timeout = '350ms'")
    kinds = "'selection', 'store', 'marketing', 'warehouse'"
    states = "'pending', 'pending_v2', 'pending_v3', 'pending_wh', 'running', 'done'"
    with op.batch_alter_table('ops_rpa_tasks') as batch:
        if add:
            batch.add_column(sa.Column('shadow_result', sa.JSON(), nullable=True))
            kinds += ", 'jiancent'"
            states += ", 'pending_jc'"
        else:
            batch.drop_column('shadow_result')
        for col, names in [('kind', kinds), ('state', states)]:
            batch.drop_constraint('ck_ops_rpa_' + col, type_='check')
            batch.create_check_constraint('ck_ops_rpa_' + col, f'{col} IN ({names})')


def upgrade():
    _change(True)
    op.create_index('ix_ops_rpa_jc_recent', 'ops_rpa_tasks', ['device_id','kind','finished_at'])
    op.create_index('ix_ops_rpa_jc_cursor', 'ops_rpa_tasks', ['device_id','kind','platform_shop_id','page_key'])


def downgrade():
    if op.get_bind().scalar(sa.text(
            "SELECT 1 FROM ops_rpa_tasks WHERE kind='jiancent' OR state='pending_jc' OR shadow_result IS NOT NULL LIMIT 1")):
        raise RuntimeError('Keep existing Jiancent receipts. Disable the channel instead.')
    op.drop_index('ix_ops_rpa_jc_cursor', table_name='ops_rpa_tasks')
    op.drop_index('ix_ops_rpa_jc_recent', table_name='ops_rpa_tasks')
    _change(False)
