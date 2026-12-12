"""One reporting phone per person (#476).

Adds ``budget_receipt_device_tokens.presence_replaced_at`` and makes ``ix_alarm_presence_username``
unique. A person enrolled with several phones keeps a phone that can still report: an unrevoked one,
live before expired, then one that has not gone silent, then the one active last (its last report, or its
issuance), then the lowest id. If the quorum heard the person only through expired phones that have not
gone silent, the kept phone takes over their latest activity, and home if one of them reported it: the
person stays in the quorum as long as before, and never reads as away (an expired away never counted). The
others, and any other credential of a kept person that still holds presence.report, lose presence.report
as if a newer phone had replaced them; one left with no other permission is revoked.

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


def _keep(rows, now, silent_s):
    """The enrollment a person keeps, the others, and the (state, reported_at) it carries over, if any.

    A row is (device_id, state, reported_at, unrevoked, token created_at, live).
    """
    def activity(row):
        return row[2] if row[2] is not None else (row[4] or 0.0)

    def silent(row):
        return now - activity(row) >= silent_s

    ranked = sorted(rows, key=lambda row: (not row[3], not row[5], silent(row), -activity(row), row[0]))
    heard = [row for row in ranked if row[3] and not silent(row)]
    # A live phone the quorum heard speaks for the person, and it is the one kept. Otherwise expired ones that
    # have not gone silent kept the person in the quorum, as home if one reported it, else as unknown.
    carried = None
    if heard and not any(row[5] for row in heard):
        state = "home" if any(row[1] == "home" for row in heard) else None
        carried = (state, max(activity(row) for row in heard))
    return ranked[0], ranked[1:], carried


def upgrade() -> None:
    op.execute("ALTER TABLE budget_receipt_device_tokens ADD COLUMN presence_replaced_at FLOAT")
    upgrade_enrollments(op.get_bind())
    op.drop_index("ix_alarm_presence_username", table_name="alarm_presence")
    op.create_index("ix_alarm_presence_username", "alarm_presence", ["username"], unique=True)


def upgrade_enrollments(bind) -> None:
    """Keep one enrollment per person; 0053's downgrade does this again."""
    now = time.time()
    silent_s = bind.exec_driver_sql(
        "SELECT coalesce((SELECT silent_device_threshold_s FROM alarm_settings), ?)", (_DEFAULT_SILENT_S,)).scalar()
    people = {}
    for username, *row in bind.exec_driver_sql(
        "SELECT p.username, p.device_id, p.state, p.reported_at, t.id IS NOT NULL AND t.revoked_at IS NULL, "
        "t.created_at, coalesce(t.expires_at > ? AND t.hard_expires_at > ?, 0) "
        "FROM alarm_presence AS p LEFT JOIN budget_receipt_device_tokens AS t ON t.id = p.device_id",
        (now, now),
    ):
        people.setdefault(username, []).append(tuple(row))
    for username, rows in sorted(people.items()):
        kept, replaced, carried = _keep(rows, now, silent_s)
        for row in replaced:
            _narrow(bind, row[0], now)
        if carried is not None:
            bind.exec_driver_sql("UPDATE alarm_presence SET state = ?, reported_at = ? WHERE device_id = ?",
                                 (*carried, kept[0]))
        others = bind.exec_driver_sql(
            "SELECT id FROM budget_receipt_device_tokens WHERE coalesce(actor, owner) = ? AND id != ? "
            "AND revoked_at IS NULL AND issued_permissions LIKE '%\"presence.report\"%' ORDER BY id",
            (username, kept[0])).scalars().all()
        for other in others:
            _narrow(bind, other, now)


def downgrade() -> None:
    op.drop_index("ix_alarm_presence_username", table_name="alarm_presence")
    op.create_index("ix_alarm_presence_username", "alarm_presence", ["username"])
    op.execute("ALTER TABLE budget_receipt_device_tokens DROP COLUMN presence_replaced_at")
