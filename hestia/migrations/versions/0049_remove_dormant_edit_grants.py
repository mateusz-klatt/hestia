"""Remove dormant foreign ``budget.edit`` grants before that permission becomes delegable (#432).

Until contract 0.95.0 ``budget.edit`` was self-only: the grant editor refused a row on someone else's
ledger and authorization ignored it. Such a row would gain effect on upgrade without anyone having
granted it, so it is deleted. Every self-grant stays.

Downgrade is a no-op: the deleted rows had no effect, and recreating a grant would invent access.

Revision ID: 0049
Revises: 0048
"""
from alembic import op

revision = "0049"
down_revision = "0048"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "DELETE FROM permission_grants WHERE permission_id = 'budget.edit' "
        "AND target_owner IS NOT NULL AND target_owner <> username"
    )


def downgrade() -> None:
    """Nothing to restore: see the module docstring."""
