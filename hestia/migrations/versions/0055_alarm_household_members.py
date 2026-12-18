"""Members whose presence has counted for the alarm's Auto mode (#525).

Adds ``alarm_household_members``. Auto waits for a member who has a row here and is no longer counted, so
everybody who may have dropped out before the upgrade gets one: a member enrolled now, one with a device
credential that was issued presence.report, and one named by an ``alarm_device_unenrolled`` audit entry. Only
members eligible for the household at the upgrade are added. Nobody is seeded as held or left out.

The upgrade doesn't assume that Auto has had the alarm armed; the running service remembers that from its first
evaluation on. The downgrade drops the table, with the managers' confirmations, that memory, and the state of the
notices about members who aren't counted and about stale reports.

Revision ID: 0055
Revises: 0054
"""
import sqlalchemy as sa
from alembic import op

revision = "0055"
down_revision = "0054"
branch_labels = None
depends_on = None

# The household rule of the running version at this revision: the role counts outside the custom policy phase,
# the grant outside the legacy one.
_SEED = """
INSERT INTO alarm_household_members (username)
SELECT u.username FROM users AS u, (
    SELECT coalesce((SELECT value FROM app_meta WHERE key = 'authz_policy_phase'), 'legacy') AS phase
) AS policy
WHERE u.disabled = 0
AND (policy.phase = 'catalog_custom' OR u.role IN ('admin', 'operator'))
AND (policy.phase = 'legacy' OR EXISTS (
    SELECT 1 FROM permission_grants AS g
    WHERE g.username = u.username AND g.permission_id = 'presence.report' AND g.target_owner IS NULL))
AND (
    EXISTS (SELECT 1 FROM alarm_presence AS p WHERE p.username = u.username)
    OR EXISTS (
        SELECT 1 FROM budget_receipt_device_tokens AS t
        WHERE coalesce(t.actor, t.owner) = u.username
        AND (t.presence_replaced_at IS NOT NULL OR t.issued_permissions LIKE '%"presence.report"%'))
    OR EXISTS (
        SELECT 1 FROM audit AS a WHERE a.action = 'alarm_device_unenrolled' AND a.detail = u.username)
)
"""


def upgrade() -> None:
    op.create_table(
        "alarm_household_members",
        sa.Column("username", sa.String(), nullable=False),
        sa.Column("held", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column("left_out_by", sa.String(), nullable=True),
        sa.Column("left_out_at", sa.Float(), nullable=True),
        sa.CheckConstraint("held IN (0, 1)", name="ck_alarm_household_members_held"),
        sa.CheckConstraint(
            "(left_out_by IS NULL AND left_out_at IS NULL) OR (held = 0 "
            "AND typeof(left_out_by) = 'text' AND length(left_out_by) > 0 AND instr(left_out_by, char(0)) = 0 "
            "AND typeof(left_out_at) = 'real' AND left_out_at >= 0)",
            name="ck_alarm_household_members_left_out",
        ),
        sa.ForeignKeyConstraint(["username"], ["users.username"], name="fk_alarm_household_members_username"),
        sa.PrimaryKeyConstraint("username"),
    )
    op.execute(_SEED)


def downgrade() -> None:
    op.execute("""
        DELETE FROM app_meta WHERE key IN (
            'alarm_auto_was_armed', 'alarm_uncounted_noted', 'alarm_auto_blocked_noted', 'alarm_auto_stale_noted',
            'alarm_notice:member_missing', 'alarm_notice:auto_blocked', 'alarm_notice:auto_stale')
    """)
    op.drop_table("alarm_household_members")
