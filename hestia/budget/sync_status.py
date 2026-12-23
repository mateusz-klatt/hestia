"""When each bank account was last read, for the ``bank_sync_status`` MCP tool (#597).

Everything comes from ``BudgetHTTPStore`` in one read snapshot, so a delegate gets no error code, retry time or request
limit, as over HTTP. This module only states facts: whether the data are complete enough for a number is decided where
that number is made (``money.py``).
"""
from __future__ import annotations

from collections import defaultdict

from sqlalchemy import and_, select

from .. import db
from .account_label import account_label
from .analytics_core import AnalyticsError
from .delegated_audit import record_delegated_read
from .ingress_credential import require_request_binding
from .store import BudgetStoreError, load_ledger_coverages


def _delegate_component(component):
    """The store hides why a read failed. A delegate doesn't learn that it failed either."""
    state = component["state"]
    if state == "error":
        state = "never" if component["last_success"] is None else "ready" if component["stale"] else "ok"
    return {**component, "failures": 0, "state": state}


def _coverage(coverage, components):
    if coverage is None:
        return None
    balances_at, transactions_at = (components[name]["last_success"] for name in ("balances", "transactions"))
    return {
        "date_from": coverage["date_from"],
        "date_to": coverage["date_to"],
        "read_with_balance": coverage["balances_at"] == balances_at == coverage["transactions_at"] == transactions_at,
    }


def _account(account, display, identities, status, coverage, *, delegated):
    selected = account.enabled and account.configured and not account.closed
    components = {name: _delegate_component(component) if delegated else component
                  for name, component in status["components"].items()}
    return {
        "account_id": account.id,
        # The other reads show no digits of an account that isn't in use, unless its suffix was imported.
        "account_label": account_label(None if display is None else display.masked_suffix,
                                       identities if selected else None),
        "product": None if display is None else display.product,
        "currency": None if display is None else display.currency,
        "kind": "unknown" if account.kind_confirmed_at is None else account.kind,
        "selected": selected,
        "closed": account.closed,
        "last_attempt": status["last_attempt"],
        "last_success": status["last_success"],
        "last_error": status["last_error"],
        "ledger_coverage": _coverage(coverage, components),
        "components": components,
    }


def _failed(account):
    return (account["last_error"] is not None
            or any(component["state"] == "error" for component in account["components"].values()))


def _summary(connections, *, delegated):
    accounts = [account for connection in connections for account in connection["accounts"]]
    selected = [account for account in accounts if account["selected"]]
    return {
        "connection_count": len(connections),
        "account_count": len(accounts),
        "selected_account_count": len(selected),
        "stale_account_count": sum(any(component["stale"] for component in account["components"].values())
                                   for account in selected),
        "renewal_due_count": sum(connection["renewal_due"] for connection in connections),
        # "None" would be wrong for a delegate, who isn't told about errors.
        "attention_count": None if delegated else sum(row["attention"] is not None for row in connections),
        "error_account_count": None if delegated else sum(map(_failed, selected)),
    }


def read_bank_sync_status(store, principal, *, actor):
    """The bank connections of the ledger ``actor`` may read, each with its accounts."""
    owner = store.bind_viewer(actor, owner=principal)
    delegated = actor != owner
    now = store.clock()
    with store._read(owner) as session:
        statuses = {row["connection"]: row for row in store._status_rows(session, owner, now)}
        account_statuses = {item["id"]: item for row in statuses.values() for item in row["accounts"]}
        rows = session.execute(
            select(db.BudgetAccount, db.BudgetAccountDisplay, db.BudgetAccountIdentity.identities_json)
            .outerjoin(db.BudgetAccountDisplay, db.BudgetAccountDisplay.account_id == db.BudgetAccount.id)
            .outerjoin(db.BudgetAccountIdentity, and_(db.BudgetAccountIdentity.account_id == db.BudgetAccount.id,
                                                      db.BudgetAccountIdentity.owner == db.BudgetAccount.owner))
            .where(db.BudgetAccount.owner == owner).order_by(db.BudgetAccount.id)
        ).all()
        try:
            coverages = load_ledger_coverages(session, [account.id for account, *_ in rows])
        except BudgetStoreError:
            raise AnalyticsError("budget_analytics_data_error", 500) from None
        accounts = defaultdict(list)
        for account, display, identities in rows:
            accounts[account.connection_id].append(_account(
                account, display, identities, account_statuses[account.id], coverages.get(account.id),
                delegated=delegated))
        connections = []
        # A connection id is the owner's own text and can contain an account number, so it isn't returned.
        for connection in session.scalars(
                select(db.BudgetConnection).where(db.BudgetConnection.owner == owner)
                .order_by(db.BudgetConnection.bank_name, db.BudgetConnection.id)):
            status = statuses[connection.id]
            connections.append({
                "bank_name": connection.bank_name,
                "country": connection.country,
                "enabled": connection.enabled,
                "paused": connection.paused,
                "attention": store._connection_view(session, connection)["attention"],
                "failures": 0 if delegated else status["failures"],
                **{name: status[name] for name in (
                    "valid_until", "renewal_due", "last_attempt", "last_success", "last_error", "next_attempt",
                    "selected_accounts", "transactions", "uncertain_transactions", "unresolved")},
                **({} if delegated else {"request_limits": status["request_limits"]}),
                "accounts": accounts[connection.id],
            })
    require_request_binding(store.sessions, owner, store.response_permissions)
    if delegated:
        record_delegated_read(store.sessions, owner=owner, actor=actor, operation="bank_sync_status", now=now,
                              permission=store.response_permissions)
    return {"evaluated_at": now, "delegated": delegated, "summary": _summary(connections, delegated=delegated),
            "connections": connections}
