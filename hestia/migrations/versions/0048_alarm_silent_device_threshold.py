"""Configurable silent-device threshold for the away-alarm presence quorum.

Adds ``alarm_settings.silent_device_threshold_s`` (default seven days, bounded to 1–90 days). It
replaces the hard-coded seven-day cutoff after which a silent enrolled device leaves the quorum.

SQLite ADD COLUMN and DROP COLUMN edit the stored CREATE TABLE text in place, so a downgrade
restores the 0047 schema text exactly.

Revision ID: 0048
Revises: 0047
"""
from alembic import op

revision = "0048"
down_revision = "0047"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE alarm_settings ADD COLUMN silent_device_threshold_s INTEGER DEFAULT 604800 NOT NULL "
        "CONSTRAINT ck_alarm_settings_silent_device_threshold CHECK ("
        "typeof(silent_device_threshold_s) = 'integer' AND silent_device_threshold_s >= 86400 "
        "AND silent_device_threshold_s <= 7776000)"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE alarm_settings DROP COLUMN silent_device_threshold_s")
