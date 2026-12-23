"""Remember which ended months are settled with savings (#560).

Revision ID: 0060
Revises: 0059
"""

from alembic import op
import sqlalchemy as sa

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None

_TABLE = "budget_month_settlements"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("owner", sa.String(), sa.ForeignKey("users.username"), primary_key=True),
        sa.Column("period", sa.String(), primary_key=True),
        sa.Column("currency", sa.String(), primary_key=True),
        sa.Column("amount", sa.String(), nullable=False),
        sa.Column("settled_at", sa.Float(), nullable=False),
        sa.CheckConstraint(
            "length(period) = 7 AND period GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]' "
            "AND substr(period, 6, 2) BETWEEN '01' AND '12'",
            name="ck_budget_month_settlements_period",
        ),
        sa.CheckConstraint("length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'",
                           name="ck_budget_month_settlements_currency"),
        sa.CheckConstraint("length(amount) BETWEEN 1 AND 192", name="ck_budget_month_settlements_amount"),
        sa.CheckConstraint("settled_at >= 0", name="ck_budget_month_settlements_settled_at"),
    )


def downgrade() -> None:
    op.drop_table(_TABLE)
