"""Add the session-revocation deny-list keyed by the v2 envelope ``jti``.

Revision ID: 0042
Revises: 0041
"""
from alembic import op
import sqlalchemy as sa

revision = "0042"
down_revision = "0041"
branch_labels = None
depends_on = None

_TABLE = "auth_session_revocations"
_EXPIRY_INDEX = "ix_auth_session_revocations_expires_at"


def upgrade() -> None:
    # ``username`` deliberately has no FK to ``users``: a row describes a revoked token, and
    # neither logout nor a user sync that deletes accounts may fail on it.
    op.create_table(
        _TABLE,
        sa.Column("jti", sa.String(), primary_key=True),
        sa.Column("username", sa.String(), nullable=False),
        sa.Column("expires_at", sa.Integer(), nullable=False),
        sa.Column("revoked_at", sa.Float(), nullable=False),
        sa.CheckConstraint("typeof(jti) = 'text' AND length(jti) = 22 AND instr(jti, char(0)) = 0 AND jti NOT GLOB '*[^A-Za-z0-9_-]*'",
                           name="ck_auth_session_revocations_jti"),
        sa.CheckConstraint("typeof(username) = 'text' AND length(username) > 0 AND instr(username, char(0)) = 0",
                           name="ck_auth_session_revocations_username"),
        sa.CheckConstraint("typeof(expires_at) = 'integer' AND expires_at > 0",
                           name="ck_auth_session_revocations_expires_at"),
        sa.CheckConstraint("typeof(revoked_at) = 'real' AND revoked_at >= 0 AND revoked_at < 9e999",
                           name="ck_auth_session_revocations_revoked_at"),
    )
    op.create_index(_EXPIRY_INDEX, _TABLE, ["expires_at"])


def downgrade() -> None:
    op.drop_index(_EXPIRY_INDEX, table_name=_TABLE)
    op.drop_table(_TABLE)
