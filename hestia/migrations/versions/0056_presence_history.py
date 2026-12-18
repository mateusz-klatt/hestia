"""Presence history, for the people who agreed to it (#543).

``alarm_presence_history_consents`` has a row for each person who accepted that a history is kept. Only they can add
it, and taking it back deletes their history. Nothing from before ``kept_since`` is added; it is null while the others
can't see the person, and then nothing is recorded. ``alarm_presence_spans`` says how long a phone's report counted: from
when hestia heard it until the next different report, the end of its freshness, or the end of the phone's enrollment.
Nothing is backfilled: the past wasn't recorded, and nobody has agreed yet.

Both go with the account, by the cascading foreign keys. The downgrade drops them.

Revision ID: 0056
Revises: 0055
"""
import sqlalchemy as sa
from alembic import op

revision = "0056"
down_revision = "0055"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "alarm_presence_history_consents",
        sa.Column("username", sa.String(), nullable=False),
        sa.Column("accepted_at", sa.Float(), nullable=False),
        sa.Column("kept_since", sa.Float(), nullable=True),
        sa.CheckConstraint("typeof(accepted_at) = 'real' AND accepted_at >= 0",
                           name="ck_alarm_presence_history_consents_accepted_at"),
        sa.CheckConstraint("kept_since IS NULL OR (typeof(kept_since) = 'real' AND kept_since >= 0)",
                           name="ck_alarm_presence_history_consents_kept_since"),
        sa.ForeignKeyConstraint(["username"], ["users.username"],
                                name="fk_alarm_presence_history_consents_username", ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("username"),
    )
    op.create_table(
        "alarm_presence_spans",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("username", sa.String(), nullable=False),
        sa.Column("device_id", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("started_at", sa.Float(), nullable=False),
        sa.Column("ended_at", sa.Float(), nullable=False),
        sa.CheckConstraint("state IN ('home', 'away')", name="ck_alarm_presence_spans_state"),
        sa.CheckConstraint(
            "typeof(started_at) = 'real' AND typeof(ended_at) = 'real' AND started_at >= 0 AND ended_at >= started_at",
            name="ck_alarm_presence_spans_times",
        ),
        sa.ForeignKeyConstraint(["username"], ["alarm_presence_history_consents.username"],
                                name="fk_alarm_presence_spans_username", ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_alarm_presence_spans_username_ended_at", "alarm_presence_spans", ["username", "ended_at"])
    op.create_index("ix_alarm_presence_spans_device_id_ended_at", "alarm_presence_spans", ["device_id", "ended_at"])


def downgrade() -> None:
    op.drop_table("alarm_presence_spans")
    op.drop_table("alarm_presence_history_consents")
