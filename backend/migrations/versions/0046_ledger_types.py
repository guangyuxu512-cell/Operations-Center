"""Definitions for new candidate work. Never modify existing ledger rows."""
import sqlalchemy as sa
from alembic import op

revision = '0046_ledger_types'
down_revision = '0045_ledger_batches'
branch_labels = depends_on = None


def upgrade():
    op.create_table('ops_ledger_types',
                    sa.Column('kind', sa.String(40), primary_key=True),
                    sa.Column('name_key', sa.String(256), unique=True, nullable=False),
                    sa.Column('owner', sa.String(64), nullable=False),
                    sa.Column('definition', sa.JSON(), nullable=False),
                    sa.Column('updated_at', sa.Integer(), nullable=False))


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT 1 FROM ops_ledger_types LIMIT 1')):
        raise RuntimeError('任务类型已在使用，请关闭创建开关，保留在途任务和规则')
    op.drop_table('ops_ledger_types')
