"""Receipts submitted through the MCP ``receipt_add`` tool, for retry protection (#468).

Rows outlive the draft they name, so ``receipt_id`` is deliberately no foreign key.

A downgrade drops the records, so a retry that spans it can save a receipt twice. It also removes the
``hestia.receipts.write`` scope everywhere. An older build's consent page cannot describe the scope
(pending requests), and lets any client registered with it request it (client scope lists). Grants and
tokens keep their other scopes; with this one they could write again after an upgrade, without the
retry records.

Revision ID: 0051
Revises: 0050
"""
from alembic import op
import sqlalchemy as sa

revision = "0051"
down_revision = "0050"
branch_labels = None
depends_on = None

_TABLE = "mcp_receipt_submissions"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("client_id", sa.String(), sa.ForeignKey("mcp_oauth_clients.client_id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("actor", sa.String(), sa.ForeignKey("users.username", ondelete="CASCADE"), nullable=False),
        sa.Column("owner", sa.String(), sa.ForeignKey("users.username", ondelete="CASCADE"), nullable=False),
        sa.Column("key_hash", sa.String(), nullable=True),
        sa.Column("fingerprint", sa.String(), nullable=False),
        sa.Column("receipt_id", sa.String(), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
    )
    op.create_index("ix_mcp_receipt_submissions_caller", _TABLE, ["client_id", "actor", "owner", "fingerprint"])
    op.create_index("ix_mcp_receipt_submissions_created_at", _TABLE, ["created_at"])
    op.create_index("uq_mcp_receipt_submissions_key", _TABLE, ["client_id", "actor", "key_hash"], unique=True,
                    sqlite_where=sa.text("key_hash IS NOT NULL"))


def downgrade() -> None:
    op.drop_table(_TABLE)
    op.execute("DELETE FROM app_meta WHERE key = 'mcp_receipt_fingerprint_key'")
    op.execute("DELETE FROM mcp_oauth_requests WHERE ' ' || scopes || ' ' LIKE '% hestia.receipts.write %'")
    for table in ("mcp_oauth_clients", "mcp_oauth_grants", "mcp_oauth_tokens"):
        op.execute(f"UPDATE {table} "
                   "SET scopes = TRIM(REPLACE(' ' || scopes || ' ', ' hestia.receipts.write ', ' '))")
