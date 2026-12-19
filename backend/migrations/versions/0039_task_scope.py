"""Expand only. Run on a verified restore first. Quiesce legacy ledger writers before 0040."""
import sqlalchemy as sa
from alembic import op

revision = '0039_task_scope'
down_revision = '0038_task_ledger'
branch_labels = depends_on = None


def upgrade():
    op.add_column('ops_groups', sa.Column('ledger_rule', sa.String(48)))
    op.add_column('ops_groups', sa.Column('ledger_window', sa.Integer()))
    with op.batch_alter_table('ops_task_ledger') as t:
        t.add_column(sa.Column('source_scope', sa.String(48), nullable=False, server_default='operations'))
        t.add_column(sa.Column('shop_id', sa.String(40), nullable=False, server_default=''))
        t.add_column(sa.Column('rule_version', sa.Integer(), nullable=False, server_default='1'))
        t.add_column(sa.Column('attempt_id', sa.String(36)))
        t.add_column(sa.Column('result_type', sa.String(16)))
        t.add_column(sa.Column('closed_at', sa.Integer()))
        t.add_column(sa.Column('summary_event_id', sa.String(36)))
        t.alter_column('owner_window', existing_type=sa.Integer(), nullable=True)
        t.drop_constraint('ck_ops_task_state', type_='check')
        t.create_check_constraint('ck_ops_task_state', "state IN ('pending','running','retry','review','completed','failed')")


def downgrade():
    if (op.get_bind().scalar(sa.text("SELECT 1 FROM ops_task_ledger LIMIT 1")) or
            op.get_bind().scalar(sa.text("SELECT 1 FROM ops_groups WHERE ledger_rule IS NOT NULL LIMIT 1"))):
        raise RuntimeError("Preserve task evidence and group rules during rollback")
    with op.batch_alter_table('ops_task_ledger') as t:
        t.drop_constraint('ck_ops_task_state', type_='check')
        t.create_check_constraint('ck_ops_task_state', "state IN ('pending','running','retry','review','completed')")
        t.alter_column('owner_window', existing_type=sa.Integer(), nullable=False)
        for column in ('source_scope','shop_id','attempt_id','rule_version','result_type','closed_at','summary_event_id'):
            t.drop_column(column)
    op.drop_column('ops_groups','ledger_window')
    op.drop_column('ops_groups','ledger_rule')
