"""Record the rule key id of owner-keyed mortgage match references (#373).

NULL marks references stored before #373 as unsalted SHA-256 digests. The app keys them with the
rule key, which Alembic does not have, so this migration only adds the column.

Revision ID: 0043
Revises: 0042
"""
from alembic import op
import sqlalchemy as sa

revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("budget_mortgage_schedules", sa.Column("match_references_key_id", sa.String(16), nullable=True))


def downgrade() -> None:
    op.drop_column("budget_mortgage_schedules", "match_references_key_id")
