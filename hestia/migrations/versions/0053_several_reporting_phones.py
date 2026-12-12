"""Several reporting phones per person again (#476 lifted).

The owner carries one of two phones at a time, so the person is away as soon as any of their phones is.
``ix_alarm_presence_username`` is a plain index again. Phones that 0052 narrowed stay narrowed: one gets
presence.report back only by a fresh presence opt-in, as a new device. ``presence_replaced_at`` stays, so such a
phone is still told ``alarm_presence_replaced``.

Revision ID: 0053
Revises: 0052
"""
from alembic import op

revision = "0053"
down_revision = "0052"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("ix_alarm_presence_username", table_name="alarm_presence")
    op.create_index("ix_alarm_presence_username", "alarm_presence", ["username"])


def downgrade() -> None:
    """Back to one enrollment per person, keeping the one 0052 would keep."""
    from importlib import import_module

    import_module("hestia.migrations.versions.0052_one_reporting_phone").upgrade_enrollments(op.get_bind())
    op.drop_index("ix_alarm_presence_username", table_name="alarm_presence")
    op.create_index("ix_alarm_presence_username", "alarm_presence", ["username"], unique=True)
