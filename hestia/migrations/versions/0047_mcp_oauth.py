"""Remote MCP connector: OAuth clients, pending requests, grants, codes and tokens.

Revision ID: 0047
Revises: 0046
"""
from alembic import op
import sqlalchemy as sa

revision = "0047"
down_revision = "0046"
branch_labels = None
depends_on = None

_CLIENTS = "mcp_oauth_clients"
_REQUESTS = "mcp_oauth_requests"
_GRANTS = "mcp_oauth_grants"
_CODES = "mcp_oauth_codes"
_TOKENS = "mcp_oauth_tokens"
_CLIENT_FK = "mcp_oauth_clients.client_id"
_GRANT_FK = "mcp_oauth_grants.id"


def upgrade() -> None:
    op.create_table(
        _CLIENTS,
        sa.Column("client_id", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("secret_hash", sa.String(), nullable=False),
        sa.Column("auth_method", sa.String(), nullable=False),
        sa.Column("redirect_uris", sa.String(), nullable=False),
        sa.Column("scopes", sa.String(), nullable=False),
        sa.Column("created_by", sa.String(), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("revoked_at", sa.Float(), nullable=True),
        sa.CheckConstraint(
            "auth_method IN ('client_secret_basic', 'client_secret_post')",
            name="ck_mcp_oauth_clients_auth_method",
        ),
    )
    op.create_table(
        _REQUESTS,
        sa.Column("id_hash", sa.String(), primary_key=True),
        sa.Column("client_id", sa.String(), sa.ForeignKey(_CLIENT_FK, ondelete="CASCADE"), nullable=False),
        sa.Column("redirect_uri", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=True),
        sa.Column("scopes", sa.String(), nullable=False),
        sa.Column("code_challenge", sa.String(), nullable=False),
        sa.Column("resource", sa.String(), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("expires_at", sa.Float(), nullable=False),
        sa.Column("decided_at", sa.Float(), nullable=True),
    )
    op.create_index("ix_mcp_oauth_requests_client_id", _REQUESTS, ["client_id"])
    op.create_table(
        _GRANTS,
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("client_id", sa.String(), sa.ForeignKey(_CLIENT_FK, ondelete="CASCADE"), nullable=False),
        sa.Column("username", sa.String(), sa.ForeignKey("users.username", ondelete="CASCADE"), nullable=False),
        sa.Column("scopes", sa.String(), nullable=False),
        sa.Column("resource", sa.String(), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("last_used_at", sa.Float(), nullable=True),
        sa.Column("revoked_at", sa.Float(), nullable=True),
        sa.Column("revoked_reason", sa.String(), nullable=True),
    )
    op.create_index("ix_mcp_oauth_grants_client_id", _GRANTS, ["client_id"])
    op.create_index("ix_mcp_oauth_grants_username", _GRANTS, ["username"])
    op.create_table(
        _CODES,
        sa.Column("code_hash", sa.String(), primary_key=True),
        sa.Column("grant_id", sa.String(), sa.ForeignKey(_GRANT_FK, ondelete="CASCADE"), nullable=False),
        sa.Column("redirect_uri", sa.String(), nullable=False),
        sa.Column("code_challenge", sa.String(), nullable=False),
        sa.Column("expires_at", sa.Float(), nullable=False),
        sa.Column("consumed_at", sa.Float(), nullable=True),
    )
    op.create_index("ix_mcp_oauth_codes_grant_id", _CODES, ["grant_id"])
    op.create_table(
        _TOKENS,
        sa.Column("token_hash", sa.String(), primary_key=True),
        sa.Column("grant_id", sa.String(), sa.ForeignKey(_GRANT_FK, ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("family_id", sa.String(), nullable=False),
        sa.Column("scopes", sa.String(), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("expires_at", sa.Float(), nullable=False),
        sa.Column("used_at", sa.Float(), nullable=True),
        sa.Column("replaced_by", sa.String(), nullable=True),
        sa.Column("revoked_at", sa.Float(), nullable=True),
        sa.CheckConstraint("kind IN ('access', 'refresh')", name="ck_mcp_oauth_tokens_kind"),
    )
    op.create_index("ix_mcp_oauth_tokens_grant_id", _TOKENS, ["grant_id"])


def downgrade() -> None:
    for table in (_TOKENS, _CODES, _GRANTS, _REQUESTS, _CLIENTS):
        op.drop_table(table)
