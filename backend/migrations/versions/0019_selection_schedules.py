"""Store new selection schedules in Operations, independent of the center."""
from alembic import op
import sqlalchemy as sa

revision = '0019_selection_schedules'
down_revision = '0018_rpa_direct_queue'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('ops_selection_schedules',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('strategy_id', sa.String(36), sa.ForeignKey('ops_strategies.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('enabled', sa.Boolean(), nullable=False),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('local_time', sa.String(5)),
        sa.Column('interval_hours', sa.Integer()),
        sa.Column('next_run_at', sa.Integer()),
        sa.Column('created_at', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.Integer(), nullable=False),
        sa.UniqueConstraint('strategy_id', name='uq_ops_schedule_strategy'),
        sa.CheckConstraint("kind IN ('daily', 'hourly')", name='ck_ops_schedule_kind'))
    op.create_index('ix_ops_schedule_due', 'ops_selection_schedules', ['enabled', 'next_run_at'])
    op.create_table('ops_selection_schedule_runs',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('schedule_id', sa.String(36), sa.ForeignKey('ops_selection_schedules.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('scheduled_for', sa.Integer(), nullable=False),
        sa.Column('submission_key', sa.String(36), nullable=False),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('operations_run_id', sa.String(36), sa.ForeignKey('ops_selection_runs.id', ondelete='RESTRICT')),
        sa.Column('error_code', sa.String(64)),
        sa.Column('created_at', sa.Integer(), nullable=False),
        sa.UniqueConstraint('schedule_id', 'scheduled_for', name='uq_ops_schedule_occurrence'),
        sa.UniqueConstraint('submission_key', name='uq_ops_schedule_submission'))
    op.create_index('ix_ops_selection_schedule_runs_schedule_id', 'ops_selection_schedule_runs', ['schedule_id'])


def downgrade():
    bind = op.get_bind()
    if (bind.scalar(sa.text('SELECT COUNT(*) FROM ops_selection_schedules'))
            or bind.scalar(sa.text('SELECT COUNT(*) FROM ops_selection_schedule_runs'))):
        raise RuntimeError('cannot remove selection schedule data')
    op.drop_index('ix_ops_selection_schedule_runs_schedule_id', table_name='ops_selection_schedule_runs')
    op.drop_table('ops_selection_schedule_runs')
    op.drop_index('ix_ops_schedule_due', table_name='ops_selection_schedules')
    op.drop_table('ops_selection_schedules')
