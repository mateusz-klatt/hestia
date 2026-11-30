"""Index account-scoped receipt match dates.

Revision ID: 0038
Revises: 0037
"""
from alembic import op
import sqlalchemy as sa

revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None

_DATE_KEYS = ("transaction_date", "booking_date", "value_date")


def upgrade() -> None:
    # Keep each expression aligned with _indexed_payload_date. Damaged legacy
    # payloads must not prevent upgrading the rest of the ledger.
    for key in _DATE_KEYS:
        op.create_index(f"ix_budget_transactions_{key}", "budget_transactions", ["account_id", sa.text(
            f"(CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.{key}') END)"
        )])


def downgrade() -> None:
    for key in reversed(_DATE_KEYS):
        op.drop_index(f"ix_budget_transactions_{key}", table_name="budget_transactions")
