"""Remember which device token replaced an ended one during a renewal (#643).

``renewed_to_id`` lets a retry of a lost renewal answer (contract 0.126.0) rotate the unused successor in place so the
phone keeps ``presence.report`` and does not take a second device slot.

A downgrade drops the index and column; a retry after a lost renewal answer then behaves as under 0.115.0 (no presence).

Revision ID: 0064
Revises: 0063
"""
from alembic import op

revision = "0064"
down_revision = "0063"
branch_labels = None
depends_on = None

_TABLE = "budget_receipt_device_tokens"
_INDEX = "ix_budget_receipt_device_tokens_renewed_to"


def upgrade() -> None:
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN renewed_to_id VARCHAR REFERENCES {_TABLE}(id) ON DELETE SET NULL")
    op.create_index(_INDEX, _TABLE, ["renewed_to_id"])


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE)
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN renewed_to_id")
