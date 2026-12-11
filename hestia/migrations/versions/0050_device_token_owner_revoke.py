"""Remember when a budget owner revoked a device, so an older sign-in cannot reissue its access.

Adds ``budget_receipt_device_tokens.owner_revoked_at``.

SQLite ADD COLUMN and DROP COLUMN edit the stored CREATE TABLE text in place, so a downgrade
restores the 0049 schema text exactly. Older code does not know the rule, so the downgrade signs out
every member it applies to: their sessions could otherwise reissue what the owner revoked.

Revision ID: 0050
Revises: 0049
"""
from alembic import op

revision = "0050"
down_revision = "0049"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE budget_receipt_device_tokens ADD COLUMN owner_revoked_at FLOAT")


def downgrade() -> None:
    op.execute(
        "UPDATE users SET credential_generation = credential_generation + 1 WHERE username IN ("
        "SELECT coalesce(actor, owner) FROM budget_receipt_device_tokens WHERE owner_revoked_at IS NOT NULL)"
    )
    op.execute("ALTER TABLE budget_receipt_device_tokens DROP COLUMN owner_revoked_at")
