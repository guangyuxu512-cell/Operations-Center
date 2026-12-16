"""Verified public copies, separate from immutable collector payloads."""

from alembic import op
import sqlalchemy as sa


revision = '0036_capture_image_links'
down_revision = '0035_capture_corrections'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'ops_capture_image_links',
        sa.Column('source_url', sa.Text(), primary_key=True),
        sa.Column('cdn_url', sa.Text(), nullable=False),
        sa.Column('verified_at', sa.Integer(), nullable=False),
    )


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT 1 FROM ops_capture_image_links LIMIT 1')):
        raise RuntimeError('preserve verified image links when rolling back the application')
    op.drop_table('ops_capture_image_links')
