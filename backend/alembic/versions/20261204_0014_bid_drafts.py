"""Add bid draft flag.

Revision ID: 20261204_0014
Revises: 20261112_0013
"""
from alembic import op
import sqlalchemy as sa

revision = "20261204_0014"
down_revision = "20261112_0013"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("bids", sa.Column("is_draft", sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade():
    op.drop_column("bids", "is_draft")
