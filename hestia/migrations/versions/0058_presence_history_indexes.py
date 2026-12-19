"""Index ``alarm_presence_spans`` by ``ended_at`` and ``started_at`` (#543).

Reconciliation queries open spans (``ended_at > now``) and retention pruning
(``ended_at < oldest`` and ``started_at < oldest - trim``) inside ``BEGIN IMMEDIATE``.
Adding single-column indexes keeps those lookups O(log N) instead of full-table scans.

Revision ID: 0058
Revises: 0057
"""
from alembic import op

revision = "0058"
down_revision = "0057"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_alarm_presence_spans_ended_at", "alarm_presence_spans", ["ended_at"])
    op.create_index("ix_alarm_presence_spans_started_at", "alarm_presence_spans", ["started_at"])


def downgrade() -> None:
    op.drop_index("ix_alarm_presence_spans_started_at", table_name="alarm_presence_spans")
    op.drop_index("ix_alarm_presence_spans_ended_at", table_name="alarm_presence_spans")
