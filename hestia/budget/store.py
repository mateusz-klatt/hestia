"""Atomic snapshots on the existing Hestia SQLite engine, without session secrets."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import date
import json
import logging
import math
import re
import time
from types import MappingProxyType
import uuid

from sqlalchemy import bindparam, delete, func, insert, select, text, update

from .. import authz, store_sql
from ..db import BudgetAccount as Account, BudgetConnection as Connection, BudgetConsent as Consent
from ..db import BudgetTransaction as Transaction, BudgetUnresolved as Unresolved, User
from ..db import BudgetImportBatch as ImportBatch, BudgetImportUnresolved as ImportUnresolved
from ..db import BudgetAccountAudit as AccountAudit
from ..db import BudgetConnectionAudit as ConnectionAudit
from ..db import AppMeta, BudgetComponent as Component
from . import analytics_core as core
from .account_holder import HOLDER_META_PREFIX, holder_meta_key, load_holders, parse_holder
from .account_metadata import BudgetMetadataError, apply_account_metadata
from .balance_history import record_day
from .bank_metadata import (
    BankMetadataPlan,
    PreparedBankMetadata,
    apply_bank_metadata,
    apply_planned_bank_metadata,
    plan_bank_metadata,
    prepare_bank_metadata,
)
from .ingress_credential import verify_bound_credential
from .client import _reject_constant, _unique_error_fields, safe_http_status, safe_provider_error
from .analytics_reconcile import reconcile_transfers
from .receipt_reconcile import outdated_receipt_links, reconcile_receipt_links

log = logging.getLogger("hestia.budget.store")
ACCOUNT_KINDS = frozenset({"current", "savings", "credit_card", "other"})
OPERATIONS = ("transactions", "balances")
STALE_AFTER = {"transactions": 129600, "balances": 86400}
MAX_CREDIT_LIMIT = "10000000"
MAX_CREDIT_LIMIT_CHARS = 80
CREDIT_LIMIT_META_PREFIX = "budget_account_credit_limit:"
LEDGER_COVERAGE_META_PREFIX = "budget_account_ledger_coverage:"
RECEIPT_LINKS_META_PREFIX = "budget_receipt_links_unchecked:"
# Seconds to wait after the first, second, third and every later failed link check.
RECEIPT_LINK_WAITS = (60, 300, 1800, 3600)
# The owner sees the problem after this many failed link checks in a row.
RECEIPT_LINK_FAILURES_SHOWN = 3
# Comparing one link again can take up to 20 ms of the write lock.
RECEIPT_LINK_BATCH = 10
# A connection that waits for the write lock looks again every 100 ms. It would miss a shorter gap between two
# transactions and wait for both.
WRITE_PAUSE = 0.15
_ACCOUNT_ID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z", re.ASCII)
_CREDIT_LIMIT_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?\Z", re.ASCII)
_CREDIT_LIMIT_CURRENCY_RE = re.compile(r"[A-Z]{3}\Z", re.ASCII)
# Failures that stop unattended acquisition until an explicit owner refresh verifies the session.
ATTENTION = frozenset({"authorization", "invalid_session", "expired_session", "session_mismatch", "configuration"})
_SELECTION_CHANGED = "Bank account selection changed during acquisition"
_INVALID_WINDOW = "Invalid snapshot date window"
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
_IMPORT_PROSE_FIELDS = frozenset({"description", "remittance_information"})
_IMPORT_OUTCOMES = ("inserted", "updated", "preserved_api", "duplicates_of_api", "stale", "unresolved", "unchanged")


class BudgetStoreError(ValueError):
    """Safe errors for immutable identity, selection and owner checks."""


class BudgetNotFound(BudgetStoreError):
    """Unknown and foreign resources share one safe diagnostic."""

    def __init__(self):
        super().__init__("Unknown bank account")


class BudgetControlConflict(BudgetStoreError):
    def __init__(self, current):
        self.current = current
        super().__init__("Budget control version changed")


class BudgetPausedError(BudgetStoreError):
    """A local pause stops work without changing retry or failure state."""


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _link_check_state(value):
    """What the mark of an unfinished link check says about failures. An older version saved only an id."""
    try:
        return json.loads(value)
    except ValueError:
        return {"failures": 0, "failed_at": None, "shown": False}


def _link_check_waits(value, now):
    state = _link_check_state(value)
    if state["failed_at"] is None:
        return False
    wait = RECEIPT_LINK_WAITS[min(state["failures"], len(RECEIPT_LINK_WAITS)) - 1]
    # If the clock was set back, the check is due. Otherwise it could wait much longer than planned.
    return 0 <= now - state["failed_at"] < wait


def link_check_failing(session, owner):
    """Whether the owner should know that links between receipts and payments may be out of date."""
    mark = session.get(AppMeta, RECEIPT_LINKS_META_PREFIX + owner)
    return mark is not None and _link_check_state(mark.value)["shown"]


def credit_limit_meta_key(account_id: str) -> str:
    """AppMeta key storing one account's configured credit limit without schema changes."""
    return CREDIT_LIMIT_META_PREFIX + account_id


def parse_credit_limit_amount(value: object) -> str:
    """Validate and canonicalize a credit limit decimal string (> 0 and <= 10,000,000)."""
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_CREDIT_LIMIT_CHARS or not _CREDIT_LIMIT_RE.fullmatch(value):
        raise BudgetStoreError("Invalid credit limit")
    canonical = core.canonical_money(value)
    if core.compare_money(canonical, "0") <= 0 or core.compare_money(canonical, MAX_CREDIT_LIMIT) > 0:
        raise BudgetStoreError("Invalid credit limit")
    return canonical


def parse_credit_limit(value: object, *, allow_none: bool = False) -> dict[str, str] | None:
    """Validate and canonicalize a credit limit mapping ``{"amount": str, "currency": str}``."""
    if value is None and allow_none:
        return None
    if not isinstance(value, dict) or set(value) != {"amount", "currency"}:
        raise BudgetStoreError("Invalid credit limit")
    currency = value["currency"]
    if not isinstance(currency, str) or not _CREDIT_LIMIT_CURRENCY_RE.fullmatch(currency):
        raise BudgetStoreError("Invalid credit limit")
    return {"amount": parse_credit_limit_amount(value["amount"]), "currency": currency}


def _decode_credit_limit_meta(raw: str) -> dict[str, str]:
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        raise BudgetStoreError("Corrupted credit limit configuration") from None
    try:
        return parse_credit_limit(parsed)
    except BudgetStoreError:
        raise BudgetStoreError("Corrupted credit limit configuration") from None


def load_account_credit_limit(session, account_id: str) -> dict[str, str] | None:
    """Read one account's validated canonical credit limit and currency from AppMeta, if configured."""
    row = session.get(AppMeta, credit_limit_meta_key(account_id))
    return None if row is None else _decode_credit_limit_meta(row.value)


def load_credit_limits(session, account_ids) -> dict[str, dict[str, str]]:
    """Batch-load validated canonical credit limits and currencies for the given account IDs."""
    ids = list(account_ids)
    if not ids:
        return {}
    keys = {credit_limit_meta_key(account_id): account_id for account_id in ids}
    rows = session.scalars(select(AppMeta).where(AppMeta.key.in_(keys))).all()
    return {keys[row.key]: _decode_credit_limit_meta(row.value) for row in rows}


def ledger_coverage_meta_key(account_id: str) -> str:
    """AppMeta key storing evidence that an account's transaction window covers its stored balance."""
    return LEDGER_COVERAGE_META_PREFIX + account_id


def _finite_stamp(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise BudgetStoreError("Invalid ledger coverage")
    return float(value)


def parse_ledger_coverage(value: object) -> dict[str, float | str]:
    """Validate ``{"balances_at": float, "transactions_at": float, "date_from": str, "date_to": str}``."""
    if not isinstance(value, dict) or set(value) != {"balances_at", "transactions_at", "date_from", "date_to"}:
        raise BudgetStoreError("Invalid ledger coverage")
    date_from = _iso_date(value["date_from"])
    date_to = _iso_date(value["date_to"])
    if date_from > date_to:
        raise BudgetStoreError("Invalid ledger coverage")
    return {
        "balances_at": _finite_stamp(value["balances_at"]),
        "transactions_at": _finite_stamp(value["transactions_at"]),
        "date_from": date_from,
        "date_to": date_to,
    }


def _decode_ledger_coverage_meta(raw: str) -> dict[str, float | str]:
    try:
        parsed = json.loads(raw, object_pairs_hook=_unique_error_fields, parse_constant=_reject_constant)
    except (ValueError, TypeError, RecursionError):
        raise BudgetStoreError("Corrupted ledger coverage") from None
    try:
        return parse_ledger_coverage(parsed)
    except BudgetStoreError:
        raise BudgetStoreError("Corrupted ledger coverage") from None


def load_ledger_coverages(session, account_ids) -> dict[str, dict[str, float | str]]:
    """Batch-load validated balance-to-ledger coverage windows for the given account IDs."""
    ids = list(account_ids)
    if not ids:
        return {}
    keys = {ledger_coverage_meta_key(account_id): account_id for account_id in ids}
    rows = session.scalars(select(AppMeta).where(AppMeta.key.in_(keys))).all()
    return {keys[row.key]: _decode_ledger_coverage_meta(row.value) for row in rows}


def observed_balance_currencies(account: Account, *, balance_type: str | None = None) -> list[str]:
    """Return sorted distinct currency codes present in an account's stored balances."""
    return sorted({
        value["balance_amount"]["currency"]
        for value in json.loads(account.balances_json)
        if balance_type is None or value.get("balance_type") == balance_type
    })


def prune_orphan_credit_limits(session, prefix=CREDIT_LIMIT_META_PREFIX) -> int:
    """Remove persisted AppMeta entries of one account setting whose valid account ID no longer exists."""
    active_ids = set(session.scalars(select(Account.id)))
    removed = 0
    prefix_rows = session.scalars(select(AppMeta).where(func.substr(AppMeta.key, 1, len(prefix)) == prefix))
    for row in prefix_rows:
        account_id = row.key[len(prefix):]
        if _ACCOUNT_ID_RE.fullmatch(account_id) and account_id not in active_ids:
            session.delete(row)
            removed += 1
    return removed


def safe_error(code):
    allowed = {"authorization", "rate_limit", "unavailable", "network", "invalid_response",
               "provider_error", "invalid_data", "configuration", "unsupported_amount", "internal_error",
               "invalid_session", "expired_session", "session_mismatch",
               "account_selection", "invalid_pagination", "limit_exceeded", "deferred", "acquisition_timeout",
               "control_changed", "busy", "interrupted", "background_disabled"}
    return code if code in allowed else "invalid_data"


def set_diagnostic(row, diagnostic=None):
    """Store only a valid status and a documented identifier; None clears both."""
    row.last_http_status = safe_http_status(getattr(diagnostic, "http_status", None))
    row.last_provider_error = safe_provider_error(getattr(diagnostic, "provider_error", None))


def _ledger_reference(tx):
    return tx["entry_reference"] if (tx["status"] == "BOOK" and (tx["booking_date"] or tx["value_date"])) else None


def _matches_api_transaction(payload_json, tx):
    """Compare normalized fields within the same local account and entry reference."""
    try:
        stored = json.loads(payload_json, object_pairs_hook=_unique_error_fields, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return False
    if not isinstance(stored, dict):
        return False
    # Amount, currency, direction and each date must agree. Only known prose can differ.
    return ({key: value for key, value in stored.items() if key not in _IMPORT_PROSE_FIELDS}
            == {key: value for key, value in tx.items() if key not in _IMPORT_PROSE_FIELDS})


def _iso_date(value):
    if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
        raise BudgetStoreError(_INVALID_WINDOW)
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise BudgetStoreError(_INVALID_WINDOW) from None


def _snapshot_window(snapshot):
    if not hasattr(snapshot, "date_from") and not hasattr(snapshot, "date_to"):
        return None
    start = _iso_date(getattr(snapshot, "date_from", None))
    end = _iso_date(getattr(snapshot, "date_to", None))
    if start > end:
        raise BudgetStoreError(_INVALID_WINDOW)
    return start, end


def _effective_date(tx):
    return tx.get("booking_date") or tx.get("value_date")


def _covered(stamp, window):
    return window is None or stamp is None or window[0] <= stamp <= window[1]


@dataclass(frozen=True)
class _PreparedTx:
    ref: str | None
    ledger_ref: str | None
    effective_date: str | None
    payload_json: str
    fingerprint: str | None


@dataclass(frozen=True)
class _PreparedObservation:
    balances_json: str | None
    transactions: tuple[_PreparedTx, ...] | None
    metadata: PreparedBankMetadata | None


@dataclass(frozen=True)
class _TransactionPlan:
    account_id: str
    delete_unresolved_ordinals: tuple[int, ...]
    insert_unresolved: tuple[dict[str, object], ...]
    insert_transactions: tuple[dict[str, object], ...]
    update_transactions: tuple[dict[str, object], ...]


@dataclass(frozen=True)
class _AccountImportPlan:
    transactions: _TransactionPlan | None
    metadata: BankMetadataPlan | None


def _prepare_observations(observations) -> dict[str, _PreparedObservation]:
    """Serialize payloads, compute ledger fingerprints, and validate metadata before acquiring the write lock."""
    prepared = {}
    for observation in observations:
        balances = getattr(observation, "balances", None)
        balances_json = (
            _json(balances)
            if balances is not None and getattr(observation, "balances_error", None) is None
            else None
        )
        meta = prepare_bank_metadata(getattr(observation, "bank_metadata", None))
        meta_refs = {entry[0] for entry in meta.entries} if meta is not None else frozenset()
        txs = getattr(observation, "transactions", None)
        prepared_txs = None
        if txs is not None and getattr(observation, "transactions_error", None) is None:
            items = []
            for tx in txs:
                ledger_ref = _ledger_reference(tx)
                fp = core.financial_fingerprint(tx) if ledger_ref is not None and ledger_ref in meta_refs else None
                items.append(_PreparedTx(tx["entry_reference"], ledger_ref, _effective_date(tx), _json(tx), fp))
            prepared_txs = tuple(items)
        prepared[observation.identification_hash] = _PreparedObservation(balances_json, prepared_txs, meta)
    return prepared


def _projection_stamp(session, owner: str):
    return session.execute(
        text("SELECT generation, revision FROM budget_projection_revisions WHERE owner = :owner"),
        {"owner": owner},
    ).one_or_none()


def _plan_transactions(session, account_id: str, prepared_txs: tuple[_PreparedTx, ...], now, window):
    covered_unresolved = []
    kept = []
    for row_ordinal, row_payload_json in session.execute(
        select(Unresolved.ordinal, Unresolved.payload_json)
        .where(Unresolved.account_id == account_id)
        .order_by(Unresolved.ordinal)
    ):
        payload = json.loads(row_payload_json)
        if _covered(_effective_date(payload), window):
            covered_unresolved.append((row_ordinal, row_payload_json))
        else:
            kept.append((row_ordinal, payload, _json(payload)))
    ordinal = max((item[0] for item in kept), default=-1) + 1
    kept_payloads = {item[2] for item in kept}
    kept_refs = Counter(filter(None, (_ledger_reference(item[1]) for item in kept)))
    incoming = [ptx for ptx in prepared_txs
                if not (ptx.ref is not None and not _covered(ptx.effective_date, window)
                        and ptx.payload_json in kept_payloads)]
    references = kept_refs + Counter(ptx.ledger_ref for ptx in incoming if ptx.ledger_ref is not None)
    incoming_refs = sorted({ptx.ref for ptx in incoming if ptx.ref is not None})
    existing_by_ref = {}
    for offset in range(0, len(incoming_refs), 400):
        chunk = incoming_refs[offset:offset + 400]
        for ref, payload_json, uncertain, source, api_observed_at, observed_at in session.execute(
            select(Transaction.entry_reference, Transaction.payload_json, Transaction.uncertain,
                   Transaction.source, Transaction.api_observed_at, Transaction.observed_at)
            .where(Transaction.account_id == account_id, Transaction.entry_reference.in_(chunk))
        ):
            existing_by_ref[ref] = (payload_json, bool(uncertain), source, api_observed_at, observed_at)
    state_by_ref = {ref: (*row, None) for ref, row in existing_by_ref.items()}
    new_unresolved = []
    for ptx in incoming:
        ref = ptx.ref
        current = None if ref is None else state_by_ref.get(ref)
        conflict = ref is not None and references[ref] > 1
        if (not conflict and ptx.ledger_ref is not None and current is not None
                and current[1] and window is not None
                and not _covered(_effective_date(json.loads(current[0])), window)):
            conflict = True
        if conflict:
            if current is None:
                state_by_ref[ref] = (ptx.payload_json, True, "api", now, now, None)
            else:
                api_obs = current[3] if current[1] and current[3] is not None else now
                state_by_ref[ref] = (current[0], True, current[2], api_obs, current[4], None)
        if conflict or ptx.ledger_ref is None:
            new_unresolved.append((ordinal, ptx.payload_json))
            ordinal += 1
            continue
        if current is not None and current[:3] == (ptx.payload_json, False, "api") and current[3] is not None:
            state_by_ref[ref] = (*current[:5], ptx.fingerprint)
        else:
            state_by_ref[ref] = (ptx.payload_json, False, "api", now, now, ptx.fingerprint)
    same_unresolved = covered_unresolved == new_unresolved
    delete_unresolved_ordinals = () if same_unresolved else tuple(item[0] for item in covered_unresolved)
    insert_unresolved = (
        () if same_unresolved
        else tuple({"account_id": account_id, "ordinal": ord_num, "payload_json": payload_json, "observed_at": now}
                   for ord_num, payload_json in new_unresolved)
    )
    insert_tx, update_tx, canonical_fp = [], [], {}
    for ref, state in state_by_ref.items():
        payload_json, uncertain, source, api_obs, obs_at, fp = state
        if fp is not None:
            canonical_fp[ref] = (uncertain, fp)
        elif uncertain:
            canonical_fp[ref] = (True, None)
        prior = existing_by_ref.get(ref)
        if prior is None:
            insert_tx.append({"account_id": account_id, "entry_reference": ref, "payload_json": payload_json,
                              "observed_at": obs_at, "uncertain": uncertain, "source": source,
                              "api_observed_at": api_obs})
        elif prior != state[:5]:
            update_tx.append({"b_account_id": account_id, "b_entry_reference": ref, "payload_json": payload_json,
                              "observed_at": obs_at, "uncertain": uncertain, "source": source,
                              "api_observed_at": api_obs})
    return (
        _TransactionPlan(account_id, delete_unresolved_ordinals, insert_unresolved, tuple(insert_tx), tuple(update_tx)),
        canonical_fp,
    )


def _plan_account_import(session, account_id: str, prepared_obs: _PreparedObservation, now, window) -> _AccountImportPlan:
    tx_plan, canonical_fp = (
        _plan_transactions(session, account_id, prepared_obs.transactions, now, window)
        if prepared_obs.transactions is not None else (None, {})
    )
    meta_plan = (
        plan_bank_metadata(session, account_id, prepared_obs.metadata, canonical_fp,
                           source="api", observed_at=now, skip_timestamp_only=True)
        if prepared_obs.metadata is not None else None
    )
    return _AccountImportPlan(tx_plan, meta_plan)


def _apply_transaction_plan(session, plan: _TransactionPlan) -> None:
    conn = session.connection()
    for offset in range(0, len(plan.delete_unresolved_ordinals), 400):
        chunk = plan.delete_unresolved_ordinals[offset:offset + 400]
        conn.execute(
            delete(Unresolved).where(Unresolved.account_id == plan.account_id, Unresolved.ordinal.in_(chunk))
        )
    if plan.insert_unresolved:
        conn.execute(insert(Unresolved), list(plan.insert_unresolved))
    if plan.insert_transactions:
        conn.execute(insert(Transaction), list(plan.insert_transactions))
    if plan.update_transactions:
        stmt = (
            update(Transaction)
            .where(Transaction.account_id == bindparam("b_account_id"),
                   Transaction.entry_reference == bindparam("b_entry_reference"))
            .values(payload_json=bindparam("payload_json"), observed_at=bindparam("observed_at"),
                    uncertain=bindparam("uncertain"), source=bindparam("source"),
                    api_observed_at=bindparam("api_observed_at"))
        )
        conn.execute(stmt, list(plan.update_transactions))
    session.flush()


# Shared request-limit state as a delegate sees it (#413): no timing, deadline, or suspension.
NEUTRAL_SHARED = MappingProxyType({"next_attempt": None, "retry_at": None, "suspended": False})


class _DelegateConnection:
    """Freshness inputs for a delegated read, with the connection error code removed (#431).

    ``last_error`` can name a 429 (``rate_limit``) or a consent failure. Those codes stay on the
    stored row for the owner; a delegate's projection must not consult them when deciding ``blocked``.
    """

    __slots__ = ("enabled", "paused", "valid_until", "last_error")

    def __init__(self, connection):
        self.enabled = connection.enabled
        self.paused = connection.paused
        self.valid_until = connection.valid_until
        self.last_error = None


class BudgetStore:
    _viewer = None  # the authenticated reader, set by ``BudgetHTTPStore.bind_viewer`` (#413)

    def __init__(self, sessions, *, clock=time.time):
        self.sessions, self.clock = sessions, clock

    @contextmanager
    def transaction(self, owner=None, permission=None):
        with self.sessions.begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            store_sql.auth_session_phase(session)
            phase = authz.require_supported_policy_phase(session)
            if owner is not None:
                # _owner re-checks the ingress credential first (#410). A bare transaction
                # leaves that to the caller's own owner or authz check.
                self._owner(session, owner)
            if permission is not None:
                self._authorize_operation(session, owner, permission, phase=phase)
            yield session

    @staticmethod
    def _authorize_operation(session, username, permission, *, phase=None):
        phase = authz.require_supported_policy_phase(session) if phase is None else phase
        if phase != authz.POLICY_PHASE_LEGACY and not authz.authorize(
            session, username, permission, owner=username,
        ):
            from .views import BudgetAccessDenied
            raise BudgetAccessDenied(403)

    @staticmethod
    def _owner(session, username):
        store_sql.auth_session_phase(session)
        phase = authz.require_supported_policy_phase(session)
        verify_bound_credential(session)  # a revoked session is 401 before the owner gate
        user = session.get(User, username)
        if (
            user is None
            or user.disabled
            or (phase == authz.POLICY_PHASE_LEGACY and user.role != "admin")
            or (phase == authz.POLICY_PHASE_COMPAT and (user.role != "admin" or not user.budget_owner))
            or (phase == authz.POLICY_PHASE_CUSTOM and not user.budget_owner)
        ):
            raise BudgetStoreError("Bank connection requires an existing enabled admin owner")

    def configure(self, config):
        configured_connections = {item.id for item in config.connections}
        configured_accounts = {
            (item.owner, item.id, identity_hash)
            for item in config.connections
            for identity_hash in item.accounts
        }
        with self.transaction() as session:
            # Retire absent rows without invalidating budget projections for unchanged configuration.
            for row in session.scalars(select(Connection).where(Connection.enabled.is_(True))):
                if row.id not in configured_connections:
                    row.enabled = False
            for row in session.scalars(select(Account).where(Account.configured.is_(True))):
                if (row.owner, row.connection_id, row.identification_hash) not in configured_accounts:
                    row.configured = False
            for item in config.connections:
                self._owner(session, item.owner)
                row = session.get(Connection, item.id)
                identity = (item.owner, config.application_id, item.bank_name, item.country)
                if row is None:
                    row = Connection(id=item.id, owner=item.owner, application_id=config.application_id,
                                     bank_name=item.bank_name, country=item.country, enabled=True,
                                     next_attempt=0, failures=0)
                    session.add(row)
                    session.flush()
                elif (row.owner, row.application_id, row.bank_name, row.country) != identity:
                    raise BudgetStoreError("Bank connection identity cannot be reassigned")
                row.enabled = True
                for identity_hash in item.accounts:
                    self._configure_account(session, item, identity_hash)
            prune_orphan_credit_limits(session)
            prune_orphan_credit_limits(session, LEDGER_COVERAGE_META_PREFIX)
            prune_orphan_credit_limits(session, HOLDER_META_PREFIX)

    @staticmethod
    def _configure_account(session, item, identity_hash):
        account = session.scalar(select(Account).where(Account.owner == item.owner,
                                                       Account.identification_hash == identity_hash))
        if account is None:
            account = Account(id=str(uuid.uuid4()), owner=item.owner, connection_id=item.id,
                              identification_hash=identity_hash, enabled=False, configured=True, balances_json="[]")
            session.add(account)
            session.flush()
        elif account.connection_id != item.id:
            raise BudgetStoreError("An account may belong to only one connection per owner")
        account.configured = True
        for operation in OPERATIONS:
            BudgetStore._component(session, account.id, operation)

    @staticmethod
    def _component(session, account_id, operation):
        row = session.get(Component, (account_id, operation))
        if row is None:
            row = Component(account_id=account_id, operation=operation, failures=0, next_attempt=0)
            session.add(row)
            session.flush()
        return row

    def _account_dict(self, account, connection, *, session=None):
        return {"id": account.id, "connection": account.connection_id, "configured": account.configured,
                "selected": account.enabled,
                "active": (account.enabled and account.configured and not account.closed and connection.enabled
                           and not connection.paused),
                "paused": connection.paused, "control_version": account.control_version,
                "kind": account.kind, "kind_confirmed_at": account.kind_confirmed_at,
                "kind_confirmed_by": account.kind_confirmed_by,
                "kind_confirmation_origin": account.kind_confirmation_origin}

    def accounts(self, owner):
        """Owner-scoped control metadata, without financial records or hashes."""
        with self.sessions() as session:
            session.execute(text("BEGIN"))
            self._owner(session, owner)
            rows = session.execute(select(Account, Connection).join(Connection).where(
                Account.owner == owner, Connection.owner == owner).order_by(Account.id))
            return [{**self._account_dict(account, connection, session=session), "closed": account.closed}
                    for account, connection in rows]

    @staticmethod
    def _actor(actor, origin, *, owner=None):
        if (not isinstance(actor, str) or not actor.strip() or len(actor) > 128
                or any(ord(c) < 32 or ord(c) == 127 for c in actor) or origin not in ("operator", "web")
                or (origin == "web" and actor != owner)):
            raise BudgetStoreError("Invalid account control actor or origin")

    def _owned_account(self, session, owner, account_id):
        self._owner(session, owner)
        if not isinstance(account_id, str) or not account_id:
            raise BudgetNotFound()
        account = session.get(Account, account_id)
        if account is None or account.owner != owner:
            raise BudgetNotFound()
        connection = session.get(Connection, account.connection_id)
        if connection is None or connection.owner != owner:
            raise BudgetNotFound()
        return account, connection

    def _owned_connection(self, session, owner, connection_id):
        self._owner(session, owner)
        if not isinstance(connection_id, str) or not connection_id:
            raise BudgetNotFound()
        connection = session.get(Connection, connection_id)
        if connection is None or connection.owner != owner:
            raise BudgetNotFound()
        return connection

    def _connection_dict(self, connection):
        return {"id": connection.id, "enabled": connection.enabled, "paused": connection.paused,
                "background_enabled": connection.background_enabled, "attention": connection.attention,
                "control_version": connection.control_version, "bank_name": connection.bank_name,
                "country": connection.country, "valid_until": connection.valid_until,
                "renewal_due": connection.valid_until is not None and connection.valid_until - self.clock() <= 604800,
                "last_attempt": connection.last_attempt, "last_success": connection.last_success,
                "last_error": connection.last_error}

    @staticmethod
    def _check_version(row, expected, changed, current, origin):
        if expected is None:
            if origin == "web":
                raise BudgetControlConflict(current)
            return
        if type(expected) is not int or expected < 1:
            raise BudgetStoreError("Invalid budget control version")
        if expected != row.control_version and changed:
            raise BudgetControlConflict(current)

    def _audit(self, session, account, actor, origin, field, old, new):
        session.add(AccountAudit(account_id=account.id, owner=account.owner, actor=actor, origin=origin,
                                 field=field, old_value_json=_json(old), new_value_json=_json(new),
                                 changed_at=self.clock()))

    def set_account_selected(self, owner, account_id, selected, *, actor, origin="operator", expected_version=None):
        """Explicit owner selection; allowlist reconciliation cannot override it."""
        self._actor(actor, origin, owner=owner)
        if type(selected) is not bool:
            raise BudgetStoreError("Account selection must be a boolean")
        with self.transaction() as session:
            account, connection = self._owned_account(session, owner, account_id)
            changed = account.enabled != selected
            self._check_version(account, expected_version, changed,
                                self._account_dict(account, connection, session=session), origin)
            if selected and not (account.configured and connection.enabled):
                raise BudgetStoreError("Bank account is outside the configured allowlist")
            if changed:
                self._audit(session, account, actor, origin, "selected", account.enabled, selected)
                account.enabled = selected
                account.control_version += 1
            return {**self._account_dict(account, connection, session=session), "changed": changed}

    @staticmethod
    def _in_consent(session, account, connection) -> bool:
        """Whether the bank's consent contains the account. A session outside Hestia doesn't say, so it counts as yes."""
        if connection.active_consent_id is None:
            return True
        consent = session.get(Consent, connection.active_consent_id)
        return consent is None or account.identification_hash in json.loads(consent.metadata_json)["account_hashes"]

    def set_account_closed(self, owner, account_id, closed, *, actor, origin="operator"):
        """Mark an account that no longer exists at the bank.

        A closed account keeps its selection, so its history stays in the reports. It is never fetched, never stale,
        and owes nothing. It can't be opened again while the bank's consent leaves it out: reading it would fail, and
        that pauses the whole connection.
        """
        self._actor(actor, origin, owner=owner)
        if type(closed) is not bool:
            raise BudgetStoreError("Account closure must be a boolean")
        with self.transaction() as session:
            account, connection = self._owned_account(session, owner, account_id)
            changed = account.closed != closed
            if changed and not closed and not self._in_consent(session, account, connection):
                raise BudgetStoreError("The bank's consent doesn't contain this account. Renew the consent with this "
                                       "account first, then open it again")
            if changed:
                self._audit(session, account, actor, origin, "closed", account.closed, closed)
                account.closed = closed
                account.control_version += 1
            return {**self._account_dict(account, connection, session=session), "closed": account.closed,
                    "changed": changed}

    def confirm_account_kind(self, owner, account_id, kind, *, actor, origin="operator", expected_version=None):
        """Record an explicit confirmation without selecting or moving history."""
        self._actor(actor, origin, owner=owner)
        if not isinstance(kind, str) or kind not in ACCOUNT_KINDS:
            raise BudgetStoreError("Unknown account kind")
        with self.transaction() as session:
            account, connection = self._owned_account(session, owner, account_id)
            changed = account.kind != kind or account.kind_confirmed_at is None
            self._check_version(account, expected_version, changed,
                                self._account_dict(account, connection, session=session), origin)
            if changed:
                old = {"kind": account.kind, "confirmed": account.kind_confirmed_at is not None}
                self._audit(session, account, actor, origin, "kind", old, {"kind": kind, "confirmed": True})
                account.kind, account.kind_confirmed_at = kind, self.clock()
                account.kind_confirmed_by, account.kind_confirmation_origin = actor, origin
                account.control_version += 1
                if kind != "credit_card":
                    existing_limit = session.get(AppMeta, credit_limit_meta_key(account.id))
                    if existing_limit is not None:
                        session.delete(existing_limit)
            return {**self._account_dict(account, connection, session=session), "changed": changed}

    def set_account_credit_limit(self, owner, account_id, credit_limit, *, actor, origin="operator",
                                 expected_version=None):
        """Set or clear an owner-configured credit limit and currency without logging amounts in audit."""
        self._actor(actor, origin, owner=owner)
        canonical = parse_credit_limit(credit_limit, allow_none=True)
        with self.transaction() as session:
            account, connection = self._owned_account(session, owner, account_id)
            current = load_account_credit_limit(session, account.id)
            changed = current != canonical
            self._check_version(account, expected_version, changed,
                                self._account_dict(account, connection, session=session), origin)
            if account.kind != "credit_card" or account.kind_confirmed_at is None:
                raise BudgetStoreError("Credit limit requires a confirmed credit card account")
            if canonical is not None:
                allowed = observed_balance_currencies(account, balance_type="ITAV") or observed_balance_currencies(account)
                if allowed and canonical["currency"] not in allowed:
                    raise BudgetStoreError("Credit limit currency does not match observed balance currencies")
            if changed:
                self._audit(session, account, actor, origin, "credit_limit",
                            {"configured": current is not None}, {"configured": canonical is not None})
                key = credit_limit_meta_key(account.id)
                existing = session.get(AppMeta, key)
                if canonical is None:
                    session.delete(existing)
                elif existing is None:
                    session.add(AppMeta(key=key, value=_json(canonical)))
                else:
                    existing.value = _json(canonical)
                account.control_version += 1
            return {**self._account_dict(account, connection, session=session),
                    "credit_limit": canonical, "changed": changed}

    def set_account_holder(self, owner, account_id, holder, *, actor, origin="operator", expected_version=None):
        """Say whose account it is: a person by name, joint, or ``None`` to clear it."""
        self._actor(actor, origin, owner=owner)
        canonical = None if holder is None else parse_holder(holder)
        if holder is not None and canonical is None:
            raise BudgetStoreError("Invalid account holder")
        with self.transaction() as session:
            account, connection = self._owned_account(session, owner, account_id)
            key = holder_meta_key(account.id)
            current = load_holders(session, [account.id]).get(account.id)
            changed = current != canonical
            self._check_version(account, expected_version, changed,
                                self._account_dict(account, connection, session=session), origin)
            if changed:
                self._audit(session, account, actor, origin, "holder", current, canonical)
                if canonical is None:
                    session.delete(session.get(AppMeta, key))
                else:
                    session.merge(AppMeta(key=key, value=_json(canonical)))
                account.control_version += 1
            return {**self._account_dict(account, connection, session=session), "holder": canonical, "changed": changed}

    def set_connection_paused(self, owner, connection_id, paused, *, actor, origin="operator", expected_version=None):
        self._actor(actor, origin, owner=owner)
        if type(paused) is not bool:
            raise BudgetStoreError("Connection pause must be a boolean")
        with self.transaction() as session:
            connection = self._owned_connection(session, owner, connection_id)
            changed = connection.paused != paused
            self._check_version(connection, expected_version, changed, self._connection_dict(connection), origin)
            if changed:
                session.add(ConnectionAudit(connection_id=connection.id, owner=owner, actor=actor, origin=origin,
                                             field="paused", old_value_json=_json(connection.paused),
                                             new_value_json=_json(paused), changed_at=self.clock()))
                connection.paused = paused
                connection.control_version += 1
            return {**self._connection_dict(connection), "changed": changed}

    @staticmethod
    def _selected_hashes(session, connection_id, owner):
        return set(session.scalars(select(Account.identification_hash).where(
            Account.connection_id == connection_id, Account.owner == owner, Account.enabled, Account.configured,
            Account.closed.is_(False))))

    def selected_hashes(self, connection_id, owner):
        with self.sessions() as session:
            session.execute(text("BEGIN"))
            self._owner(session, owner)
            row = session.get(Connection, connection_id)
            if row is None or row.owner != owner or not row.enabled or row.paused:
                return set()
            return self._selected_hashes(session, connection_id, owner)

    def acquisition_version(self, connection_id, owner, *, expected_version=None, expected_selection=None):
        """A pause/resume or account-selection change invalidates work begun at an earlier state."""
        with self.sessions() as session:
            session.execute(text("BEGIN"))
            connection = self._owned_connection(session, owner, connection_id)
            if connection.paused or (expected_version is not None and connection.control_version != expected_version):
                raise BudgetPausedError("Bank acquisition control changed")
            if (expected_selection is not None
                    and self._selected_hashes(session, connection_id, owner) != set(expected_selection)):
                raise BudgetPausedError(_SELECTION_CHANGED)
            return connection.control_version

    def start_attempt(self, connection_id):
        """Reserve quota BEFORE HTTP; a crash cannot cause an immediate duplicate fetch."""
        now = self.clock()
        with self.transaction() as session:
            row = session.get(Connection, connection_id)
            if row is None or not row.enabled:
                raise BudgetStoreError("Unknown or disabled bank connection")
            if row.paused:
                raise BudgetPausedError("Bank connection is paused")
            self._owner(session, row.owner)
            selected = session.scalar(select(func.count()).select_from(Account).where(
                Account.connection_id == connection_id, Account.owner == row.owner, Account.enabled, Account.configured,
                Account.closed.is_(False)))
            if not selected or row.next_attempt > now:
                return False
            row.last_attempt, row.next_attempt = now, now + 43200
            return True

    def start_component_attempt(self, connection_id, identity_hash, operation, *, attempt_id):
        """Persist an in-flight marker in a short transaction BEFORE endpoint HTTP."""
        if operation not in OPERATIONS or not isinstance(attempt_id, str) or not attempt_id:
            raise BudgetStoreError("Invalid component acquisition")
        now = self.clock()
        with self.transaction() as session:
            connection = session.get(Connection, connection_id)
            if connection is None or not connection.enabled:
                raise BudgetStoreError("Unknown or disabled bank connection")
            if connection.paused:
                raise BudgetPausedError("Bank connection is paused")
            self._owner(session, connection.owner)
            account = session.scalar(select(Account).where(
                Account.connection_id == connection_id, Account.owner == connection.owner,
                Account.identification_hash == identity_hash, Account.configured, Account.enabled,
                Account.closed.is_(False)))
            if account is None:
                raise BudgetStoreError(_SELECTION_CHANGED)
            row = self._component(session, account.id, operation)
            if row.lease_until is not None and row.lease_until > now:
                return False
            row.last_attempt, row.attempt_id, row.lease_until = now, attempt_id, now + 900
            row.next_attempt = max(row.next_attempt, connection.next_attempt)
            account.last_attempt = now
            return True

    def record_failure(self, connection_id, code, *, attempt_id=None, diagnostic=None):
        # Do not persist arbitrary exception strings, provider bodies or identifiers.
        safe_code = safe_error(code)
        with self.transaction() as session:
            row = session.get(Connection, connection_id)
            row.failures += 1
            row.last_error = safe_code
            set_diagnostic(row, diagnostic)
            if safe_code in ATTENTION:
                row.attention = safe_code
            # Keep the 12-hour pre-HTTP quota reservation, including after a crash
            # or partial fetch. A later explicit run safely retries after restart.
            row.next_attempt = max(row.next_attempt, self.clock() + 21600)
            if attempt_id is not None:
                accounts = select(Account.id).where(Account.connection_id == connection_id)
                for component in session.scalars(select(Component).where(
                        Component.account_id.in_(accounts), Component.attempt_id == attempt_id)):
                    self._component_error(component, safe_code, diagnostic)

    def release_round(self, connection_id, attempt_id):
        """Release only this round's markers; immutable debits and floors survive."""
        with self.transaction() as session:
            accounts = select(Account.id).where(Account.connection_id == connection_id)
            for component in session.scalars(select(Component).where(
                    Component.account_id.in_(accounts), Component.attempt_id == attempt_id)):
                component.attempt_id, component.lease_until = None, None

    def _snapshot_accounts(self, session, connection, snapshot, *, expected_selection=None):
        self._owner(session, connection.owner)
        accounts = {a.identification_hash: a for a in session.scalars(select(Account).where(
            Account.connection_id == connection.id, Account.owner == connection.owner, Account.enabled, Account.configured,
            Account.closed.is_(False)))}
        if expected_selection is not None and set(accounts) != set(expected_selection):
            raise BudgetPausedError(_SELECTION_CHANGED)
        observations = (*snapshot.accounts, *snapshot.errors)
        if (len(observations) != len(accounts)
                or {a.identification_hash for a in observations} != set(accounts)):
            raise BudgetStoreError(_SELECTION_CHANGED)
        return accounts

    def _plan_snapshot_unlocked(self, connection_id, prepared, now, window):
        with self.sessions() as session:
            session.execute(text("BEGIN"))
            connection = session.get(Connection, connection_id)
            if connection is None:
                return None, None, {}
            stamp = _projection_stamp(session, connection.owner)
            plans = {}
            for account_id, id_hash in session.execute(
                select(Account.id, Account.identification_hash).where(
                    Account.connection_id == connection_id, Account.owner == connection.owner,
                    Account.enabled, Account.configured, Account.closed.is_(False),
                )
            ):
                obs_prep = prepared.get(id_hash)
                if obs_prep is not None:
                    plans[account_id] = _plan_account_import(session, account_id, obs_prep, now, window)
            return connection.owner, stamp, plans

    def commit_snapshot(self, connection_id, snapshot, *, attempt_id=None, expected_version=None,
                        expected_selection=None):
        window = _snapshot_window(snapshot)
        now = self.clock()
        prepared = _prepare_observations(snapshot.accounts)
        planned_owner, planned_stamp, plans = self._plan_snapshot_unlocked(connection_id, prepared, now, window)
        with self.transaction() as session:
            row = session.get(Connection, connection_id)
            if row is None or not row.enabled:
                raise BudgetStoreError("Unknown or disabled bank connection")
            if row.paused or (expected_version is not None and row.control_version != expected_version):
                raise BudgetPausedError("Bank connection is paused")
            accounts = self._snapshot_accounts(session, row, snapshot, expected_selection=expected_selection)
            if snapshot.valid_until <= now:
                raise BudgetStoreError("Bank session has expired")
            stale_plan = planned_owner != row.owner or planned_stamp != _projection_stamp(session, row.owner)
            for error in snapshot.errors:
                if error.code != "limit_exceeded":
                    raise BudgetStoreError("Invalid global acquisition failure")
                account = accounts[error.identification_hash]
                # A global resource cap can skip an account without any HTTP.
                account.last_error = safe_error(error.code)
            completed, errors = 0, len(snapshot.errors)
            for observation in snapshot.accounts:
                account = accounts[observation.identification_hash]
                obs_prep = prepared[observation.identification_hash]
                plan = (_plan_account_import(session, account.id, obs_prep, now, window)
                        if stale_plan else plans[account.id])
                good, bad = self._import_account(session, account, observation, now, attempt_id, window,
                                                 obs_prep=obs_prep, tx_plan=plan.transactions)
                completed += good
                errors += bad
                if obs_prep.metadata is not None:
                    apply_planned_bank_metadata(session, account.id, obs_prep.metadata, plan.metadata,
                                                source="api", observed_at=now)
            row.valid_until = snapshot.valid_until
            codes = {safe_error(getattr(observation, op + "_error")) for observation in snapshot.accounts
                     for op in OPERATIONS if getattr(observation, op + "_error", None) is not None}
            if codes & ATTENTION:
                # Central, so the CLI and every worker stop unattended retries alike.
                row.attention = min(codes & ATTENTION)
            elif completed:
                row.attention = None
            if errors:
                row.failures += 1
                row.last_error = "partial_data" if completed else "account_errors"
                set_diagnostic(row)  # The component rows carry the per-request diagnostics.
            elif completed:
                succeeded = self._components_succeeded_at(session, (account.id for account in accounts.values()))
                if succeeded is not None:
                    row.last_success = succeeded if row.last_success is None else max(row.last_success, succeeded)
                    row.failures, row.last_error = 0, None
                    set_diagnostic(row)
            reconcile_transfers(session, row.owner, now)
            # Comparing the receipt links is slow, so it follows without the write lock. The mark survives a crash.
            # The waits start again with each import, but a problem stays visible until a check succeeds.
            mark = RECEIPT_LINKS_META_PREFIX + row.owner, _json({
                "id": str(uuid.uuid4()), "failures": 0, "failed_at": None,
                "shown": link_check_failing(session, row.owner)})
            session.merge(AppMeta(key=mark[0], value=mark[1]))
        self._check_receipt_links(*mark)

    def check_receipt_links(self):
        """Finish the link checks that saved snapshots still need after a crash or a failure, once they are due."""
        with self.sessions() as session:
            marks = session.execute(select(AppMeta.key, AppMeta.value).where(
                AppMeta.key.startswith(RECEIPT_LINKS_META_PREFIX, autoescape=True))).all()
        for key, value in marks:
            if not _link_check_waits(value, self.clock()):
                self._check_receipt_links(key, value)

    def _check_receipt_links(self, key, value):
        owner = key.removeprefix(RECEIPT_LINKS_META_PREFIX)
        try:
            with self.sessions() as session:
                session.execute(text("BEGIN"))
                outdated = outdated_receipt_links(session, owner)
            while True:
                batch, outdated = outdated[:RECEIPT_LINK_BATCH], outdated[RECEIPT_LINK_BATCH:]
                with self.transaction() as session:
                    # Compared again on the current rows, so a change made since the scan always wins.
                    reconcile_receipt_links(session, owner, self.clock(), batch)
                    if not outdated:
                        # A newer snapshot has replaced the value and needs its own check.
                        session.execute(delete(AppMeta).where(AppMeta.key == key, AppMeta.value == value))
                        return
                time.sleep(WRITE_PAUSE)
        except Exception as exc:
            # The snapshot is saved, so its caller must not see this as a failed import. The mark stays, and a
            # later job round or sync checks the links again.
            log.warning("Receipt link check postponed (%s)", type(exc).__name__)
            self._count_link_failure(key, value)

    def _count_link_failure(self, key, value):
        state = _link_check_state(value)
        failures = state["failures"] + 1
        state |= {"failures": failures, "failed_at": self.clock(),
                  "shown": state["shown"] or failures >= RECEIPT_LINK_FAILURES_SHOWN}
        # If the database is too busy even for this, the failure isn't counted and the next idle round tries again.
        with suppress(Exception), self.transaction() as session:
            # The mark of a newer snapshot has another value and stays as it is.
            mark = update(AppMeta).where(AppMeta.key == key, AppMeta.value == value)
            session.execute(mark.values(value=_json(state)))

    @staticmethod
    def _components_succeeded_at(session, account_ids):
        stamps = []
        for account_id in account_ids:
            for operation in OPERATIONS:
                component = session.get(Component, (account_id, operation))
                if (component is None or component.last_success is None
                        or component.last_error is not None or component.attempt_id is not None):
                    return None
                stamps.append(component.last_success)
        return min(stamps)

    @staticmethod
    def _component_error(component, code, diagnostic=None):
        component.last_error = code
        set_diagnostic(component, diagnostic)
        component.failures += 1
        component.attempt_id, component.lease_until = None, None

    def _apply_component(self, session, account, observation, operation, now, attempt_id, *,
                         balances_json=None, tx_plan=None):
        data = getattr(observation, operation)
        error = getattr(observation, operation + "_error", None)
        if data is None and error is None:
            return 0, 0
        if data is not None and error is not None:
            raise BudgetStoreError("Ambiguous component result")
        component = self._component(session, account.id, operation)
        if attempt_id is not None and component.attempt_id != attempt_id:
            foreign_active = (component.attempt_id is not None
                              and (component.lease_until is None or component.lease_until > now))
            if error != "limit_exceeded" or foreign_active:
                raise BudgetStoreError("Component acquisition reservation changed")
        if attempt_id is None:
            component.last_attempt = now
        if error is not None:
            self._component_error(component, safe_error(error), getattr(observation, operation + "_diagnostic", None))
            return 0, 1
        if operation == "balances":
            account.balances_json = balances_json
            record_day(session, account.id, data, now)
        else:
            _apply_transaction_plan(session, tx_plan)
        component.last_success, component.last_error, component.failures = now, None, 0
        set_diagnostic(component)
        component.attempt_id, component.lease_until = None, None
        return 1, 0

    @staticmethod
    def _record_ledger_coverage(session, account_id, observation, saved, now, window):
        key = ledger_coverage_meta_key(account_id)
        if (saved["balances"] and saved["transactions"]
                and getattr(observation, "transactions_after_balances", False) and window is not None):
            coverage = {"balances_at": now, "transactions_at": now, "date_from": window[0], "date_to": window[1]}
            session.merge(AppMeta(key=key, value=_json(coverage)))
        elif saved["balances"] or saved["transactions"]:
            existing = session.get(AppMeta, key)
            if existing is not None:
                session.delete(existing)

    def _import_account(self, session, account, observation, now, attempt_id, window=None, *,
                        obs_prep: _PreparedObservation, tx_plan: _TransactionPlan | None):
        results = [
            self._apply_component(session, account, observation, operation, now, attempt_id,
                                  balances_json=obs_prep.balances_json, tx_plan=tx_plan)
            for operation in OPERATIONS
        ]
        saved = {operation: good == 1 for operation, (good, _) in zip(OPERATIONS, results)}
        self._record_ledger_coverage(session, account.id, observation, saved, now, window)
        completed = sum(good for good, _ in results)
        errors = sum(bad for _, bad in results)
        if completed or errors:
            if attempt_id is None:
                account.last_attempt = now
            failures = [(op, self._component(session, account.id, op).last_error) for op in OPERATIONS]
            failures = [(op, code) for op, code in failures if code is not None]
            account.last_error = ("component_errors" if len(failures) == 2 else
                                  failures[0][0] + "_" + failures[0][1] if failures else None)
        if completed and not errors:
            observed = self._components_succeeded_at(session, (account.id,))
            if observed is not None:
                account.observed_at = observed if account.observed_at is None else max(account.observed_at, observed)
        return completed, errors

    def import_snapshot(self, config, snapshot):
        """Add offline history without touching API state or scheduling."""
        item = next((c for c in config.connections if c.id == snapshot.connection_id), None)
        if item is None or snapshot.identification_hash not in item.accounts:
            raise BudgetStoreError("Import requires an explicitly selected bank account")
        with self.transaction() as session:
            self._owner(session, item.owner)
            account = self._offline_account(session, config, item, snapshot.identification_hash)
            metadata = {}
            if snapshot.metadata is not None:
                try:
                    state = apply_account_metadata(session, account.id, snapshot.metadata, now=self.clock())
                    metadata = {"metadata": {"state": state, "product_rejected": int(snapshot.metadata.product_rejected)}}
                except BudgetMetadataError as exc:
                    raise BudgetStoreError("Invalid account display metadata: " + exc.code) from None
            batch = session.scalar(select(ImportBatch).where(ImportBatch.fingerprint == snapshot.digest))
            if batch is not None:
                if batch.account_id != account.id:
                    raise BudgetStoreError("Offline import identity mismatch")
                report = {**json.loads(batch.report_json), "duplicate": True}
                report.update(dict.fromkeys(_IMPORT_OUTCOMES, 0))
                bank = apply_bank_metadata(session, account.id, getattr(snapshot, "bank_metadata", None),
                                           source="offline_import", observed_at=snapshot.fetched_at)
                if bank is not None:
                    metadata["bank_metadata"] = bank
                reconcile_transfers(session, item.owner, self.clock())
                reconcile_receipt_links(session, item.owner, self.clock())
                return {**report, **metadata}
            self._restore_api_conflicts(session, account.id)
            batch = ImportBatch(id=str(uuid.uuid4()), fingerprint=snapshot.digest,
                                account_id=account.id, fetched_at=snapshot.fetched_at,
                                imported_at=self.clock(), balances_json=(None if snapshot.balances is None
                                                                         else _json(snapshot.balances)), report_json="{}")
            session.add(batch)
            session.flush()
            report = {"batch_id": batch.id, "duplicate": False, **dict.fromkeys(_IMPORT_OUTCOMES, 0)}
            references = Counter(filter(None, map(_ledger_reference, snapshot.transactions)))
            for tx in snapshot.transactions:
                ref = _ledger_reference(tx)
                conflict = ref is not None and references[ref] > 1
                action, reason = self._offline_transaction(session, account.id, tx, conflict, snapshot.fetched_at)
                if action is not None:
                    report[action] += 1
                if action == "preserved_api" and reason is None:
                    report["duplicates_of_api"] += 1
                if reason is not None:
                    session.add(ImportUnresolved(batch_id=batch.id, ordinal=report["unresolved"],
                                                 reason=reason, payload_json=_json(tx)))
                    report["unresolved"] += 1
            batch.report_json = _json(report)
            if report["inserted"] or report["updated"] or report["unresolved"]:
                existing_coverage = session.get(AppMeta, ledger_coverage_meta_key(account.id))
                if existing_coverage is not None:
                    session.delete(existing_coverage)
            bank = apply_bank_metadata(session, account.id, getattr(snapshot, "bank_metadata", None),
                                       source="offline_import", observed_at=snapshot.fetched_at)
            if bank is not None:
                metadata["bank_metadata"] = bank
            reconcile_transfers(session, item.owner, self.clock())
            reconcile_receipt_links(session, item.owner, self.clock())
            return {**report, **metadata}

    @staticmethod
    def _offline_account(session, config, item, identity_hash):
        row = session.get(Connection, item.id)
        identity = (item.owner, config.application_id, item.bank_name, item.country)
        if row is None:
            row = Connection(id=item.id, owner=item.owner, application_id=config.application_id,
                             bank_name=item.bank_name, country=item.country, enabled=False,
                             next_attempt=0, failures=0)
            session.add(row)
            session.flush()
        elif (row.owner, row.application_id, row.bank_name, row.country) != identity:
            raise BudgetStoreError("Bank connection identity cannot be reassigned")
        account = session.scalar(select(Account).where(Account.owner == item.owner,
                                                       Account.identification_hash == identity_hash))
        if account is None:
            account = Account(id=str(uuid.uuid4()), owner=item.owner, connection_id=item.id,
                              identification_hash=identity_hash, enabled=False, balances_json="[]")
            session.add(account)
            session.flush()
        elif account.connection_id != item.id:
            raise BudgetStoreError("An account may belong to only one connection per owner")
        return account

    @staticmethod
    def _restore_api_conflicts(session, account_id):
        """Protect pre-0007 API conflicts that lacked a canonical placeholder."""
        rows = list(session.scalars(select(Unresolved).where(Unresolved.account_id == account_id)))
        payloads = [(row, json.loads(row.payload_json)) for row in rows]
        refs = Counter(filter(None, (_ledger_reference(tx) for _, tx in payloads)))
        for row, tx in payloads:
            ref = _ledger_reference(tx)
            if ref is not None and refs[ref] > 1 and session.get(Transaction, (account_id, ref)) is None:
                session.add(Transaction(account_id=account_id, entry_reference=ref, payload_json=row.payload_json,
                                        observed_at=row.observed_at, uncertain=True, source="api",
                                        api_observed_at=row.observed_at))
                session.flush()

    @staticmethod
    def _offline_transaction(session, account_id, tx, conflict, fetched_at):
        ref = _ledger_reference(tx)
        if ref is None:
            return None, "non_canonical"
        existing = session.get(Transaction, (account_id, ref))
        if existing is not None and (existing.source == "api" or existing.api_observed_at is not None):
            if conflict or existing.uncertain or not _matches_api_transaction(existing.payload_json, tx):
                return "preserved_api", "api_preserved"
            return "preserved_api", None
        if existing is not None and fetched_at < existing.observed_at:
            return "stale", "stale_conflict" if conflict else None
        if conflict:
            BudgetStore._offline_conflict(session, account_id, ref, tx, existing, fetched_at)
            return None, "reference_conflict"
        if existing is None:
            session.add(Transaction(account_id=account_id, entry_reference=ref, payload_json=_json(tx),
                                    observed_at=fetched_at, uncertain=False, source="offline_import"))
            session.flush()
            return "inserted", None
        return BudgetStore._update_offline(existing, tx, fetched_at)

    @staticmethod
    def _offline_conflict(session, account_id, ref, tx, existing, fetched_at):
        if existing is None:
            existing = Transaction(account_id=account_id, entry_reference=ref, payload_json=_json(tx),
                                   observed_at=fetched_at, uncertain=True, source="offline_import")
            session.add(existing)
            session.flush()
        existing.uncertain, existing.observed_at = True, fetched_at

    @staticmethod
    def _update_offline(existing, tx, fetched_at):
        if fetched_at == existing.observed_at:
            if existing.payload_json != _json(tx) or existing.uncertain:
                existing.uncertain = True
                return None, "same_time_conflict"
            return "unchanged", None
        existing.payload_json, existing.observed_at, existing.uncertain = _json(tx), fetched_at, False
        return "updated", None

    @staticmethod
    def _component_status(component, operation, account, connection, now, shared):
        success = getattr(component, "last_success", None)
        age = None if success is None else max(0, now - success)
        error = getattr(component, "last_error", None)
        if shared is NEUTRAL_SHARED:
            # A delegated read (#413, #431): no retry deadline, suspension, backoff, or error code.
            retry_at, suspended, next_attempt = None, False, 0
            connection = _DelegateConnection(connection)
        else:
            deadlines = [stamp for stamp in (getattr(component, "retry_at", None), shared["retry_at"])
                         if stamp is not None]
            retry_at = max(deadlines, default=None)
            suspended = getattr(component, "suspended", False) or shared["suspended"]
            next_attempt = max(shared["next_attempt"], getattr(component, "next_attempt", 0),
                               getattr(component, "backoff_until", 0), retry_at or 0)
        state, error = BudgetStore._component_state(component, account, connection, now,
                                                    success, age, error, next_attempt, operation, suspended)
        if shared is NEUTRAL_SHARED:
            # ``_component_state`` can replace the stored code (for example ``interrupted``).
            error = None
        return {"last_attempt": getattr(component, "last_attempt", None),
                "last_success": success, "last_error": error,
                "failures": getattr(component, "failures", 0),
                "next_attempt": next_attempt, "state": state,
                "retry_at": retry_at, "suspended": suspended,
                "stale": not account.closed and (age is None or age >= STALE_AFTER[operation]),
                "age_seconds": age, "stale_after_seconds": STALE_AFTER[operation]}

    @staticmethod
    def _component_blocked(account, connection, now):
        return (not (account.enabled and account.configured and connection.enabled) or account.closed or connection.paused
                or connection.valid_until is not None and connection.valid_until <= now
                or connection.last_error in {"authorization", "invalid_session", "expired_session", "session_mismatch"})

    @staticmethod
    def _component_state(component, account, connection, now, success, age, error, next_attempt, operation, suspended=False):
        if suspended or BudgetStore._component_blocked(account, connection, now):
            return "blocked", error
        if getattr(component, "attempt_id", None) is not None:
            lease = component.lease_until
            return ("running", error) if lease is not None and lease > now else ("error", "interrupted")
        if error is not None:
            return "error", error
        if next_attempt > now:
            return "deferred", None
        if success is None:
            return "never", None
        return ("ready" if age >= STALE_AFTER[operation] else "ok"), None

    def _account_status(self, session, account, connection, now, shared):
        return {"id": account.id, "enabled": account.enabled, "configured": account.configured,
                "control_version": account.control_version, "paused": connection.paused,
                "kind": account.kind, "kind_confirmed_at": account.kind_confirmed_at,
                "last_attempt": account.last_attempt, "last_success": account.observed_at,
                # Account codes embed the component code (``transactions_rate_limit``) (#431).
                "last_error": None if shared is NEUTRAL_SHARED else account.last_error,
                "components": {op: self._component_status(session.get(Component, (account.id, op)),
                                                           op, account, connection, now, shared) for op in OPERATIONS}}

    def status(self, *, owner=None):
        now = self.clock()
        with self.sessions() as session:
            session.execute(text("BEGIN"))
            store_sql.auth_session_phase(session)
            authz.require_supported_policy_phase(session)
            return self._status_rows(session, owner, now)

    def _shared_state(self, session, connection):
        from .scheduler import shared_state

        return shared_state(session, connection)

    def _status_rows(self, session, owner, now):
        query = select(Connection).order_by(Connection.id)
        if owner is not None:
            query = query.where(Connection.owner == owner)
        result = []
        for row in session.scalars(query):
            shared = self._shared_state(session, row)
            accounts = select(Account.id).where(Account.connection_id == row.id, Account.owner == row.owner)
            selected = session.scalar(select(func.count()).select_from(Account).where(
                Account.connection_id == row.id, Account.owner == row.owner, Account.enabled, Account.configured,
                Account.closed.is_(False)))
            configured = session.scalar(select(func.count()).select_from(Account).where(
                Account.connection_id == row.id, Account.owner == row.owner, Account.configured))
            canonical = session.scalar(select(func.count()).select_from(Transaction).where(
                Transaction.account_id.in_(accounts), Transaction.uncertain.is_(False)))
            uncertain = session.scalar(select(func.count()).select_from(Transaction).where(
                Transaction.account_id.in_(accounts), Transaction.uncertain.is_(True)))
            unresolved = session.scalar(select(func.count()).select_from(Unresolved).where(
                Unresolved.account_id.in_(accounts)))
            imports = select(ImportBatch.id).where(ImportBatch.account_id.in_(accounts))
            import_count = session.scalar(select(func.count()).select_from(ImportBatch).where(
                ImportBatch.account_id.in_(accounts)))
            import_unresolved = session.scalar(select(func.count()).select_from(ImportUnresolved).where(
                ImportUnresolved.batch_id.in_(imports)))
            imported = session.scalar(select(func.count()).select_from(Transaction).where(
                Transaction.account_id.in_(accounts), Transaction.source == "offline_import",
                Transaction.uncertain.is_(False)))
            result.append({"connection": row.id, "owner": row.owner, "enabled": row.enabled,
                               "paused": row.paused, "control_version": row.control_version,
                           "selection_policy_version": 2, "configured_accounts": configured,
                           "selected_accounts": selected, "transactions": canonical, "unresolved": unresolved,
                           "uncertain_transactions": uncertain,
                           "offline_imports": import_count, "offline_transactions": imported,
                           "offline_unresolved": import_unresolved,
                           "last_attempt": row.last_attempt, "last_success": row.last_success,
                           # A 429 backoff lands in next_attempt; a delegated read gets 0 (#413).
                           # The connection error code (429 or consent) is owner-only too (#431).
                           "next_attempt": 0 if shared is NEUTRAL_SHARED else row.next_attempt,
                           "last_error": None if shared is NEUTRAL_SHARED else row.last_error,
                           "failures": row.failures, "valid_until": row.valid_until,
                           # A delegated read omits the owner's request-limit state (#413).
                           **({} if shared is NEUTRAL_SHARED else {"request_limits": shared}),
                           "renewal_due": row.valid_until is not None and row.valid_until - now <= 604800,
                           "accounts": [self._account_status(session, account, row, now, shared)
                                        for account in session.scalars(select(Account).where(
                                            Account.connection_id == row.id, Account.owner == row.owner).order_by(Account.id))]})
        return result
