"""Owner-private local budget reports and reviewed classification mutations."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import threading
from itertools import chain

from aiohttp import web
from sqlalchemy import select

from .. import api_contract, authz, db, store_sql
from ..db import init_db
from . import api, device_token
from .analytics_core import AnalyticsError
from .delegated_audit import record_delegated_read
from .ingress_credential import bound_credential, require_request_binding
from .analytics_views import (CACHE_ENTRIES, BudgetAnalyticsViews, _forecast_query,
                              _monthly_budget_charts_query, _monthly_budget_query, _stopped)
from .i18n import DisplayResolver
from .views import BudgetAccessDenied, BudgetUsersBackendRequired

_log = logging.getLogger("hestia.budget.analytics_api")
# A constant non-session key satisfies the store constructor. The conversion never reads or writes a cursor.
_MAINTENANCE_SECRET = b"hestia/budget/analytics/maintenance/v1"
WARMER_SHUTDOWN_GRACE_SECONDS = 5
PREFIX = "/api/budget/analytics"
FLAG = "HESTIA_BUDGET_ANALYTICS_ENABLED"
MAX_FORECAST_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_MONTHLY_BUDGET_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_UNCATEGORISED_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_TRANSACTIONS_BY_KEYS_BYTES = 1048576
_MONTHLY_BUDGET_OP = "monthly-budget"
_MONTHLY_BUDGET_CHARTS_OP = "monthly-budget/charts"
_MONEY_OP = "money"
_MONEY_FLOW_OP = "money-flow"
_CASHFLOW_PROJECTION_OP = "cashflow-projection"
_LOANS_OP = "loans"
_TRANSACTIONS_BY_KEYS_OP = "transactions-by-keys"
_QUARANTINE_DISMISS_OP = "quarantine-dismiss"
_QUARANTINE_DISMISS_BATCH_OP = "quarantine-dismiss-batch"
_QUARANTINE_WRITES = frozenset({_QUARANTINE_DISMISS_OP, _QUARANTINE_DISMISS_BATCH_OP})
_PROJECTION_WRITES = frozenset({
    "category-create", "category-update", "category-colors-spread", "annotation",
    "rule-save", "rule-batch-save", "transfer-decision", *_QUARANTINE_WRITES,
})
_MORTGAGE_CANDIDATES_OP = "mortgage-reference-candidates"
_UNCATEGORISED_OP = "uncategorised"
READS = ("overview", "transactions", "categories", "rules", "transfers", "recurring", "spending-limits",
         "mortgages", _MORTGAGE_CANDIDATES_OP, "inbox", "quarantine", "forecast",
         _MONTHLY_BUDGET_OP, _MONTHLY_BUDGET_CHARTS_OP, _MONEY_OP, _MONEY_FLOW_OP, _UNCATEGORISED_OP)
WRITES = {
    "category-create": (api_contract.BudgetAnalyticsCategoryCreateRequest, "create_category", "category"),
    "category-update": (api_contract.BudgetAnalyticsCategoryUpdateRequest, "update_category", "category"),
    "category-translation-set": (api_contract.BudgetCategoryTranslationSetRequest, "set_category_translation", "translation"),
    "category-translation-delete": (api_contract.BudgetCategoryTranslationDeleteRequest, "delete_category_translation", "translation"),
    "label-translation-set": (api_contract.BudgetLabelTranslationSetRequest, "set_label_translation", "translation"),
    "label-translation-delete": (api_contract.BudgetLabelTranslationDeleteRequest, "delete_label_translation", "translation"),
    "translation-import": (api_contract.BudgetTranslationImportRequest, "import_translations", "results"),
    "category-colors-spread": (api_contract.BudgetAnalyticsCategoryColorSpreadRequest, "spread_category_colors", "categories"),
    "annotation": (api_contract.BudgetAnalyticsAnnotationRequest, "annotate", "annotation"),
    "rule-preview": (api_contract.BudgetAnalyticsRulePreviewRequest, "preview_rule", "preview"),
    "rule-save": (api_contract.BudgetAnalyticsRuleSaveRequest, "save_rule", "rule"),
    "rule-batch-preview": (api_contract.BudgetAnalyticsRuleBatchPreviewRequest, "preview_rules", "preview"),
    "rule-batch-save": (api_contract.BudgetAnalyticsRuleBatchSaveRequest, "save_rules", "batch"),
    "transfer-decision": (api_contract.BudgetAnalyticsTransferDecisionRequest, "decide_transfer", "decision"),
    "spending-limit-save": (api_contract.BudgetAnalyticsSpendingLimitSaveRequest, "save_spending_limit", "limit"),
    "mortgage-save": (api_contract.BudgetAnalyticsMortgageSaveRequest, "save_mortgage_schedule", "schedule"),
    "mortgage-payment-set": (api_contract.BudgetAnalyticsMortgagePaymentSetRequest, "set_mortgage_payment", "payment"),
    "month-settled": (api_contract.BudgetAnalyticsMonthSettledRequest, "settle_month", "settlement"),
    "inbox-mark": (api_contract.BudgetAnalyticsInboxMarkRequest, "mark_inbox", "inbox"),
    _QUARANTINE_DISMISS_OP: (api_contract.BudgetAnalyticsQuarantineImportKey, "dismiss_import_quarantine", "dismissal"),
    _QUARANTINE_DISMISS_BATCH_OP: (
        api_contract.BudgetAnalyticsQuarantineBatchRequest, "dismiss_import_quarantine", "dismissal"),
}
_QUERY_FIELDS = {"overview": {"period", "currency"},
                 "transactions": {"period", "currency", "category_id", "kind", "query", "limit", "cursor"},
                 "transfers": {"period", "currency", "status", "limit", "cursor"},
                 "recurring": {"currency"},
                 "spending-limits": {"period", "currency"},
                 "quarantine": {"account_id"},
                 "forecast": {"months", "currency"},
                 _LOANS_OP: {"months", "currency"},
                 _MONTHLY_BUDGET_OP: {"period", "currency"},
                 _MONTHLY_BUDGET_CHARTS_OP: {"period", "currency", "history"},
                 _MONEY_FLOW_OP: {"period"},
                 _UNCATEGORISED_OP: {"period"}}
_OPTIONAL_PERIOD_READS = frozenset({
    _MONTHLY_BUDGET_OP, _MONTHLY_BUDGET_CHARTS_OP, _MONEY_FLOW_OP, _UNCATEGORISED_OP})
_BOUNDED_READ_CAPS = {
    "forecast": lambda: MAX_FORECAST_RESPONSE_BYTES,
    _CASHFLOW_PROJECTION_OP: lambda: MAX_FORECAST_RESPONSE_BYTES,
    _LOANS_OP: lambda: MAX_FORECAST_RESPONSE_BYTES,
    _MONTHLY_BUDGET_OP: lambda: MAX_MONTHLY_BUDGET_RESPONSE_BYTES,
    _MONTHLY_BUDGET_CHARTS_OP: lambda: MAX_MONTHLY_BUDGET_RESPONSE_BYTES,
    _UNCATEGORISED_OP: lambda: MAX_UNCATEGORISED_RESPONSE_BYTES,
}
_CONTRACT_HEADER = "X-Hestia-Contract-Version"
_CONTRACT_VERSION = re.compile(r"0\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\Z")
_APPOINTMENTS_INBOX_VERSION = (0, 58, 0)
_LINK_INDICATORS_VERSION = (0, 60, 0)
_QUARANTINE_DISMISS_VERSION = (0, 63, 0)
_MORTGAGE_REFERENCES_VERSION = (0, 64, 0)
_UNCATEGORISED_VERSION = (0, 72, 0)
_FORECAST_SCHEDULE_LINKS_VERSION = (0, 78, 0)
_MONTH_PACE_EVIDENCE_VERSION = (0, 80, 0)
_MORTGAGE_AUTO_PAID_VERSION = (0, 88, 0)
_EXPECTED_RENT_PASS_THROUGH_VERSION = (0, 89, 0)
_NEGOTIATED_OPS = frozenset({
    "inbox", "inbox-mark", "transactions", _TRANSACTIONS_BY_KEYS_OP, "annotation", "mortgages",
    _MORTGAGE_CANDIDATES_OP, "mortgage-save", "month-settled", "forecast", "recurring", "quarantine",
    _UNCATEGORISED_OP, _MONTHLY_BUDGET_OP, _MONTHLY_BUDGET_CHARTS_OP, _MONEY_OP, *_QUARANTINE_WRITES,
})
_CURRENT_VERSION = tuple(int(part) for part in api_contract.CONTRACT_VERSION.split("."))


def _contract_version(request, operation):
    return _requested_version(request) if operation in _NEGOTIATED_OPS else (0, 0, 0)


def _requested_version(request):
    values = request.headers.getall(_CONTRACT_HEADER, [])
    if not values:
        return (0, 0, 0)
    if len(values) != 1 or not _CONTRACT_VERSION.fullmatch(values[0]):
        raise api._Rejected(400, "budget_analytics_contract_version_invalid")
    version = tuple(int(part) for part in values[0].split("."))
    if version > _CURRENT_VERSION:
        raise api._Rejected(400, "budget_analytics_contract_version_invalid")
    return version


def _require_delegated_edit(request, actor):
    """Extra ingress rules for a delegate's browser write (#432); the owner's and a device's pass through.

    The session must be individually revocable (it carries a ``jti``, so logout ends it at once), and the
    client must negotiate the contract that made ``budget.edit`` delegable.
    """
    credential = bound_credential()
    if credential is None or credential.device_id is not None or credential.owner == actor:
        return
    if credential.jti is None:
        raise api._Rejected(401, "budget_browser_session_upgrade_required")
    if _requested_version(request) < api_contract.DELEGATED_EDIT_VERSION:
        raise api._Rejected(400, "budget_analytics_contract_version_invalid")


def enabled():
    return os.environ.get(FLAG) == "1"


def _query(request, operation):
    return query_values(operation, list(request.query.items()))


def query_values(operation, pairs):
    """Validate read parameters exactly as the HTTP query: known fields, once each, bounded strings."""
    values = {}
    for key, value in pairs:
        if key not in _QUERY_FIELDS.get(operation, ()) or key in values:
            raise AnalyticsError()
        maximum = 8192 if key == "cursor" else 256 if key == "query" else 128
        if not value or len(value) > maximum:
            raise AnalyticsError()
        values[key] = value
    if ("period" in _QUERY_FIELDS.get(operation, ()) and operation not in _OPTIONAL_PERIOD_READS
            and "period" not in values):
        raise AnalyticsError()
    if "limit" in values:
        value = values["limit"]
        if not re.fullmatch(r"[0-9]{1,3}", value, re.ASCII) or not 1 <= int(value) <= 200:
            raise AnalyticsError()
        values["limit"] = int(value)
    if operation in ("forecast", _LOANS_OP):
        _forecast_query(**values)
    elif operation in (_MONTHLY_BUDGET_OP, _MONEY_FLOW_OP):
        _monthly_budget_query(**values)
    elif operation == _MONTHLY_BUDGET_CHARTS_OP:
        _monthly_budget_charts_query(**values)
    return values


def _store(secret):
    engine, sessions = init_db()
    with sessions() as session:
        store_sql.auth_session_phase(session)
        authz.require_supported_policy_phase(session)
    if not store_sql.is_users_db_authoritative(engine):
        raise BudgetUsersBackendRequired()
    return BudgetAnalyticsViews(sessions, cursor_secret=secret)


def convert_mortgage_references(path=None):
    """Store legacy mortgage match references keyed under the rule key (#373) without a browser secret."""
    engine, sessions = init_db(path)
    with sessions() as session:
        store_sql.auth_session_phase(session)
        authz.require_supported_policy_phase(session)
    if not store_sql.is_users_db_authoritative(engine):
        return 0
    return BudgetAnalyticsViews(sessions, cursor_secret=_MAINTENANCE_SECRET).convert_legacy_match_references()


def _warmup_candidates(session, owners, connections) -> list[str]:
    if owners is None:
        return list(session.scalars(
            select(db.User.username).where(db.User.disabled.is_(False)).order_by(db.User.username)
        ))
    resolved = list(owners)
    if connections:
        resolved.extend(session.scalars(
            select(db.BudgetConnection.owner)
            .where(db.BudgetConnection.id.in_(tuple(connections)))
            .order_by(db.BudgetConnection.owner)
        ))
    return list(dict.fromkeys(resolved))


def _warm_single_owner(store, owner: str, stop) -> bool:
    try:
        return store.warm_owner(owner, stop=stop)
    except Exception as exc:
        _log.warning("Budget owner projection warm-up failed (%s)", type(exc).__name__)
        return False


def warm_projections(path=None, *, owners=None, connections=(), stop=None) -> int:
    """Precompute cached ledger and recurring projections for active budget owners (#579)."""
    if _stopped(stop):
        return 0
    engine, sessions = init_db(path)
    with sessions() as session:
        store_sql.auth_session_phase(session)
        authz.require_supported_policy_phase(session)
        if not store_sql.is_users_db_authoritative(engine):
            return 0
        candidates = _warmup_candidates(session, owners, connections)
    store = BudgetAnalyticsViews(sessions, cursor_secret=_MAINTENANCE_SECRET)
    warmed = 0
    for owner in candidates:
        if _stopped(stop):
            break
        if _warm_single_owner(store, owner, stop):
            warmed += 1
            if owners is None and warmed >= CACHE_ENTRIES:
                break
    return warmed


class _ProjectionWarmer:
    """Single-daemon-thread background coalescer for startup, post-sync, and post-write warm-ups."""

    def __init__(self, runner=warm_projections, *, grace_seconds=WARMER_SHUTDOWN_GRACE_SECONDS):
        self._runner = runner
        self._grace_seconds = grace_seconds
        self._loop = asyncio.get_running_loop()
        self._done = asyncio.Event()
        self._cond = threading.Condition()
        self._startup_pending = True
        self._pending_owners: list[str] = []
        self._pending_connections: list[str] = []
        self.stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, name="hestia-budget-warm", daemon=True)
        self._thread.start()

    def _has_work(self) -> bool:
        return self._startup_pending or bool(self._pending_owners) or bool(self._pending_connections)

    def schedule(self, owner: str) -> None:
        with self._cond:
            if not self.stopping.is_set() and owner not in self._pending_owners:
                self._pending_owners.append(owner)
                self._cond.notify_all()

    def schedule_connection(self, connection_id: str) -> None:
        with self._cond:
            if not self.stopping.is_set() and connection_id not in self._pending_connections:
                self._pending_connections.append(connection_id)
                self._cond.notify_all()

    def _next_batch(self):
        with self._cond:
            while not self.stopping.is_set() and not self._has_work():
                self._cond.wait()
            if self.stopping.is_set():
                return None
            if self._startup_pending:
                self._startup_pending = False
                return None, ()
            owners = tuple(self._pending_owners)
            connections = tuple(self._pending_connections)
            self._pending_owners.clear()
            self._pending_connections.clear()
            return owners, connections

    def _run(self) -> None:
        try:
            while (batch := self._next_batch()) is not None:
                owners, connections = batch
                try:
                    self._runner(owners=owners, connections=connections, stop=self.stopping.is_set)
                except Exception as exc:
                    _log.warning("Budget projection warm-up failed (%s)", type(exc).__name__)
        finally:
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._done.set)

    async def stop(self) -> None:
        self.stopping.set()
        with self._cond:
            self._cond.notify_all()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._done.wait(), timeout=self._grace_seconds)


class _WarmerSlot:
    """Set before startup so the lifecycle never mutates a frozen aiohttp application."""

    warmer: _ProjectionWarmer | None = None

    def schedule_owners(self, owners) -> None:
        if self.warmer is not None:
            for owner in owners:
                self.warmer.schedule(owner)


_WARMER_SLOT = web.AppKey("budget_projection_warmer", _WarmerSlot)


def schedule_connection_warmup(app: web.Application, connection_id: str) -> None:
    """Queue a non-blocking projection warm-up for ``connection_id``'s owner when active."""
    slot = app.get(_WARMER_SLOT)
    if slot is not None and slot.warmer is not None:
        slot.warmer.schedule_connection(connection_id)


def _encode_bounded(payload, limit):
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    body = bytearray()
    try:
        for chunk in encoder.iterencode(payload):
            encoded = chunk.encode("utf-8")
            if len(body) + len(encoded) > limit:
                raise AnalyticsError("budget_analytics_limit", 413)
            body.extend(encoded)
    except UnicodeEncodeError:
        raise AnalyticsError("budget_analytics_data_error", 500) from None
    return body


def _read(principal, operation, query, secret, *, actor=None, device_id=None):
    store = _store(secret)
    actor = principal if actor is None else actor
    owner = store.bind_viewer(actor, device_id=device_id, owner=principal)
    if actor != owner and operation == "inbox":
        raise BudgetAccessDenied(403)  # the owner inbox is never a delegated read (#413)
    result = getattr(store, operation.replace("-", "_").replace("/", "_"))(owner, **query)
    if operation != _UNCATEGORISED_OP:
        with store._read(owner, permission=None if operation == "inbox" else "budget.view") as session:
            result = DisplayResolver(session, owner, actor).decorate(
                result, include_category_translations=operation == "categories")
    if operation != "inbox":
        # Last snapshot before release: the full set this response depends on, linked receipts included (#413).
        require_request_binding(store.sessions, owner, store.response_permissions)
    if actor != owner:
        record_delegated_read(store.sessions, owner=owner, actor=actor, operation="analytics/" + operation,
                              now=store.clock(), device_id=device_id, permission=store.response_permissions)
    if operation in _BOUNDED_READ_CAPS:
        return _encode_bounded(result, _BOUNDED_READ_CAPS[operation]())
    return {operation: result} if operation in ("categories", "rules") else result


def _write(principal, operation, values, secret, *, actor=None, device_id=None, on_committed=None):
    store = _store(secret)
    _, method, response_key = WRITES[operation]
    owner = principal
    actor = principal if actor is None else actor
    if operation != "inbox-mark":
        # budget.edit writes bind the caller (#432): its transaction re-checks the credential, the exact
        # bound owner, and budget.view plus budget.edit on that owner before it changes anything.
        owner = store.bind_writer(actor, operation=operation, device_id=device_id, owner=principal)
        store.presenter = lambda session, ledger, saved: DisplayResolver(session, ledger, actor).decorate(saved)
    if operation == "category-create":
        result = store.create_category(owner, values["name"], parent_id=values.get("parent_id"))
    elif operation == "category-update":
        identifier = values.pop("category_id")
        result = store.update_category(owner, identifier, **values)
    elif operation == "annotation":
        account, reference = values.pop("account_id"), values.pop("entry_reference")
        result = store.annotate(owner, account, reference, **values)
    elif operation == "rule-preview":
        result = store.preview_rule(owner, values)
    elif operation == "rule-save":
        result = store.save_rule(owner, values["preview_id"])
    elif operation == "rule-batch-preview":
        result = store.preview_rules(owner, values["rules"])
    elif operation == "rule-batch-save":
        result = store.save_rules(owner, values["preview_id"])
    else:
        result = getattr(store, method)(owner, **values)
    if on_committed is not None and operation in _PROJECTION_WRITES:
        on_committed(owner)
    return {"ok": True, response_key: result}


def register(app, read_json_body, *, auth_enabled, session_secret):
    slot = _WarmerSlot()
    app[_WARMER_SLOT] = slot

    async def handle(request):
        operation = request.path.removeprefix(PREFIX + "/")
        try:
            owner = api._principal(request, auth_enabled)
            secret = api._secret(session_secret)
            if not enabled():
                raise api._Rejected(404, "budget_analytics_disabled")
            if request.method == "GET":
                version = _contract_version(request, operation)
                if operation == _UNCATEGORISED_OP and version < _UNCATEGORISED_VERSION:
                    raise api._Rejected(404, "budget_analytics_not_found")
                query = _query(request, operation)
                if operation == _MORTGAGE_CANDIDATES_OP and version < _MORTGAGE_REFERENCES_VERSION:
                    raise api._Rejected(400, "budget_analytics_contract_version_invalid")
                if operation == "inbox":
                    query = {**query, "include_appointments": version >= _APPOINTMENTS_INBOX_VERSION}
                elif operation == "transactions" and version >= _LINK_INDICATORS_VERSION:
                    query = {**query, "include_receipts": True,
                             "include_income_months": version >= api_contract.INCOME_MONTH_VERSION}
                elif operation == "quarantine" and version >= _QUARANTINE_DISMISS_VERSION:
                    query["include_import_keys"] = True
                elif operation == "recurring" and version >= _MONTH_PACE_EVIDENCE_VERSION:
                    query["include_report_dates"] = True
                elif operation in (_MONTHLY_BUDGET_OP, _MONTHLY_BUDGET_CHARTS_OP) and version >= _MONTH_PACE_EVIDENCE_VERSION:
                    query["include_pass_through_evidence"] = True
                    if version >= _EXPECTED_RENT_PASS_THROUGH_VERSION:
                        query["include_expected_rent_pass_through"] = True
                    if version >= api_contract.MONTH_FORECAST_VERSION:
                        query["include_forecast"] = True
                    if version >= api_contract.MONTH_RESULT_VERSION:
                        query["include_month_result"] = True
                    if version >= api_contract.INCOME_MONTH_VERSION:
                        query["include_income_suggestions"] = True
                    if version >= api_contract.IN_TRANSIT_VERSION:
                        query["include_in_transit"] = True
                    if version >= api_contract.LEFT_OUT_VERSION:
                        query["include_left_out"] = True
                    if version >= api_contract.ALLOWANCE_VERSION:
                        query["include_allowance"] = True
                    if version >= api_contract.LIQUIDITY_VERSION:
                        query["include_liquidity"] = True
                    if version >= api_contract.SAVINGS_RUNWAY_VERSION:
                        query["include_savings_runway"] = True
                elif operation in ("mortgages", "forecast"):
                    query = {**query, "include_match_references": version >= _MORTGAGE_REFERENCES_VERSION}
                    if operation == "mortgages":
                        query["include_auto_paid_months"] = version >= _MORTGAGE_AUTO_PAID_VERSION
                    else:
                        query["include_schedule_links"] = version >= _FORECAST_SCHEDULE_LINKS_VERSION
                        if version >= _MONTH_PACE_EVIDENCE_VERSION:
                            query["include_late_paid_links"] = True
                actor, device_id = api.request_actor(request, owner)
                result = await asyncio.to_thread(_read, owner, operation, query, secret,
                                                 actor=actor, device_id=device_id)
                if operation == _MONEY_OP and version < api_contract.IN_TRANSIT_VERSION:
                    del result["in_transit"]
                    for total in chain(result["totals"], *(group["totals"] for group in result["holders"])):
                        del total["in_transit"]
                if operation == _MONEY_OP and version < api_contract.ACCOUNT_HOLDER_VERSION:
                    result.pop("holders", None)
                    result["accounts"] = [api._without_account_holder(account) for account in result["accounts"]]
                if operation in _BOUNDED_READ_CAPS:
                    return web.Response(body=result, content_type="application/json", charset="utf-8",
                                        headers=api.PRIVATE_HEADERS)
            else:
                actor, device_id = api.request_actor(request, owner)
                # Only a verified device on a native write route skips the browser session and origin checks (#432).
                native = device_id is not None and ("POST", request.path) in device_token.NATIVE_WRITE_ALLOWED
                if not native:
                    api._browser(request, owner, secret)
                if operation != _TRANSACTIONS_BY_KEYS_OP:
                    _require_delegated_edit(request, actor)
                version = _contract_version(request, operation)
                if operation in _QUARANTINE_WRITES and version < _QUARANTINE_DISMISS_VERSION:
                    raise api._Rejected(404, "budget_analytics_not_found")
                max_bytes = (MAX_TRANSACTIONS_BY_KEYS_BYTES if operation in (_TRANSACTIONS_BY_KEYS_OP, "translation-import")
                             else 65536 if operation == "inbox-mark"
                             else 262144 if operation == "rule-batch-preview" else 16384)
                body, error = await read_json_body(request, max_bytes, reject_duplicates=True)
                if error:
                    return body
                model = (api_contract.BudgetAnalyticsTransactionsByKeysRequest
                         if operation == _TRANSACTIONS_BY_KEYS_OP else WRITES[operation][0])
                parsed = model.model_validate(body)
                # Annotation: an omitted label or month stays, and null or "" clears it. Category update: an omitted
                # parent_id stays, and null detaches. An omitted mortgage match_references keeps the links.
                values = ({"entries": body["entries"]} if operation == "translation-import"
                          else parsed.model_dump(
                              exclude_unset=operation in ("annotation", "category-update", "mortgage-save",
                                                          "month-settled")))
                if operation == "inbox-mark":
                    values["include_appointments"] = version >= _APPOINTMENTS_INBOX_VERSION
                elif operation == _TRANSACTIONS_BY_KEYS_OP and version >= _LINK_INDICATORS_VERSION:
                    values["include_receipts"] = True
                    values["include_income_months"] = version >= api_contract.INCOME_MONTH_VERSION
                elif (operation == "mortgage-save" and "match_references" in values
                      and version < _MORTGAGE_REFERENCES_VERSION):
                    raise AnalyticsError()
                elif (operation == "annotation" and "budget_period" in values
                      and version < api_contract.INCOME_MONTH_VERSION):
                    raise AnalyticsError()
                elif (operation == "month-settled" and "expected_settled" in values
                      and version < api_contract.MONTH_SETTLED_EXPECTED_VERSION):
                    raise AnalyticsError()
                owner = api._principal(request, auth_enabled)
                secret = api._secret(session_secret)
                if not native:
                    api._browser(request, owner, secret)
                if not enabled():
                    raise api._Rejected(404, "budget_analytics_disabled")
                if operation == _TRANSACTIONS_BY_KEYS_OP:
                    result = await asyncio.to_thread(_read, owner, operation, values, secret)
                else:
                    committed_owners: list[str] = []
                    try:
                        result = await api._settled_thread(
                            lambda: _write(owner, operation, values, secret, actor=actor, device_id=device_id,
                                           on_committed=committed_owners.append)
                        )
                    finally:
                        slot.schedule_owners(committed_owners)
                    if operation == "mortgage-save" and version < _MORTGAGE_REFERENCES_VERSION:
                        result["schedule"].pop("match_references", None)
                    if operation == "annotation" and version < api_contract.INCOME_MONTH_VERSION:
                        del result["annotation"]["budget_period"]
            return web.json_response(result, headers=api.PRIVATE_HEADERS)
        except AnalyticsError as exc:
            return api._error(exc.status, exc.code)
        except Exception as exc:
            return api._failure(exc, operation)

    async def projection_warmup(_app):
        sqlite = os.environ.get("HESTIA_PERSIST", "json").lower() == "sqlite"
        if enabled() and sqlite:
            slot.warmer = _ProjectionWarmer()
        try:
            yield
        finally:
            if slot.warmer is not None:
                current, slot.warmer = slot.warmer, None
                await current.stop()

    async def convert_references():
        try:
            await api._settled_thread(convert_mortgage_references)
        except Exception:
            _log.warning("Mortgage match reference conversion failed")

    async def reference_keys(_app):
        # One pass per start. Reads key legacy rows in memory, so a failed pass only defers storing them keyed.
        sqlite = os.environ.get("HESTIA_PERSIST", "json").lower() == "sqlite"
        task = asyncio.create_task(convert_references()) if enabled() and sqlite else None
        yield
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    app.cleanup_ctx.append(projection_warmup)
    app.cleanup_ctx.append(reference_keys)
    for operation in READS:
        app.router.add_get(PREFIX + "/" + operation, handle, allow_head=False)
    for operation in (*WRITES, _TRANSACTIONS_BY_KEYS_OP):
        app.router.add_post(PREFIX + "/" + operation, handle)
