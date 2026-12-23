"""Remember which month the owner chose for an income (#562).

Revision ID: 0062
Revises: 0061

The column is added in place. Rebuilding the table would drop its projection triggers.
"""

from alembic import op
import sqlalchemy as sa

revision = "0062"
down_revision = "0061"
branch_labels = None
depends_on = None

_TABLE = "budget_annotations"
_COLUMN = "budget_period"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column(
        _COLUMN, sa.String(),
        sa.CheckConstraint(
            f"{_COLUMN} IS NULL OR (length({_COLUMN}) = 7 AND {_COLUMN} GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]' "
            f"AND substr({_COLUMN}, 6, 2) BETWEEN '01' AND '12')",
            name="ck_budget_annotations_budget_period",
        ),
    ))


def downgrade() -> None:
    op.drop_column(_TABLE, _COLUMN)
