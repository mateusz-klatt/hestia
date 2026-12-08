"""Limit default presence reporting to household roles.

Revision ID: 0046
Revises: 0045
"""
from alembic import op

revision = "0046"
down_revision = "0045"
branch_labels = None
depends_on = None

_COMPAT_VIEWERS = (
    "SELECT username FROM users WHERE role = 'viewer' "
    "AND EXISTS (SELECT 1 FROM app_meta WHERE key = 'authz_policy_phase' AND value = 'catalog_compat')"
)


def upgrade() -> None:
    op.execute(f"DELETE FROM alarm_presence WHERE username IN ({_COMPAT_VIEWERS})")
    op.execute(
        "DELETE FROM permission_grants WHERE permission_id = 'presence.report' "
        f"AND target_owner IS NULL AND username IN ({_COMPAT_VIEWERS})"
    )


def downgrade() -> None:
    op.execute(
        "INSERT INTO permission_grants (username, permission_id, target_owner) "
        f"SELECT u.username, 'presence.report', NULL FROM ({_COMPAT_VIEWERS}) u "
        "WHERE NOT EXISTS (SELECT 1 FROM permission_grants g WHERE g.username = u.username "
        "AND g.permission_id = 'presence.report' AND g.target_owner IS NULL)"
    )
    # The issued scope records the device's opt-in. Restored enrollments need a fresh report.
    op.execute(
        "INSERT INTO alarm_presence (device_id, username) "
        "SELECT t.id, u.username FROM budget_receipt_device_tokens t "
        "JOIN users u ON u.username = COALESCE(t.actor, t.owner) "
        f"WHERE u.username IN ({_COMPAT_VIEWERS}) AND u.disabled = 0 "
        "AND t.revoked_at IS NULL AND min(t.expires_at, t.hard_expires_at) > unixepoch() "
        "AND CASE WHEN json_valid(t.issued_permissions) THEN json_type(t.issued_permissions) = 'array' "
        "AND EXISTS (SELECT 1 FROM json_each(t.issued_permissions) WHERE value = 'presence.report') "
        "ELSE 0 END "
        "ON CONFLICT(device_id) DO NOTHING"
    )
