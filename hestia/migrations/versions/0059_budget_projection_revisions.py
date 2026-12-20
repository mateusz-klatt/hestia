"""Track committed changes to the inputs of the budget analytics projection (#579).

Revision ID: 0059
Revises: 0058
"""

from alembic import op
import sqlalchemy as sa

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None

_REVISIONS = "budget_projection_revisions"
_USER_TRIGGER = "trg_budget_projection_user_insert"
_DIRECT_OWNER = "SELECT {row}.owner"
_ACCOUNT_OWNER = "SELECT owner FROM budget_accounts WHERE id = {row}.account_id"
_CONNECTED_OWNERS = "SELECT owner FROM budget_accounts WHERE connection_id = {row}.id"
_SOURCES = {
    "budget_accounts": _DIRECT_OWNER,
    "budget_connections": f"{_DIRECT_OWNER} UNION ALL {_CONNECTED_OWNERS}",
    "budget_transactions": _ACCOUNT_OWNER + " AND (enabled OR {row}.uncertain)",
    "budget_transaction_metadata": _ACCOUNT_OWNER,
    "budget_annotations": _ACCOUNT_OWNER,
    "budget_account_identity": _ACCOUNT_OWNER,
    "budget_categories": _DIRECT_OWNER,
    "budget_rules": _DIRECT_OWNER,
    "budget_transfer_decisions": _DIRECT_OWNER,
    "budget_unresolved": _ACCOUNT_OWNER,
    "budget_import_batches": _ACCOUNT_OWNER,
    "budget_import_unresolved": (
        "SELECT a.owner FROM budget_import_batches b JOIN budget_accounts a ON a.id = b.account_id "
        "WHERE b.id = {row}.batch_id"
    ),
}
_OPERATIONS = {"INSERT": ("NEW",), "UPDATE": ("OLD", "NEW"), "DELETE": ("OLD",)}
# A REPLACE can remove a row without firing its DELETE trigger. Capture the old
# owner before an insert can displace an input owned by someone else, or remove
# the uncertainty contributed by a replaced transaction on an excluded account.
_REPLACED_OWNERS = {
    "budget_accounts": "SELECT owner FROM budget_accounts WHERE id = NEW.id AND owner <> NEW.owner",
    "budget_connections": "SELECT owner FROM budget_connections WHERE id = NEW.id AND owner <> NEW.owner",
    "budget_categories": "SELECT owner FROM budget_categories WHERE id = NEW.id AND owner <> NEW.owner",
    "budget_rules": "SELECT owner FROM budget_rules WHERE id = NEW.id AND owner <> NEW.owner",
    "budget_transfer_decisions": (
        "SELECT owner FROM budget_transfer_decisions WHERE id = NEW.id AND owner <> NEW.owner"
    ),
    "budget_transactions": (
        "SELECT a.owner FROM budget_transactions t JOIN budget_accounts a ON a.id = t.account_id "
        "WHERE t.account_id = NEW.account_id AND t.entry_reference = NEW.entry_reference "
        "AND t.uncertain AND NOT NEW.uncertain AND NOT a.enabled"
    ),
    "budget_import_batches": (
        "SELECT a.owner FROM budget_import_batches b JOIN budget_accounts a ON a.id = b.account_id "
        "WHERE (b.id = NEW.id OR b.fingerprint = NEW.fingerprint) AND b.account_id <> NEW.account_id"
    ),
}


def _create_trigger(table: str, timing: str, operation: str, owners: str) -> None:
    op.execute(f"""
        CREATE TRIGGER trg_projection_{table}_{timing.lower()}_{operation.lower()}
        {timing} {operation} ON {table} BEGIN
            UPDATE {_REVISIONS} SET revision = revision + 1 WHERE owner IN ({owners});
        END
    """)


def upgrade() -> None:
    op.create_table(
        _REVISIONS,
        sa.Column("owner", sa.String(), sa.ForeignKey("users.username", ondelete="CASCADE", onupdate="CASCADE"),
                  primary_key=True),
        sa.Column("generation", sa.LargeBinary(), server_default=sa.text("(randomblob(16))"), nullable=False),
        sa.Column("revision", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.execute(f"INSERT INTO {_REVISIONS} (owner) SELECT username FROM users")
    op.execute(f"""
        CREATE TRIGGER {_USER_TRIGGER} AFTER INSERT ON users BEGIN
            INSERT INTO {_REVISIONS} (owner) VALUES (NEW.username);
        END
    """)
    for table, owner_query in _SOURCES.items():
        for operation, rows in _OPERATIONS.items():
            owners = " UNION ALL ".join(owner_query.format(row=row) for row in rows)
            _create_trigger(table, "AFTER", operation, owners)
    for table, owners in _REPLACED_OWNERS.items():
        _create_trigger(table, "BEFORE", "INSERT", owners)


def downgrade() -> None:
    for table in _REPLACED_OWNERS:
        op.execute(f"DROP TRIGGER trg_projection_{table}_before_insert")
    for table in _SOURCES:
        for operation in _OPERATIONS:
            op.execute(f"DROP TRIGGER trg_projection_{table}_after_{operation.lower()}")
    op.execute(f"DROP TRIGGER {_USER_TRIGGER}")
    op.drop_table(_REVISIONS)
