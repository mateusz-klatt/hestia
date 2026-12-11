"""Remember the native session behind a device token, so revoking the device can bar that session.

Adds two columns to ``budget_receipt_device_tokens``: ``session_jti``, the session that last issued or
rotated the token (NULL for earlier rows and for tokens that came from no session), and
``session_barred``, set when the budget owner revokes the device.

SQLite ADD COLUMN and DROP COLUMN edit the stored CREATE TABLE text in place, so a downgrade
restores the 0049 schema text exactly.

Revision ID: 0050
Revises: 0049
"""
from alembic import op

revision = "0050"
down_revision = "0049"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE budget_receipt_device_tokens ADD COLUMN session_jti VARCHAR")
    op.execute(
        "ALTER TABLE budget_receipt_device_tokens ADD COLUMN session_barred BOOLEAN DEFAULT 0 NOT NULL"
    )
    op.create_index("ix_budget_receipt_device_tokens_session", "budget_receipt_device_tokens", ["session_jti"])


def downgrade() -> None:
    op.drop_index("ix_budget_receipt_device_tokens_session", table_name="budget_receipt_device_tokens")
    op.execute("ALTER TABLE budget_receipt_device_tokens DROP COLUMN session_barred")
    op.execute("ALTER TABLE budget_receipt_device_tokens DROP COLUMN session_jti")
