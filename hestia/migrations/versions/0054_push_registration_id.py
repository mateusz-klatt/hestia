"""An optional app-chosen id on each alarm push registration (#485).

Every alert carries it, so that a phone can tell whose registration the alert was sent for.

Revision ID: 0054
Revises: 0053
"""
import sqlalchemy as sa
from alembic import op

revision = "0054"
down_revision = "0053"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("push_tokens", sa.Column("registration_id", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("push_tokens", "registration_id")
