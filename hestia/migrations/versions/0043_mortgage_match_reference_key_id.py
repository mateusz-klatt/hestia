"""Record the rule key id of owner-keyed mortgage match references (#373).

NULL marks references stored before #373 as unsalted SHA-256 digests. The app keys them with the
rule key, which Alembic does not have, so this migration only adds the column and its check.

SQLite ADD COLUMN and DROP COLUMN edit the stored CREATE TABLE text in place. A batch rebuild
would rewrite the whole table definition, so a downgrade would not restore the 0042 schema text.

Revision ID: 0043
Revises: 0042
"""
from alembic import op

revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE budget_mortgage_schedules ADD COLUMN match_references_key_id VARCHAR(16) "
        "CONSTRAINT ck_budget_mortgage_schedules_match_references_key_id CHECK ("
        "match_references_key_id IS NULL OR (typeof(match_references_key_id) = 'text' "
        "AND length(match_references_key_id) = 16 AND match_references_key_id NOT GLOB '*[^0-9a-f]*'))"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE budget_mortgage_schedules DROP COLUMN match_references_key_id")
