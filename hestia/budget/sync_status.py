"""Read-only bank connection and per-account sync status over BudgetHTTPStore (#597).

Reuses :class:`hestia.budget.views.BudgetHTTPStore` in one read-only SQLite snapshot so
``#410``/``#413`` in-snapshot ``IngressCredential`` verification, live ``budget.view`` RBAC, and
``#413``/``#431`` ``NEUTRAL_SHARED`` delegate masking (hiding owner-only ``last_error``,
``attention``, ``retry_at``, ``suspended``, ``next_attempt``, component ``failures``, error-derived
component ``state``, and ``request_limits``) hold identically to the HTTP budget status routes.
Never exposes raw IBANs (including IBAN-shaped operator connection IDs) or bank credentials.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date
import hashlib
import json
import re

from sqlalchemy import and_, select

from .. import db
from . import account_label as account_label_mod
from . import forecast as forecast_mod
from . import month_budget as month_mod
from .delegated_audit import record_delegated_read
from .ingress_credential import require_request_binding
from .store import BudgetNotFound, load_ledger_coverages
from .views import BudgetQueryError

MAX_CONNECTION_ID = 128
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_CONN_ALIAS_DOMAIN = b"hestia/budget/sync-connection-alias/v1\0"
_RESERVED_CONN_ALIAS_RE = re.compile(r"\Aconn_[0-9a-f]{16,}\Z", re.IGNORECASE)
_UUID_RE = re.compile(
    r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z",
    re.IGNORECASE,
)
_SEPARATOR_RE = re.compile(r"[\s._/-]+")


def parse_sync_status_arguments(args) -> dict:
    """Validate optional ``connection_id`` argument for ``bank_sync_status``."""
    if args is None:
        args = {}
    if not isinstance(args, Mapping) or not set(args) <= {"connection_id"}:
        raise BudgetQueryError("Invalid sync status arguments")
    conn_id = args.get("connection_id")
    if conn_id is not None:
        if (not isinstance(conn_id, str) or not 1 <= len(conn_id) <= MAX_CONNECTION_ID
                or not conn_id.strip() or _CONTROL_RE.search(conn_id)):
            raise BudgetQueryError("Invalid connection_id")
    return {"connection_id": conn_id}


def _needs_connection_alias(raw_id: str) -> bool:
    if _RESERVED_CONN_ALIAS_RE.match(raw_id) is not None:
        return True
    if _UUID_RE.match(raw_id) is not None:
        return False
    return (
        forecast_mod._IBAN_LIKE.search(raw_id) is not None
        or forecast_mod._IBAN_LIKE.search(_SEPARATOR_RE.sub(" ", raw_id)) is not None
    )


def _public_connection_id(owner: str, raw_id: str) -> str:
    """Mask IBAN-like connection IDs (and reserved ``conn_<hex>`` IDs) behind a deterministic opaque alias."""
    if not _needs_connection_alias(raw_id):
        return raw_id
    digest = hashlib.sha256(
        _CONN_ALIAS_DOMAIN + owner.encode("utf-8") + b"\0" + raw_id.encode("utf-8")
    ).hexdigest()[:16]
    return f"conn_{digest}"


def _neutralize_delegate_components(components: Mapping) -> dict:
    """Mask owner-only component failure counts and error-derived state for delegated callers."""
    sanitized: dict[str, dict] = {}
    for op, comp in components.items():
        state = comp["state"]
        if state == "error":
            if comp["last_success"] is None:
                state = "never"
            elif comp["age_seconds"] >= comp["stale_after_seconds"]:
                state = "ready"
            else:
                state = "ok"
        sanitized[op] = {
            **comp,
            "failures": 0,
            "last_error": None,
            "retry_at": None,
            "suspended": False,
            "next_attempt": 0,
            "state": state,
        }
    return sanitized


def _required_window_start(evaluation_date: str, settings: month_mod.MonthBudgetSettings | None) -> str:
    current_period = evaluation_date[:7]
    candidates = [evaluation_date]
    if settings is not None:
        if settings.income_category_ids:
            active_inc = month_mod._income_period_for_posting_date(
                evaluation_date, settings.income_window_start_day,
            )
            candidates.append(month_mod._income_window(active_inc, settings.income_window_start_day)[0])
        if settings.pass_through is not None:
            candidates.append(f"{current_period}-01")
    return min(candidates)


def _valid_iso_day(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _required_balance_end(
    account_row: db.BudgetAccount,
    bal_ts: int | float,
    now: int | float,
    evaluation_date: str,
) -> tuple[str, bool]:
    bal_date = month_mod.warsaw_date(min(float(bal_ts), float(now)))[0]
    if not account_row.balances_json:
        return bal_date, True
    try:
        entries = json.loads(account_row.balances_json)
    except ValueError:
        return bal_date, False
    if not isinstance(entries, list):
        return bal_date, False
    ref_dates = [bal_date]
    usable = True
    for entry in entries:
        if not isinstance(entry, Mapping):
            usable = False
            continue
        if entry.get("balance_type") != "ITAV":
            continue
        ref_date = entry.get("reference_date")
        if ref_date is None:
            continue
        if not _valid_iso_day(ref_date):
            usable = False
            continue
        ref_dates.append(ref_date)
        if ref_date > evaluation_date:
            usable = False
    return max(ref_dates), usable


def _coverage_summary(
    coverage: Mapping | None,
    account_row: db.BudgetAccount,
    components: Mapping,
    *,
    now: int | float,
    evaluation_date: str,
    required_start: str,
) -> dict:
    bal_comp = components["balances"]
    tx_comp = components["transactions"]
    bal_ts = bal_comp["last_success"]
    tx_ts = tx_comp["last_success"]
    if coverage is None:
        return {
            "ready": False,
            "aligned_with_balances": False,
            "covers_balance_date": False,
            "covers_active_window": False,
            "date_from": None,
            "date_to": None,
        }
    aligned = bool(
        bal_ts is not None
        and tx_ts is not None
        and coverage["balances_at"] == bal_ts
        and coverage["transactions_at"] == tx_ts
        and coverage["balances_at"] == coverage["transactions_at"]
    )
    if aligned:
        required_end, balance_usable = _required_balance_end(account_row, bal_ts, now, evaluation_date)
        covers_balance = balance_usable and coverage["date_to"] >= required_end
        covers_window = covers_balance and coverage["date_from"] <= required_start
    else:
        covers_balance = False
        covers_window = False
    return {
        "ready": bool(
            aligned
            and covers_window
            and not account_row.closed
            and not bal_comp["stale"]
            and not tx_comp["stale"]
        ),
        "aligned_with_balances": aligned,
        "covers_balance_date": covers_balance,
        "covers_active_window": covers_window,
        "date_from": coverage["date_from"],
        "date_to": coverage["date_to"],
    }


def read_bank_sync_status(store, principal: str, *, actor: str, connection_id: str | None = None) -> dict:
    """Read owner or delegated bank sync freshness in one atomic read snapshot."""
    owner = store.bind_viewer(actor, owner=principal)
    delegated = actor != owner
    now = store.clock()
    evaluation_date = month_mod.warsaw_date(float(now))[0]
    configs = month_mod.load_month_config()
    settings = None if configs is None else configs.get(owner)
    required_start = _required_window_start(evaluation_date, settings)

    with store._read(owner) as session:
        all_conns = list(session.scalars(
            select(db.BudgetConnection)
            .where(db.BudgetConnection.owner == owner)
            .order_by(db.BudgetConnection.id)
        ))
        public_ids = {row.id: _public_connection_id(owner, row.id) for row in all_conns}
        if connection_id is not None:
            conn_rows = [row for row in all_conns if public_ids[row.id] == connection_id]
            if not conn_rows:
                raise BudgetNotFound()
        else:
            conn_rows = all_conns

        status_by_id = {row["connection"]: row for row in store._status_rows(session, owner, now)}

        conn_ids = [row.id for row in conn_rows]
        account_rows = (
            list(session.scalars(
                select(db.BudgetAccount)
                .where(db.BudgetAccount.owner == owner, db.BudgetAccount.connection_id.in_(conn_ids))
                .order_by(db.BudgetAccount.connection_id, db.BudgetAccount.id)
            ))
            if conn_ids
            else []
        )
        account_ids = [acc.id for acc in account_rows]
        displays = (
            {
                row.account_id: row
                for row in session.scalars(
                    select(db.BudgetAccountDisplay).where(db.BudgetAccountDisplay.account_id.in_(account_ids))
                )
            }
            if account_ids
            else {}
        )
        identities = (
            {
                row.account_id: row.identities_json
                for row in session.scalars(
                    select(db.BudgetAccountIdentity).where(
                        and_(
                            db.BudgetAccountIdentity.owner == owner,
                            db.BudgetAccountIdentity.account_id.in_(account_ids),
                        )
                    )
                )
            }
            if account_ids
            else {}
        )
        coverages = load_ledger_coverages(session, account_ids) if account_ids else {}
        accounts_by_conn: dict[str, list[db.BudgetAccount]] = {}
        for acc in account_rows:
            accounts_by_conn.setdefault(acc.connection_id, []).append(acc)

        connections_out: list[dict] = []
        stale_account_count = 0
        error_account_count = 0
        renewal_due_count = 0
        total_accounts = 0
        selected_accounts = 0

        for conn in conn_rows:
            conn_view = store._connection_view(session, conn)
            st = status_by_id[conn.id]
            acc_status_by_id = {item["id"]: item for item in st["accounts"]}
            if st["renewal_due"]:
                renewal_due_count += 1

            per_conn_accounts: list[dict] = []
            for acc in accounts_by_conn.get(conn.id, ()):
                total_accounts += 1
                is_selected_open = bool(acc.enabled and acc.configured and not acc.closed)
                if is_selected_open:
                    selected_accounts += 1
                acc_st = acc_status_by_id[acc.id]
                disp = displays.get(acc.id)
                masked_suffix = None if disp is None else disp.masked_suffix
                safe_label = account_label_mod.account_label(masked_suffix, identities.get(acc.id))
                raw_comps = acc_st["components"]
                comps = _neutralize_delegate_components(raw_comps) if delegated else raw_comps
                is_stale = bool(
                    is_selected_open
                    and (comps["balances"]["stale"] or comps["transactions"]["stale"])
                )
                if is_stale:
                    stale_account_count += 1
                has_error = bool(
                    not delegated
                    and is_selected_open
                    and (
                        acc_st["last_error"] is not None
                        or comps["balances"]["state"] == "error"
                        or comps["transactions"]["state"] == "error"
                    )
                )
                if has_error:
                    error_account_count += 1
                per_conn_accounts.append({
                    "account_id": acc.id,
                    "bank_name": conn.bank_name,
                    "account_label": safe_label,
                    "product": None if disp is None else disp.product,
                    "currency": None if disp is None else disp.currency,
                    "kind": "unknown" if acc.kind_confirmed_at is None else acc.kind,
                    "enabled": acc.enabled,
                    "configured": acc.configured,
                    "closed": acc.closed,
                    "last_attempt": acc_st["last_attempt"],
                    "last_success": acc_st["last_success"],
                    "last_error": acc_st["last_error"],
                    "ledger_coverage": _coverage_summary(
                        coverages.get(acc.id),
                        acc,
                        comps,
                        now=now,
                        evaluation_date=evaluation_date,
                        required_start=required_start,
                    ),
                    "components": comps,
                })

            conn_entry = {
                "connection_id": public_ids[conn.id],
                "bank_name": conn.bank_name,
                "country": conn.country,
                "enabled": conn.enabled,
                "paused": conn.paused,
                "valid_until": conn.valid_until,
                "renewal_due": st["renewal_due"],
                "attention": conn_view["attention"],
                "last_attempt": st["last_attempt"],
                "last_success": st["last_success"],
                "last_error": st["last_error"],
                "failures": 0 if delegated else st["failures"],
                "next_attempt": st["next_attempt"],
                "configured_accounts": st["configured_accounts"],
                "selected_accounts": st["selected_accounts"],
                "transactions": st["transactions"],
                "uncertain_transactions": st["uncertain_transactions"],
                "unresolved": st["unresolved"],
                "accounts": per_conn_accounts,
            }
            if "request_limits" in st:
                conn_entry["request_limits"] = st["request_limits"]
            connections_out.append(conn_entry)

        connections_out.sort(key=lambda item: item["connection_id"])

    require_request_binding(store.sessions, owner, store.response_permissions)
    if delegated:
        record_delegated_read(
            store.sessions,
            owner=owner,
            actor=actor,
            operation="bank_sync_status",
            now=now,
            permission=store.response_permissions,
        )
    return {
        "evaluated_at": now,
        "delegated": delegated,
        "summary": {
            "connection_count": len(connections_out),
            "account_count": total_accounts,
            "selected_account_count": selected_accounts,
            "stale_account_count": stale_account_count,
            "error_account_count": error_account_count,
            "renewal_due_count": renewal_due_count,
        },
        "connections": connections_out,
    }


__all__ = [
    "BudgetNotFound",
    "BudgetQueryError",
    "MAX_CONNECTION_ID",
    "parse_sync_status_arguments",
    "read_bank_sync_status",
]
