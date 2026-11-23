"""Allow temporary selection runs without creating a saved strategy."""
from alembic import op
import sqlalchemy as sa

revision = '0006_selection_direct_runs'
down_revision = '0005_selection_basic_on_demand'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('ops_selection_runs') as batch:
        batch.alter_column('strategy_id', existing_type=sa.String(36), nullable=True)
        batch.alter_column('strategy_version', existing_type=sa.Integer(), nullable=True)


def downgrade():
    connection = op.get_bind()
    count = connection.scalar(sa.text('SELECT count(*) FROM ops_selection_runs '
                                      'WHERE strategy_id IS NULL OR strategy_version IS NULL'))
    if count:
        raise RuntimeError('Temporary selection run history must be preserved before downgrading')
    with op.batch_alter_table('ops_selection_runs') as batch:
        batch.alter_column('strategy_id', existing_type=sa.String(36), nullable=False)
        batch.alter_column('strategy_version', existing_type=sa.Integer(), nullable=False)
