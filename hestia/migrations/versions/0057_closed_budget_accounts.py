"""Closed budget accounts.

``budget_accounts.closed`` marks an account that no longer exists at the bank. Its history stays in the reports, but it
is never fetched, never stale, and owes nothing. No account is closed yet.

Revision ID: 0057
Revises: 0056
"""
import sqlalchemy as sa
from alembic import op

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("budget_accounts", sa.Column("closed", sa.Boolean(), nullable=False, server_default=sa.text("0")))


def downgrade() -> None:
    op.drop_column("budget_accounts", "closed")
