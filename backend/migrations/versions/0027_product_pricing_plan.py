"""Store one shared discount and set of newcomer gifts per candidate."""
from alembic import op
import sqlalchemy as sa

revision = '0027_product_pricing_plan'
down_revision = '0026_group_run_history'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'ops_product_pricing_plans',
        sa.Column('candidate_id', sa.String(36), sa.ForeignKey('ops_candidates.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('discount_zhe', sa.Numeric(4, 2), nullable=False),
        sa.Column('stages', sa.JSON(), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.Integer(), nullable=False),
        sa.CheckConstraint('discount_zhe > 0 AND discount_zhe <= 10', name='ck_product_plan_discount'),
    )


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT 1 FROM ops_product_pricing_plans LIMIT 1')):
        raise RuntimeError('shared pricing plans must be preserved')
    op.drop_table('ops_product_pricing_plans')
