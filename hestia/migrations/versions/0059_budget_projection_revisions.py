"""Track committed changes to the inputs of the budget analytics projection (#579).

Recreate the dependent triggers when rebuilding a source table in a later migration.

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
_RESET_OWNER = f"""
    INSERT INTO {_REVISIONS} (owner) VALUES (NEW.username)
    ON CONFLICT(owner) DO UPDATE SET generation = excluded.generation, revision = excluded.revision;
"""
_DELETE_OWNER = f"DELETE FROM {_REVISIONS} WHERE owner = OLD.username;"
_USER_TRIGGERS = {
    "trg_budget_projection_user_insert": ("INSERT ON users", _RESET_OWNER),
    "trg_budget_projection_user_delete": ("DELETE ON users", _DELETE_OWNER),
    "trg_budget_projection_user_rename": (
        "UPDATE OF username ON users WHEN NEW.username <> OLD.username", _DELETE_OWNER + _RESET_OWNER,
    ),
}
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
# owner before an insert or key update can displace an input for another owner or remove
# the uncertainty contributed by a replaced transaction on an excluded account.
_REPLACED_OWNERS = {
    "budget_accounts": ("id", "SELECT owner FROM budget_accounts WHERE id = NEW.id AND owner <> NEW.owner"),
    "budget_connections": ("id", "SELECT owner FROM budget_connections WHERE id = NEW.id AND owner <> NEW.owner"),
    "budget_categories": ("id", "SELECT owner FROM budget_categories WHERE id = NEW.id AND owner <> NEW.owner"),
    "budget_rules": ("id", "SELECT owner FROM budget_rules WHERE id = NEW.id AND owner <> NEW.owner"),
    "budget_transfer_decisions": (
        "id", "SELECT owner FROM budget_transfer_decisions WHERE id = NEW.id AND owner <> NEW.owner",
    ),
    "budget_transactions": (
        "account_id, entry_reference",
        "SELECT a.owner FROM budget_transactions t JOIN budget_accounts a ON a.id = t.account_id "
        "WHERE t.account_id = NEW.account_id AND t.entry_reference = NEW.entry_reference "
        "AND t.uncertain AND NOT NEW.uncertain AND NOT a.enabled",
    ),
    "budget_import_batches": (
        "id, fingerprint",
        "SELECT a.owner FROM budget_import_batches b JOIN budget_accounts a ON a.id = b.account_id "
        "WHERE (b.id = NEW.id OR b.fingerprint = NEW.fingerprint) AND b.account_id <> NEW.account_id",
    ),
}


def _create_trigger(table: str, timing: str, operation: str, owners: str, *, columns: str | None = None) -> None:
    event = operation if columns is None else f"{operation} OF {columns}"
    op.execute(f"""
        CREATE TRIGGER trg_projection_{table}_{timing.lower()}_{operation.lower()}
        {timing} {event} ON {table} BEGIN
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
    # Keep generations tied to owners even for standalone SQLite connections
    # that have not enabled foreign keys.
    for trigger, (event, statements) in _USER_TRIGGERS.items():
        op.execute(f"CREATE TRIGGER {trigger} AFTER {event} BEGIN {statements} END")
    for table, owner_query in _SOURCES.items():
        for operation, rows in _OPERATIONS.items():
            owners = " UNION ALL ".join(owner_query.format(row=row) for row in rows)
            _create_trigger(table, "AFTER", operation, owners)
    for table, (columns, owners) in _REPLACED_OWNERS.items():
        _create_trigger(table, "BEFORE", "INSERT", owners)
        _create_trigger(table, "BEFORE", "UPDATE", owners, columns=columns)


def downgrade() -> None:
    for table in _REPLACED_OWNERS:
        op.execute(f"DROP TRIGGER trg_projection_{table}_before_insert")
        op.execute(f"DROP TRIGGER trg_projection_{table}_before_update")
    for table in _SOURCES:
        for operation in _OPERATIONS:
            op.execute(f"DROP TRIGGER trg_projection_{table}_after_{operation.lower()}")
    for trigger in _USER_TRIGGERS:
        op.execute(f"DROP TRIGGER {trigger}")
    op.drop_table(_REVISIONS)
