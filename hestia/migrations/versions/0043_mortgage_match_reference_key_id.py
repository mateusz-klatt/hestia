"""Record the rule key id of owner-keyed mortgage match references (#373).

NULL marks references stored before #373 as unsalted SHA-256 digests. The app keys them with the
rule key, which Alembic does not have, so this migration only adds the column and its check.

Revision ID: 0043
Revises: 0042
"""
from alembic import op
import sqlalchemy as sa

revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None

_TABLE = "budget_mortgage_schedules"
_COLUMN = "match_references_key_id"
_CHECK = "ck_budget_mortgage_schedules_match_references_key_id"
_CHECK_SQL = (
    "match_references_key_id IS NULL OR (typeof(match_references_key_id) = 'text' "
    "AND length(match_references_key_id) = 16 AND match_references_key_id NOT GLOB '*[^0-9a-f]*')"
)


def _drop_leftover_batch_table() -> None:
    temp_name = ("_alembic_tmp_%s" % _TABLE)[:50]
    op.execute(f'DROP TABLE IF EXISTS "{temp_name}"')


def upgrade() -> None:
    _drop_leftover_batch_table()
    with op.batch_alter_table(_TABLE) as batch:
        batch.add_column(sa.Column(_COLUMN, sa.String(16), nullable=True))
        batch.create_check_constraint(_CHECK, _CHECK_SQL)


def downgrade() -> None:
    _drop_leftover_batch_table()
    with op.batch_alter_table(_TABLE) as batch:
        batch.drop_constraint(_CHECK, type_="check")
        batch.drop_column(_COLUMN)
