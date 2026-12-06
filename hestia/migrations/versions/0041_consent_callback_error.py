"""Persist a sanitized provider callback error code on consent flows.

Revision ID: 0041
Revises: 0040
"""
from alembic import op
import sqlalchemy as sa

revision = "0041"
down_revision = "0040"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("budget_consent_flows", sa.Column("callback_error", sa.String(32), nullable=True))


def downgrade() -> None:
    op.drop_column("budget_consent_flows", "callback_error")
