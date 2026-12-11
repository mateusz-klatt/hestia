"""One reporting phone per person (#476).

Adds ``budget_receipt_device_tokens.presence_replaced_at`` and makes ``ix_alarm_presence_username``
unique. A person enrolled with several phones keeps a live one that holds presence.report, the one
active last (its last report, or its issuance if it never reported), then the lowest id. The others lose
presence.report as if a newer phone had replaced them, and one left with no other permission is revoked.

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
    extra = bind.exec_driver_sql(
        "SELECT device_id FROM (SELECT p.device_id, row_number() OVER (PARTITION BY p.username ORDER BY "
        "(t.revoked_at IS NULL AND t.expires_at > ? AND t.hard_expires_at > ? "
        "AND t.issued_permissions LIKE '%\"presence.report\"%') IS NOT 1, "
        "max(coalesce(p.reported_at, 0), coalesce(t.created_at, 0)) DESC, p.device_id) AS position "
        "FROM alarm_presence AS p LEFT JOIN budget_receipt_device_tokens AS t ON t.id = p.device_id) "
        "WHERE position > 1 ORDER BY device_id", (now, now)).scalars().all()
    for device_id in extra:
        _narrow(bind, device_id, now)
    op.drop_index("ix_alarm_presence_username", table_name="alarm_presence")
    op.create_index("ix_alarm_presence_username", "alarm_presence", ["username"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_alarm_presence_username", table_name="alarm_presence")
    op.create_index("ix_alarm_presence_username", "alarm_presence", ["username"])
    op.execute("ALTER TABLE budget_receipt_device_tokens DROP COLUMN presence_replaced_at")
