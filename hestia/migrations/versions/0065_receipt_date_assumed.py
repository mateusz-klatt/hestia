"""Remember when parse-text filled in today's date because no date could be read (#565).

``budget_receipts.date_assumed`` lets contract 0.131.0 clients warn the reader to verify the filled-in date on an
unconfirmed draft. Existing rows stay false, and a pre-0065 server inserting without the column defaults to false.

A downgrade drops the column; existing rows remain intact.

Revision ID: 0065
Revises: 0064
"""
import sqlalchemy as sa
from alembic import op

revision = "0065"
down_revision = "0064"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("budget_receipts", sa.Column("date_assumed", sa.Boolean(), nullable=False, server_default=sa.text("0")))


def downgrade() -> None:
    op.drop_column("budget_receipts", "date_assumed")
