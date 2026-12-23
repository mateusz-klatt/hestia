"""MCP connector clients that belong to one household member (#557).

``owner`` is the member who registered the client and the only person who can use it. NULL means everybody, as
before: every client that exists already and every one that an administrator registers.

A downgrade first revokes the clients that have an owner, with their grants and tokens. Without the column they
would be open to everybody.

Revision ID: 0063
Revises: 0062
"""
from alembic import op

revision = "0063"
down_revision = "0062"
branch_labels = None
depends_on = None

_REVOKED_NOW = "revoked_at = CAST(strftime('%s', 'now') AS REAL)"
_OWNED = "SELECT client_id FROM mcp_oauth_clients WHERE owner IS NOT NULL"


def upgrade() -> None:
    op.execute("ALTER TABLE mcp_oauth_clients ADD COLUMN owner VARCHAR "
               "REFERENCES users(username) ON DELETE CASCADE")


def downgrade() -> None:
    op.execute(f"UPDATE mcp_oauth_tokens SET {_REVOKED_NOW} WHERE revoked_at IS NULL AND grant_id IN "
               f"(SELECT id FROM mcp_oauth_grants WHERE client_id IN ({_OWNED}))")
    op.execute(f"UPDATE mcp_oauth_grants SET {_REVOKED_NOW}, revoked_reason = 'client_revoked' "
               f"WHERE revoked_at IS NULL AND client_id IN ({_OWNED})")
    op.execute(f"UPDATE mcp_oauth_clients SET {_REVOKED_NOW} WHERE revoked_at IS NULL AND owner IS NOT NULL")
    op.execute("ALTER TABLE mcp_oauth_clients DROP COLUMN owner")
