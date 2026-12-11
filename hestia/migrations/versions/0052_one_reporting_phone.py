"""One reporting phone per person (#476).

Adds ``budget_receipt_device_tokens.presence_replaced_at`` and makes ``ix_alarm_presence_username``
unique. A person enrolled with several phones keeps the one the quorum would have heard: a live phone
that has not gone silent, else one that has not gone silent, else any; then the one active last (its last
report, or its issuance), then the lowest id. So a person in the quorum stays in it, and their kept phone
only ever reports what one of their phones did. The others, and any other credential of a kept person that
still holds presence.report, lose presence.report as if a newer phone had replaced them; one left with no
other permission is revoked.

The downgrade drops the column and restores the plain index. Replaced phones stay narrowed.

Revision ID: 0052
Revises: 0051
"""
import json
import time

from alembic import op

revision = "0052"
down_revision = "0051"
branch_labels = None
depends_on = None

_REPORT = "presence.report"
_DEFAULT_SILENT_S = 604800  # alarm_settings.silent_device_threshold_s before any setting is stored


def _narrow(bind, device_id, now):
    row = bind.exec_driver_sql(
        "SELECT issued_permissions FROM budget_receipt_device_tokens WHERE id = ?", (device_id,)).one_or_none()
    if row is not None:
        try:
            issued = json.loads(row[0]) if row[0] is not None else []
        except ValueError:
            issued = []
        remaining = sorted(value for value in issued if value != _REPORT) if isinstance(issued, list) else []
        bind.exec_driver_sql(
            "UPDATE budget_receipt_device_tokens SET issued_permissions = ?, presence_replaced_at = ?, "
            "revoked_at = CASE WHEN ? = '[]' THEN coalesce(revoked_at, ?) ELSE revoked_at END WHERE id = ?",
            (json.dumps(remaining), now, json.dumps(remaining), now, device_id))
    bind.exec_driver_sql("DELETE FROM alarm_presence WHERE device_id = ?", (device_id,))


def upgrade() -> None:
    op.execute("ALTER TABLE budget_receipt_device_tokens ADD COLUMN presence_replaced_at FLOAT")
    bind = op.get_bind()
    now = time.time()
    silent_s = bind.exec_driver_sql(
        "SELECT coalesce((SELECT silent_device_threshold_s FROM alarm_settings), ?)", (_DEFAULT_SILENT_S,)).scalar()
    ranked = bind.exec_driver_sql(
        "SELECT p.device_id, p.username, row_number() OVER (PARTITION BY p.username ORDER BY "
        "(t.id IS NULL OR t.revoked_at IS NOT NULL), "  # withdrawn, so out of the quorum already
        "(? - coalesce(p.reported_at, t.created_at) >= ?), "  # silent
        "NOT (t.expires_at > ? AND t.hard_expires_at > ?), "  # expired
        "coalesce(p.reported_at, t.created_at) DESC, p.device_id) AS position "
        "FROM alarm_presence AS p LEFT JOIN budget_receipt_device_tokens AS t ON t.id = p.device_id "
        "ORDER BY p.device_id", (now, silent_s, now, now)).all()
    for device_id, _username, position in ranked:
        if position > 1:
            _narrow(bind, device_id, now)
    kept = {device_id: username for device_id, username, position in ranked if position == 1}
    for device_id, username in sorted(kept.items()):
        others = bind.exec_driver_sql(
            "SELECT id FROM budget_receipt_device_tokens WHERE coalesce(actor, owner) = ? AND id != ? "
            "AND revoked_at IS NULL AND issued_permissions LIKE '%\"presence.report\"%' ORDER BY id",
            (username, device_id)).scalars().all()
        for other in others:
            _narrow(bind, other, now)
    op.drop_index("ix_alarm_presence_username", table_name="alarm_presence")
    op.create_index("ix_alarm_presence_username", "alarm_presence", ["username"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_alarm_presence_username", table_name="alarm_presence")
    op.create_index("ix_alarm_presence_username", "alarm_presence", ["username"])
    op.execute("ALTER TABLE budget_receipt_device_tokens DROP COLUMN presence_replaced_at")
