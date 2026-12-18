"""Members whose presence has counted for the alarm's Auto mode (#525).

Adds ``alarm_household_members``. Auto waits for a member who has a row here and is no longer counted, so
everybody who may have dropped out before the upgrade gets one: a member enrolled now, one with a device
credential that was issued presence.report, and one named by an ``alarm_device_unenrolled`` audit entry. All are
seeded undecided (``held`` is null), and nobody as left out. No arming is remembered yet, so the first evaluation makes
everybody missing who isn't counted. Accounts that aren't eligible for the household are seeded too: their rows are
ignored until they are eligible, as after a later loss of eligibility. A row goes only with the account, by the
cascading foreign key.

Only accounts that exist at the upgrade get a row. ``users`` has no creation time; the audit log's ``user_add`` entry
is the only record of it, so an entry about a phone from before the newest ``user_add`` for that name belongs to an
earlier account and is ignored. That record can be missing (pruned, not written, or the account wasn't added in the
app). Then a new account that reuses an old name may start as missing, and a manager can leave the person out.

The seed was 0 (missing) at first. The service then cleared that for everybody who was counted; since #544 it keeps it
until a phone of theirs reports. After an upgrade straight to that version while everyone is away, losing a phone
before its next report could have switched the alarm off. A database upgraded with the old seed needs no repair if the
older service has evaluated it since.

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

_SEED = """
INSERT INTO alarm_household_members (username, held)
SELECT u.username, NULL FROM users AS u
WHERE EXISTS (SELECT 1 FROM alarm_presence AS p WHERE p.username = u.username)
OR EXISTS (
    SELECT 1 FROM budget_receipt_device_tokens AS t
    WHERE coalesce(t.actor, t.owner) = u.username
    AND (t.presence_replaced_at IS NOT NULL OR t.issued_permissions LIKE '%"presence.report"%'))
OR EXISTS (
    SELECT 1 FROM audit AS a WHERE a.action = 'alarm_device_unenrolled' AND a.detail = u.username
    AND NOT EXISTS (
        SELECT 1 FROM audit AS created WHERE created.action = 'user_add' AND created.target = u.username
        AND created.detail LIKE 'role=%' AND created.id > a.id))
"""


def upgrade() -> None:
    op.create_table(
        "alarm_household_members",
        sa.Column("username", sa.String(), nullable=False),
        sa.Column("held", sa.Boolean(), nullable=True),
        sa.Column("left_out_by", sa.String(), nullable=True),
        sa.Column("left_out_at", sa.Float(), nullable=True),
        sa.CheckConstraint("held IN (0, 1)", name="ck_alarm_household_members_held"),
        sa.CheckConstraint(
            "(left_out_by IS NULL AND left_out_at IS NULL) OR (held IS NOT NULL "
            "AND typeof(left_out_by) = 'text' AND length(left_out_by) > 0 AND instr(left_out_by, char(0)) = 0 "
            "AND typeof(left_out_at) = 'real' AND left_out_at >= 0)",
            name="ck_alarm_household_members_left_out",
        ),
        sa.ForeignKeyConstraint(["username"], ["users.username"], name="fk_alarm_household_members_username",
                                ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("username"),
    )
    op.execute(_SEED)


def downgrade() -> None:
    op.execute("""
        DELETE FROM app_meta WHERE key IN (
            'alarm_auto_was_armed', 'alarm_uncounted_noted', 'alarm_auto_blocked_noted', 'alarm_auto_stale_noted',
            'alarm_notice:member_missing', 'alarm_notice:auto_blocked', 'alarm_notice:auto_stale',
            'alarm_notice_progress:auto_idle', 'alarm_notice_progress:member_missing',
            'alarm_notice_progress:auto_blocked', 'alarm_notice_progress:auto_stale')
    """)
    op.drop_table("alarm_household_members")
