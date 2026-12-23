"""activity details

Revision ID: 8c1d5e0a42b7
Revises: 70ce26a61960
Create Date: 2026-12-23 10:30:00
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '8c1d5e0a42b7'
down_revision = '70ce26a61960'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('garmin_activities', sa.Column(
        'details', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False))


def downgrade() -> None:
    op.drop_column('garmin_activities', 'details')
