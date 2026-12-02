"""Retain historical target group IDs without blocking later group removal."""
from alembic import op
import sqlalchemy as sa

revision = '0026_group_run_history'
down_revision = '0025_reporting_outbox'
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != 'sqlite':
        op.drop_constraint('fk_ops_run_target_group', 'ops_selection_runs', type_='foreignkey')


def downgrade():
    if op.get_bind().dialect.name != 'sqlite':
        missing = op.get_bind().scalar(sa.text("""SELECT count(*) FROM ops_selection_runs r
            LEFT JOIN ops_groups g ON g.id=r.target_group_id
            WHERE r.target_group_id IS NOT NULL AND g.id IS NULL"""))
        if missing:
            raise RuntimeError('historical run targets must be preserved')
        op.create_foreign_key('fk_ops_run_target_group', 'ops_selection_runs', 'ops_groups',
                              ['target_group_id'], ['id'], ondelete='RESTRICT')
