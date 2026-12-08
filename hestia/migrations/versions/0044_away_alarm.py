"""Away-alarm presence, mode, settings, and events.

Revision ID: 0044
Revises: 0043
"""
from alembic import op
import sqlalchemy as sa

revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None

_PRESENCE = "alarm_presence"
_MODE = "alarm_mode"
_SETTINGS = "alarm_settings"
_EVENTS = "alarm_events"


def upgrade() -> None:
    op.create_table(
        _PRESENCE,
        sa.Column("device_id", sa.String(), nullable=False),
        sa.Column("username", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=True),
        sa.Column("reported_at", sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint("device_id"),
        sa.ForeignKeyConstraint(["username"], ["users.username"], name="fk_alarm_presence_username"),
        sa.CheckConstraint(
            "typeof(device_id) = 'text' AND length(device_id) BETWEEN 1 AND 128 "
            "AND instr(device_id, char(0)) = 0",
            name="ck_alarm_presence_device_id",
        ),
        sa.CheckConstraint(
            "typeof(username) = 'text' AND length(username) > 0 AND instr(username, char(0)) = 0",
            name="ck_alarm_presence_username",
        ),
        sa.CheckConstraint(
            "state IS NULL OR state IN ('home', 'away')",
            name="ck_alarm_presence_state",
        ),
        sa.CheckConstraint(
            "reported_at IS NULL OR (typeof(reported_at) = 'real' AND reported_at >= 0)",
            name="ck_alarm_presence_reported_at",
        ),
    )
    op.create_index("ix_alarm_presence_username", _PRESENCE, ["username"])
    op.create_table(
        _MODE,
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("mode", sa.String(), nullable=False, server_default=sa.text("'auto'")),
        sa.Column("set_by", sa.String(), nullable=True),
        sa.Column("set_at", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("id = 1", name="ck_alarm_mode_singleton"),
        sa.CheckConstraint("mode IN ('auto', 'armed', 'disarmed')", name="ck_alarm_mode_mode"),
        sa.CheckConstraint(
            "set_by IS NULL OR (typeof(set_by) = 'text' AND length(set_by) > 0 "
            "AND instr(set_by, char(0)) = 0)",
            name="ck_alarm_mode_set_by",
        ),
        sa.CheckConstraint("typeof(set_at) = 'real' AND set_at >= 0", name="ck_alarm_mode_set_at"),
    )
    op.create_table(
        _SETTINGS,
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("entry_delay_s", sa.Integer(), nullable=False, server_default=sa.text("30")),
        sa.Column("quiet_start", sa.Integer(), nullable=False, server_default=sa.text("1380")),
        sa.Column("quiet_end", sa.Integer(), nullable=False, server_default=sa.text("360")),
        sa.Column("presence_stale_s", sa.Integer(), nullable=False, server_default=sa.text("86400")),
        sa.Column("enabled_sensors", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("id = 1", name="ck_alarm_settings_singleton"),
        sa.CheckConstraint(
            "typeof(entry_delay_s) = 'integer' AND entry_delay_s >= 0 AND entry_delay_s <= 600",
            name="ck_alarm_settings_entry_delay",
        ),
        sa.CheckConstraint(
            "typeof(quiet_start) = 'integer' AND quiet_start >= 0 AND quiet_start <= 1439",
            name="ck_alarm_settings_quiet_start",
        ),
        sa.CheckConstraint(
            "typeof(quiet_end) = 'integer' AND quiet_end >= 0 AND quiet_end <= 1439",
            name="ck_alarm_settings_quiet_end",
        ),
        sa.CheckConstraint(
            "typeof(presence_stale_s) = 'integer' AND presence_stale_s >= 60 "
            "AND presence_stale_s <= 604800",
            name="ck_alarm_settings_stale",
        ),
        sa.CheckConstraint(
            "enabled_sensors IS NULL OR (typeof(enabled_sensors) = 'text' "
            "AND instr(enabled_sensors, char(0)) = 0)",
            name="ck_alarm_settings_sensors",
        ),
    )
    op.create_table(
        _EVENTS,
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("node", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("occurred_at", sa.Float(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("acked_by", sa.String(), nullable=True),
        sa.Column("acked_at", sa.Float(), nullable=True),
        sa.Column("fire_at", sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "typeof(id) = 'text' AND length(id) BETWEEN 1 AND 64 AND instr(id, char(0)) = 0",
            name="ck_alarm_events_id",
        ),
        sa.CheckConstraint("typeof(node) = 'integer' AND node >= 0 AND node <= 255", name="ck_alarm_events_node"),
        sa.CheckConstraint("kind IN ('door', 'motion')", name="ck_alarm_events_kind"),
        sa.CheckConstraint(
            "typeof(occurred_at) = 'real' AND occurred_at >= 0",
            name="ck_alarm_events_occurred_at",
        ),
        sa.CheckConstraint("state IN ('pending', 'fired', 'cancelled')", name="ck_alarm_events_state"),
        sa.CheckConstraint(
            "acked_by IS NULL OR (typeof(acked_by) = 'text' AND length(acked_by) > 0 "
            "AND instr(acked_by, char(0)) = 0)",
            name="ck_alarm_events_acked_by",
        ),
        sa.CheckConstraint(
            "acked_at IS NULL OR (typeof(acked_at) = 'real' AND acked_at >= 0)",
            name="ck_alarm_events_acked_at",
        ),
        sa.CheckConstraint(
            "fire_at IS NULL OR (typeof(fire_at) = 'real' AND fire_at >= 0)",
            name="ck_alarm_events_fire_at",
        ),
    )
    op.create_index("ix_alarm_events_occurred_at", _EVENTS, ["occurred_at"])
    op.execute("INSERT INTO alarm_mode (id, mode, set_by, set_at) VALUES (1, 'auto', NULL, 0)")
    op.execute(
        "INSERT INTO alarm_settings (id, entry_delay_s, quiet_start, quiet_end, presence_stale_s, "
        "enabled_sensors) VALUES (1, 30, 1380, 360, 86400, NULL)"
    )
    op.execute(
        "INSERT INTO permission_grants (username, permission_id, target_owner) "
        "SELECT u.username, p.permission_id, NULL FROM users u "
        "JOIN (SELECT 'alarm.view' AS permission_id UNION ALL SELECT 'alarm.control') p "
        "WHERE u.role = 'admin' "
        "AND EXISTS (SELECT 1 FROM app_meta WHERE key = 'authz_policy_phase' "
        "AND value = 'catalog_compat') "
        "AND NOT EXISTS ("
        "SELECT 1 FROM permission_grants g WHERE g.username = u.username "
        "AND g.permission_id = p.permission_id AND g.target_owner IS NULL)"
    )
    op.execute(
        "INSERT INTO permission_grants (username, permission_id, target_owner) "
        "SELECT u.username, 'presence.report', NULL FROM users u "
        "WHERE EXISTS (SELECT 1 FROM app_meta WHERE key = 'authz_policy_phase' "
        "AND value = 'catalog_compat') "
        "AND NOT EXISTS ("
        "SELECT 1 FROM permission_grants g WHERE g.username = u.username "
        "AND g.permission_id = 'presence.report' AND g.target_owner IS NULL)"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE budget_receipt_device_tokens AS token SET issued_permissions = ("
        "SELECT json_group_array(json(token.issued_permissions -> scope.fullkey)) "
        "FROM json_each(token.issued_permissions) AS scope "
        "WHERE scope.type != 'text' OR scope.value != 'presence.report') "
        "WHERE CASE WHEN json_valid(token.issued_permissions) THEN "
        "json_type(token.issued_permissions) = 'array' AND EXISTS ("
        "SELECT 1 FROM json_each(token.issued_permissions) WHERE value = 'presence.report') "
        "ELSE 0 END"
    )
    op.execute(
        "DELETE FROM permission_grants WHERE permission_id IN "
        "('alarm.view', 'alarm.control', 'presence.report')"
    )
    op.drop_index("ix_alarm_events_occurred_at", table_name=_EVENTS)
    op.drop_table(_EVENTS)
    op.drop_table(_SETTINGS)
    op.drop_table(_MODE)
    op.drop_index("ix_alarm_presence_username", table_name=_PRESENCE)
    op.drop_table(_PRESENCE)
