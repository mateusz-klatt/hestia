"""Keep one balance per account and day (#627).

A bank tells only the balance of now, and each read replaces the one before. The first rows come from the balances that
are stored now, under the day in Warsaw on which they were read. The projection of the budget doesn't depend on this
table, so it gets none of the triggers of migration 0059.

Revision ID: 0060
Revises: 0059
"""
from collections import Counter
from datetime import datetime
import json
from zoneinfo import ZoneInfo

from alembic import op
import sqlalchemy as sa

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None

_TABLE = "budget_balance_days"


def _first_rows(balances_json, fetched_at):
    day = datetime.fromtimestamp(fetched_at, ZoneInfo("Europe/Warsaw")).date().isoformat()
    balances = {}
    seen = Counter()
    for balance in json.loads(balances_json):
        key = balance["balance_type"], balance["balance_amount"]["currency"]
        seen[key] += 1
        balances[key] = balance["balance_amount"]["amount"], balance.get("reference_date")
    # Two balances of the same type and currency: nothing says which one is right.
    return [(day, *key, *balance, fetched_at) for key, balance in balances.items() if seen[key] == 1]


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("account_id", sa.String(), sa.ForeignKey("budget_accounts.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("day", sa.String(), primary_key=True),
        sa.Column("balance_type", sa.String(), primary_key=True),
        sa.Column("currency", sa.String(), primary_key=True),
        sa.Column("amount", sa.String(), nullable=False),
        sa.Column("reference_date", sa.String()),
        sa.Column("fetched_at", sa.Float(), nullable=False),
    )
    bind = op.get_bind()
    stored = bind.exec_driver_sql(
        "SELECT a.id, a.balances_json, c.last_success FROM budget_accounts a JOIN budget_components c "
        "ON c.account_id = a.id AND c.operation = 'balances' WHERE c.last_success IS NOT NULL").all()
    for account_id, balances_json, fetched_at in stored:
        try:
            with bind.begin_nested():
                for row in _first_rows(balances_json, fetched_at):
                    bind.exec_driver_sql(f"INSERT INTO {_TABLE} (account_id, day, balance_type, currency, amount, "
                                         "reference_date, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?)", (account_id, *row))
        except sa.exc.OperationalError:
            raise  # The database itself fails, for example on a full disk. SQLite may have undone the new table as well.
        except Exception:
            continue  # Damaged. The history of this account begins with its next read, and Hestia still starts.


def downgrade() -> None:
    op.drop_table(_TABLE)
