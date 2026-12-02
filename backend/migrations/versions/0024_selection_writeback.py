"""Persist opt-in strategy writeback and terminal product identities."""
from alembic import op
import sqlalchemy as sa

revision = '0024_selection_writeback'
down_revision = '0023_capture_edit_receipt'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('ops_strategies', sa.Column('target_group_id', sa.String(36), nullable=True))
    op.add_column('ops_strategies', sa.Column('auto_writeback', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column('ops_selection_runs', sa.Column('target_group_id', sa.String(36), nullable=True))
    op.add_column('ops_selection_runs', sa.Column('writeback_state', sa.String(24), nullable=False, server_default='disabled'))
    for name in ('writeback_written', 'writeback_dup', 'writeback_skipped_terminal', 'writeback_failed'):
        op.add_column('ops_selection_runs', sa.Column(name, sa.Integer(), nullable=False, server_default='0'))
    op.add_column('ops_selection_runs', sa.Column('writeback_at', sa.Integer(), nullable=True))
    op.add_column('ops_selection_runs', sa.Column('writeback_error', sa.String(64), nullable=True))
    op.create_table('ops_candidate_terminals', sa.Column('platform', sa.String(24), primary_key=True),
        sa.Column('product_id', sa.String(32), primary_key=True), sa.Column('reason', sa.String(32), nullable=False),
        sa.Column('created_at', sa.Integer(), nullable=False))
    op.create_table('ops_selection_writebacks',
        sa.Column('run_id', sa.String(36), sa.ForeignKey('ops_selection_runs.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('product_id', sa.String(32), primary_key=True), sa.Column('outcome', sa.String(24), nullable=False),
        sa.Column('candidate_id', sa.String(36)), sa.Column('error_code', sa.String(64)),
        sa.Column('updated_at', sa.Integer(), nullable=False),
        sa.CheckConstraint("outcome IN ('written','dup','skipped_terminal','failed')", name='ck_ops_writeback_outcome'))
    # Preserve terminal decisions that still exist before this feature. Already
    # deleted historical records cannot be reconstructed from absent data.
    op.execute(sa.text("""INSERT INTO ops_candidate_terminals (platform,product_id,reason,created_at)
        SELECT c.platform,c.product_id,
          CASE WHEN t.product_id IS NOT NULL THEN 'transferred'
               WHEN c.source_status='rejected' THEN 'rejected'
               WHEN g.name='无货源' THEN 'no_source' ELSE 'discarded' END,
          c.updated_at
        FROM ops_candidates c JOIN ops_groups g ON g.id=c.group_id
        LEFT JOIN ops_sourcing_transfers t ON t.candidate_id=c.id
        WHERE t.product_id IS NOT NULL OR c.source_status='rejected' OR g.name IN ('已淘汰','无货源')"""))
    if op.get_bind().dialect.name != 'sqlite':
        op.create_foreign_key('fk_ops_strategy_target_group', 'ops_strategies', 'ops_groups', ['target_group_id'], ['id'], ondelete='RESTRICT')
        op.create_foreign_key('fk_ops_run_target_group', 'ops_selection_runs', 'ops_groups', ['target_group_id'], ['id'], ondelete='RESTRICT')


def downgrade():
    if any(op.get_bind().scalar(sa.text('SELECT COUNT(*) FROM '+table)) for table in ('ops_selection_writebacks','ops_candidate_terminals')):
        raise RuntimeError('selection writeback history must be preserved')
    if (op.get_bind().scalar(sa.text('SELECT COUNT(*) FROM ops_strategies WHERE target_group_id IS NOT NULL OR auto_writeback'))
            or op.get_bind().scalar(sa.text("SELECT COUNT(*) FROM ops_selection_runs WHERE target_group_id IS NOT NULL OR writeback_state != 'disabled'"))):
        raise RuntimeError('selection writeback configuration must be preserved')
    op.drop_table('ops_selection_writebacks')
    op.drop_table('ops_candidate_terminals')
    if op.get_bind().dialect.name != 'sqlite':
        op.drop_constraint('fk_ops_run_target_group', 'ops_selection_runs', type_='foreignkey')
        op.drop_constraint('fk_ops_strategy_target_group', 'ops_strategies', type_='foreignkey')
    for name in ('writeback_error', 'writeback_at', 'writeback_failed', 'writeback_skipped_terminal', 'writeback_dup', 'writeback_written', 'writeback_state', 'target_group_id'):
        op.drop_column('ops_selection_runs', name)
    op.drop_column('ops_strategies', 'auto_writeback')
    op.drop_column('ops_strategies', 'target_group_id')
