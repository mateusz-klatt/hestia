"""Alarm push notification registrations.

Revision ID: 0045
Revises: 0044
"""
from alembic import op
import sqlalchemy as sa

revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None

_TABLE = "push_tokens"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("username", sa.String(), sa.ForeignKey("users.username", ondelete="CASCADE"), nullable=False),
        sa.Column("platform", sa.String(), nullable=False),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("token", sa.String(), nullable=False),
        sa.Column("env", sa.String(), nullable=True),
        sa.Column("device_install_id", sa.String(), nullable=False),
        sa.Column("last_seen_at", sa.Float(), nullable=False),
        sa.Column("revoked_at", sa.Float(), nullable=True),
        sa.CheckConstraint(
            "(platform = 'ios' AND provider = 'apns' AND env IS NOT NULL AND env IN ('sandbox', 'production')) "
            "OR (platform = 'android' AND provider = 'fcm' AND env IS NULL)",
            name="ck_push_tokens_platform_provider_env",
        ),
    )
    active = sa.text("revoked_at IS NULL")
    op.create_index("uq_push_tokens_active_token", _TABLE, ["provider", "token"], unique=True, sqlite_where=active)
    op.create_index("uq_push_tokens_active_install", _TABLE, ["username", "device_install_id", "provider"],
                    unique=True, sqlite_where=active)


def downgrade() -> None:
    op.drop_table(_TABLE)
