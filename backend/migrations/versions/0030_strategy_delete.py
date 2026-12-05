"""Retain selection history when deleting a strategy."""
from alembic import op
import sqlalchemy as sa

revision = '0030_strategy_delete'
down_revision = '0029_marketing_v2_queue'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('ops_strategies') as batch:
        batch.add_column(sa.Column('deleted_at', sa.Integer()))
        batch.alter_column('name_key', existing_type=sa.String(200), nullable=True)
        batch.create_check_constraint(
            'ck_ops_strategy_deleted',
            "(deleted_at IS NULL AND name_key IS NOT NULL) OR "
            "(deleted_at IS NOT NULL AND NOT enabled AND name_key IS NULL AND target_group_id IS NULL)",
        )


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT 1 FROM ops_strategies WHERE deleted_at IS NOT NULL LIMIT 1')):
        raise RuntimeError('deleted selection strategies must be preserved')
    with op.batch_alter_table('ops_strategies') as batch:
        batch.drop_constraint('ck_ops_strategy_deleted', type_='check')
        batch.alter_column('name_key', existing_type=sa.String(200), nullable=False)
        batch.drop_column('deleted_at')
