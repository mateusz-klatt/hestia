"""Owner-selected, exact spending projections; read-only SQLite snapshots.

The same snapshot digest fences rule previews and encrypted pagination. Transfer
matching always precedes period filtering; only current, accepted pairs affect
totals. No configuration, provider, file, credential-loading or acquisition operation runs here.
Counterparty digests use only the dedicated rule key loaded by the store.

Reads memoise the projection in process memory under a digest of its source rows.
An unchanged SQLite revision skips the digest scan on the same connection. Authorization
is checked before every lookup; writes always recompute.
"""
from __future__ import annotations

import base64
from calendar import monthrange
from collections import Counter, OrderedDict, defaultdict
import contextvars
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
import hashlib
import hmac
import json
import math
import os
import re
import threading

from cryptography.exceptions import InvalidTag
from sqlalchemy import and_, case, delete, func, or_, select, text, tuple_
from sqlalchemy.orm import aliased

from .. import authz, db
from . import account_label as account_label_mod
from . import analytics_core as core
from . import cashflow as cashflow_mod
from . import device_token
from . import ingress_credential
from . import forecast as forecast_mod
from . import loans as loans_mod
from . import money as money_mod
from . import money_flow as money_flow_mod
from . import month_budget as month_budget_mod
from . import in_transit as in_transit_mod
from . import month_forecast as month_forecast_mod
from . import month_result as month_result_mod
from . import owner_inbox as inbox_mod
from . import quarantine as quarantine_mod
from . import savings_runway as savings_runway_mod
from . import uncategorised as uncategorised_mod
from .analytics_core import AnalyticsError
from .account_holder import load_holders
from .analytics_store import BudgetAnalyticsStore, _CATEGORY_LIMIT_FIELDS, _dict
from .bank_metadata import exchange_evidence
from .client import _reject_constant, _unique_error_fields
from .config import BudgetConfigError
from .loan_references import bank_loan_debit_kind, loan_debit_kind, loan_reference_candidates, normalized_loan_label
from .mortgage_reminders import MAX_PAID_MONTHS, MAX_SCHEDULES, MortgageInputError, MortgageSchedule
from .receipt_parser import redact_digit_field
from .store import BudgetStoreError, load_credit_limits, load_ledger_coverages, observed_balance_currencies
from .views import BudgetAccessDenied, BudgetHTTPStore, BudgetUsersBackendRequired

MAX_ROWS = 100_000
MAX_EDGES = 100_000
MAX_RECURRING_HINTS = 200
MAX_RECURRING_EVIDENCE = 24
CURSOR_TTL = 900
MAX_CURSOR = 8192
_DATA_ERROR = "budget_analytics_data_error"
_LIMIT_ERROR = "budget_analytics_limit"
_DOMAIN = b"hestia/budget/analytics/cursor/v1"
_PAYLOAD_FIELDS = ("amount", "currency", "credit_debit_indicator", "status", "booking_date", "value_date",
                   "transaction_date", "remittance_information")
_METADATA_FIELDS = frozenset({"creditor_name", "debtor_name", "creditor_accounts", "debtor_accounts", "mcc"})
_KINDS = frozenset({"expense", "income", "refund", "excluded", "unclassified_credit", "transfer"})
_RULE_MATCH_MEMO_ENTRIES = 16384
CACHE_ENTRIES = 4
_cache = OrderedDict()
_row_cache = OrderedDict()
_cache_lock = threading.Lock()
# One analytics read at a time: CPU-bound reads only interleave under the GIL, and their many short
# SQLite calls then wait for each other's switch interval. Taken before the read transaction opens.
_read_lock = threading.Lock()
_TOTAL_FIELDS = ("gross_debits", "gross_credits", "expenses", "income", "refunds", "unclassified_credit",
                 "excluded_debits", "excluded_credits", "transfer_debits", "transfer_credits")


def _json(raw, expected=dict):
    try:
        value = json.loads(raw, object_pairs_hook=_unique_error_fields, parse_constant=_reject_constant)
        if not isinstance(value, expected):
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        raise AnalyticsError() from None
    return value


def _entity(row):
    return {column.name: getattr(row, column.name) for column in row.__table__.columns if column.name != "owner"}


def _semantic(value):
    return {key: item for key, item in value.items() if key not in ("created_at", "updated_at")}


def _payload(raw):
    value = _json(raw)
    fingerprint = core.financial_fingerprint(value)
    descriptions = value.get("remittance_information")
    if not isinstance(descriptions, list) or any(not isinstance(line, str) for line in descriptions):
        raise AnalyticsError()
    # The financial fingerprint has already validated the effective date.
    effective = value.get("booking_date") or value.get("value_date")
    for name in ("booking_date", "value_date", "transaction_date"):
        stamp = value.get(name)
        if stamp is not None and stamp != effective:
            try:
                if not isinstance(stamp, str) or date.fromisoformat(stamp).isoformat() != stamp:
                    raise ValueError
            except ValueError:
                raise AnalyticsError() from None
    return value, fingerprint


def _identity_pairs(values):
    if not isinstance(values, list):
        raise AnalyticsError()
    result = []
    for value in values:
        if (not isinstance(value, dict) or set(value) != {"scheme", "identification"}
                or any(not isinstance(item, str) or not item or len(item) > 1024 for item in value.values())):
            raise AnalyticsError()
        result.append((value["scheme"], value["identification"]))
    return tuple(sorted(set(result)))


def _metadata(value):
    raw = value if isinstance(value, dict) else _json(value)
    if "exchange_rate" in raw:
        exchange = raw["exchange_rate"]
        if exchange is not None and exchange_evidence(exchange) != exchange:
            raise AnalyticsError()
        raw = {key: item for key, item in raw.items() if key != "exchange_rate"}
    if raw.keys() - _METADATA_FIELDS:
        raise AnalyticsError()
    for field in ("creditor_name", "debtor_name", "mcc"):
        if raw.get(field) is not None and not isinstance(raw[field], str):
            raise AnalyticsError()
    for field in ("creditor_accounts", "debtor_accounts"):
        _identity_pairs(raw.get(field, []))
    return raw


def _selected_query(model, owner):
    return select(model).join(db.BudgetAccount, model.account_id == db.BudgetAccount.id).join(db.BudgetConnection).where(
        db.BudgetAccount.owner == owner, db.BudgetConnection.owner == owner, db.BudgetAccount.enabled, model.owner == owner)


def _receipt_merchant_rows(session, owner):
    """Primary confirmed invoice merchants linked to enabled owner accounts."""
    receipt = db.BudgetReceipt
    shop = db.BudgetShop
    return session.execute(
        select(
            receipt.linked_account_id,
            receipt.linked_entry_ref,
            receipt.linked_fingerprint,
            shop.name,
            receipt.raw_shop_name,
        )
        .join(db.BudgetAccount, receipt.linked_account_id == db.BudgetAccount.id)
        .join(db.BudgetConnection, db.BudgetAccount.connection_id == db.BudgetConnection.id)
        .outerjoin(shop, and_(shop.id == receipt.shop_id, shop.owner == owner))
        .where(
            db.BudgetAccount.owner == owner,
            db.BudgetConnection.owner == owner,
            db.BudgetAccount.enabled,
            receipt.owner == owner,
            receipt.status == "confirmed",
            receipt.document_kind == "invoice",
            receipt.linked_account_id.is_not(None),
            receipt.linked_entry_ref.is_not(None),
            receipt.linked_fingerprint.is_not(None),
            receipt.evidence_for_receipt_id.is_(None),
        )
        .order_by(receipt.linked_account_id, receipt.linked_entry_ref, receipt.id)
    ).all()


def _unambiguous_receipt_merchants(rows, fingerprints):
    """Resolve one cleaned merchant name per transaction; ignore stale or conflicting names."""
    from .recurring import _clean_label

    resolved = {}
    ambiguous = set()
    for account_id, entry_reference, linked_fingerprint, shop_name, raw_shop_name in rows:
        key = (account_id, entry_reference)
        if not linked_fingerprint or fingerprints.get(key) != linked_fingerprint or key in ambiguous:
            continue
        cleaned = (_clean_label(shop_name) if shop_name else "") or (_clean_label(raw_shop_name) if raw_shop_name else "")
        if not cleaned:
            continue
        normalized = cleaned.casefold()
        existing = resolved.get(key)
        if existing is None:
            resolved[key] = (cleaned, normalized)
        elif existing[1] != normalized:
            del resolved[key]
            ambiguous.add(key)
    return {key: display for key, (display, _) in resolved.items()}


def _sync_receipt_merchants(session, owner, snapshot):
    """Refresh unambiguous primary linked confirmed invoice merchants on a cached snapshot."""
    fingerprints = {(row["account_id"], row["entry_reference"]): row["financial_fp"] for row in snapshot["transactions"]}
    merchants = _unambiguous_receipt_merchants(_receipt_merchant_rows(session, owner), fingerprints)
    if snapshot.get("receipt_merchants") != merchants:
        snapshot["receipt_merchants"] = merchants
        snapshot.pop("_recurring", None)
        snapshot.pop("_forecast_recurring", None)


def receipts_in_ceiling() -> bool:
    """Receipt-derived data (merchant labels, linked receipts) may enter this response.

    A remote MCP connector call binds a scope ceiling without ``budget.receipts.match``: its
    projections are computed without receipt enrichment, whatever the user's own permissions."""
    credential = ingress_credential.bound_credential()
    return credential is None or credential.mcp_ceiling is None or "budget.receipts.match" in credential.mcp_ceiling


_PLAIN = "_plain"


def _merchant_snapshot(session, owner, snapshot):
    """The snapshot recurring and forecast projections read.

    With receipts allowed: the cached snapshot with fresh receipt merchants. Without: a view without
    receipt merchants, kept on the cached snapshot under its own key, so its recurring caches never
    mix with the enriched ones (either way round)."""
    if receipts_in_ceiling():
        _sync_receipt_merchants(session, owner, snapshot)
        return snapshot
    plain = snapshot.get(_PLAIN)
    if plain is None:
        plain = {key: value for key, value in snapshot.items()
                 if key not in (_PLAIN, "receipt_merchants", "_recurring", "_forecast_recurring")}
        plain["receipt_merchants"] = {}
        snapshot[_PLAIN] = plain
    return plain


def _auxiliary(session, owner, accounts):
    identities = {account.id: [] for account in accounts}
    identity_state = []
    query = select(db.BudgetAccountIdentity).join(db.BudgetAccount).join(db.BudgetConnection).where(
        db.BudgetAccount.owner == owner, db.BudgetConnection.owner == owner, db.BudgetAccountIdentity.owner == owner)
    for row in session.scalars(query.order_by(db.BudgetAccountIdentity.account_id)):
        values = _json(row.identities_json, list)
        _identity_pairs(values)
        identities[row.account_id] = values
        identity_state.append([row.account_id, values, row.version])
    metadata_rows = session.scalars(_selected_query(db.BudgetTransactionMetadata, owner))
    metadata = {(row.account_id, row.entry_reference): (row, _json(row.payload_json)) for row in metadata_rows}
    annotations = { (row.account_id, row.entry_reference): row for row in session.scalars(
        _selected_query(db.BudgetAnnotation, owner)) }
    return identities, identity_state, metadata, annotations


def _category(category_id, categories):
    if category_id is not None and category_id not in categories:
        raise AnalyticsError()
    return category_id


def _annotation(row, financial_fp):
    if row is None:
        return {"version": 0, "mode": "auto", "category_id": None, "kind": "auto", "stale": False, "label": None,
                "budget_period": None}
    if row.mode not in ("auto", "manual") or row.kind not in core.KINDS:
        raise AnalyticsError()
    return {"version": row.version, "mode": row.mode, "category_id": row.category_id,
            "kind": row.kind, "stale": row.ledger_fingerprint != financial_fp,
            "label": core.stored_one_off_label(row.label), "budget_period": row.budget_period}


def _memoized_rule_match(compiled, payload, texts, default_kind, memo):
    key = (payload["credit_debit_indicator"], default_kind, texts["description"], texts["counterparty_name"],
           texts["mcc"], texts["counterparty_account"])
    match = memo.get(key)
    if match is None:
        match = core.match_rule(compiled, payload, texts, default_kind=default_kind)
        if len(memo) < _RULE_MATCH_MEMO_ENTRIES:
            memo[key] = match
    return match


def _effective(payload, metadata, annotation, categories, rules, *, texts=None, compiled=None,
               account_secret=None, account_key_id=None, owner=None, allow_bank_transfer=True, default_kind=None,
               rule_match_memo=None):
    default = (core.default_effective_kind(payload, metadata, allow_bank_transfer=allow_bank_transfer)
               if default_kind is None else default_kind)
    result = {"kind": default, "category_id": None, "source": "default", "rule_id": None}
    if annotation["mode"] == "manual":
        if not annotation["stale"]:
            if not core.compatible_kind(annotation["kind"], payload):
                raise AnalyticsError()
            category_id = _category(annotation["category_id"], categories)
            kind = ("expense" if annotation["kind"] == "auto" and category_id is not None and default == "transfer"
                    else (default if annotation["kind"] == "auto" else annotation["kind"]))
            result.update(kind=kind, category_id=category_id, source="manual")
        return result
    if compiled is None:
        compiled, _ = core.compile_rules(rules)
    if texts is None:
        texts = core.match_texts(payload, metadata, account_secret=account_secret, account_key_id=account_key_id, owner=owner)
    rule, kind = (core.match_rule(compiled, payload, texts, default_kind=default) if rule_match_memo is None else
                  _memoized_rule_match(compiled, payload, texts, default, rule_match_memo))
    if rule is not None:
        result.update(kind=kind, category_id=_category(rule["category_id"], categories), source="rule", rule_id=rule["id"])
    return result


def _text_digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _fresh_transfer():
    return {"status": "none", "decision_id": None, "candidate_count": 0, "ambiguous": False}


def _in_transit(owner, snapshot, accounts, evaluated_at):
    """The transfers between the owner's accounts whose second side hasn't been read yet (#758)."""
    return in_transit_mod.find(
        owner=owner, today=month_budget_mod.warsaw_date(evaluated_at)[0], accounts=accounts,
        known_accounts=snapshot["accounts"], identities=snapshot["identities"], transfers=snapshot["_transfers"],
        transactions=snapshot["transactions"])


def _row_stamps(row, sidecar, ann_row):
    sidecar_stamp = None if sidecar is None else (sidecar.ledger_fingerprint, _text_digest(sidecar.payload_json))
    ann_stamp = (
        None if ann_row is None else (
            ann_row.version, ann_row.mode, ann_row.category_id, ann_row.kind,
            ann_row.ledger_fingerprint, ann_row.label, ann_row.budget_period,
        )
    )
    base_stamp = (_text_digest(row.payload_json), sidecar_stamp, row.source, row.observed_at,
                  row.api_observed_at, row.uncertain)
    return base_stamp, ann_stamp


def _records(ledger, identities, metadata, annotations, categories, rules, *, account_secret=None, account_key_id=None, owner=None,
             selected_accounts=frozenset(), selected_card_accounts=frozenset(), deselected_card_accounts=frozenset(),
             prev_rows=None, same_rules_and_cats=False, next_rows=None):
    result = []
    owned = core.owned_identities(identities) if ledger else None
    account_identities = {} if owned is None else {acct: frozenset(pairs) for acct, pairs in owned.items()}
    counterparty_cache = {}
    rule_match_memo = {} if rules else None
    compiled = None
    for row in ledger:
        key = (row.account_id, row.entry_reference)
        sidecar, metadata_payload = metadata.get(key, (None, None))
        ann_row = annotations.get(key)
        base_stamp, ann_stamp = _row_stamps(row, sidecar, ann_row) if next_rows is not None else (None, None)
        cached = None if prev_rows is None else prev_rows.get(key)
        if cached is not None and cached[0] == base_stamp:
            prev_rec = cached[2]
            if same_rules_and_cats and cached[1] == ann_stamp:
                effective = dict(prev_rec["base_effective"])
                record = {**prev_rec, "effective": effective, "base_effective": dict(effective),
                          "transfer": _fresh_transfer()}
            else:
                if compiled is None:
                    compiled, _ = core.compile_rules(rules)
                payload, financial_fp, evidence = prev_rec["payload"], prev_rec["financial_fp"], prev_rec["metadata"]
                annotation = _annotation(ann_row, financial_fp)
                effective = _effective(payload, evidence, annotation, categories, rules,
                                       texts=prev_rec["_match_texts"], compiled=compiled,
                                       account_secret=account_secret, account_key_id=account_key_id, owner=owner,
                                       default_kind=prev_rec["_default_kind"], rule_match_memo=rule_match_memo)
                record = {**prev_rec, "annotation": annotation, "effective": effective,
                          "base_effective": dict(effective), "transfer": _fresh_transfer()}
        else:
            if compiled is None:
                compiled, _ = core.compile_rules(rules)
            payload, financial_fp = _payload(row.payload_json)
            evidence = _metadata(metadata_payload) if sidecar is not None and sidecar.ledger_fingerprint == financial_fp else None
            annotation = _annotation(ann_row, financial_fp)
            allow_bank_transfer = (
                bool(selected_card_accounts) and payload["credit_debit_indicator"] == "DBIT"
                and core.bank_card_transfer_allowed(
                    row.account_id, evidence, selected_accounts=selected_accounts, account_identities=account_identities,
                    selected_card_accounts=selected_card_accounts, deselected_card_accounts=deselected_card_accounts,
                )
            )
            default_kind = core.default_effective_kind(payload, evidence, allow_bank_transfer=allow_bank_transfer)
            account_evidence = (core.counterparty_account_evidence(payload, evidence, account_secret, owner=owner,
                                                                     account_cache=counterparty_cache)
                                if account_secret is not None and evidence else ())
            texts = core.match_texts(payload, evidence, account_secret=account_secret, account_key_id=account_key_id,
                                     account_evidence=account_evidence, owner=owner)
            effective = _effective(payload, evidence, annotation, categories, rules, texts=texts, compiled=compiled,
                                   account_secret=account_secret, account_key_id=account_key_id, owner=owner,
                                   allow_bank_transfer=allow_bank_transfer, default_kind=default_kind,
                                   rule_match_memo=rule_match_memo)
            record = {"account_id": row.account_id, "entry_reference": row.entry_reference, "payload": payload,
                      "financial_fp": financial_fp,
                      "transfer_fp": core.pair_fingerprint(row.account_id, row.entry_reference, payload, evidence, identities,
                                                           financial=financial_fp, owned_ids=owned),
                      "metadata": evidence, "annotation": annotation, "effective": effective,
                      "base_effective": dict(effective), "_default_kind": default_kind, "_match_texts": texts,
                      "_counterparty_accounts": account_evidence or (), "source": row.source,
                      "observed_at": row.observed_at, "api_observed_at": row.api_observed_at, "uncertain": row.uncertain,
                      "eligible": not row.uncertain and payload["status"] == "BOOK"
                      and (payload.get("booking_date") or payload.get("value_date")) is not None,
                      "transfer": _fresh_transfer()}
        if next_rows is not None:
            next_rows[key] = (base_stamp, ann_stamp, record)
        result.append(record)
    return result


def _owner_counts(session, owner):
    """Owner-wide uncertainty counts, over selected and excluded accounts alike."""
    def count(model, on):
        return session.scalar(select(func.count()).select_from(model).join(db.BudgetAccount, on).join(db.BudgetConnection).where(
            db.BudgetAccount.owner == owner, db.BudgetConnection.owner == owner))
    uncertain = session.scalar(select(func.count()).select_from(db.BudgetTransaction).join(db.BudgetAccount).join(db.BudgetConnection).where(
        db.BudgetAccount.owner == owner, db.BudgetConnection.owner == owner, db.BudgetTransaction.uncertain))
    imports = select(db.BudgetImportBatch.id).join(db.BudgetAccount).join(db.BudgetConnection).where(
        db.BudgetAccount.owner == owner, db.BudgetConnection.owner == owner)
    imported = session.scalar(select(func.count()).select_from(db.BudgetImportUnresolved).where(
        db.BudgetImportUnresolved.batch_id.in_(imports)))
    return {"uncertain_count": uncertain,
            "unresolved_count": count(db.BudgetUnresolved, db.BudgetUnresolved.account_id == db.BudgetAccount.id),
            "import_unresolved_count": imported}


def _scope_counts(session, owner, accounts):
    return {"selected_accounts": sum(account.enabled for account in accounts),
            "excluded_accounts": sum(not account.enabled for account in accounts), **_owner_counts(session, owner)}


def projection_snapshot(session, owner, *, classify=True, account_secret=None, account_key_id=None):
    """Shared read/preview snapshot; caller owns the existing SQLite transaction.

    ``classify=False`` still parses the ledger and builds the same digest, but skips rule
    application. Save uses it to fence a preview without a second full categorisation.
    The digest does not include effective categories, so the two modes hash the same bytes.
    """
    BudgetHTTPStore._owner(session, owner)
    accounts = list(session.scalars(select(db.BudgetAccount).join(db.BudgetConnection).where(
        db.BudgetAccount.owner == owner, db.BudgetConnection.owner == owner).order_by(db.BudgetAccount.id)))
    ledger = list(session.scalars(select(db.BudgetTransaction).join(db.BudgetAccount).join(db.BudgetConnection).where(
        db.BudgetAccount.owner == owner, db.BudgetConnection.owner == owner, db.BudgetAccount.enabled).order_by(
        db.BudgetTransaction.account_id, db.BudgetTransaction.entry_reference).limit(MAX_ROWS + 1)))
    if len(ledger) > MAX_ROWS:
        raise AnalyticsError("budget_analytics_limit", 413)
    categories = [_entity(row) for row in session.scalars(select(db.BudgetCategory).where(
        db.BudgetCategory.owner == owner).order_by(db.BudgetCategory.id))]
    rules = [_entity(row) for row in session.scalars(select(db.BudgetRule).where(
        db.BudgetRule.owner == owner).order_by(db.BudgetRule.priority, db.BudgetRule.id))]
    decisions = [_entity(row) for row in session.scalars(select(db.BudgetTransferDecision).where(
        db.BudgetTransferDecision.owner == owner).order_by(db.BudgetTransferDecision.id))]
    identities, identity_state, metadata, annotations = _auxiliary(session, owner, accounts)
    selected_accounts = frozenset(row.id for row in accounts if row.enabled)
    selected_card_accounts = frozenset(
        row.id for row in accounts if row.enabled and row.kind == "credit_card" and row.kind_confirmed_at is not None
    )
    deselected_card_accounts = frozenset(
        row.id for row in accounts if not row.enabled and row.kind == "credit_card"
    )
    applied = rules if classify else ()
    row_scope_key = env_stamp = rules_stamp = prev_rows = next_rows = None
    same_rules_and_cats = False
    if classify:
        secret_digest = None if account_secret is None else hashlib.sha256(account_secret).digest()
        row_scope_key = (session.get_bind(), owner, MAX_ROWS, MAX_EDGES, account_key_id, secret_digest,
                         core.CLASSIFICATION_VERSION)
        identities_stamp = tuple(
            (acct, tuple((item["scheme"], item["identification"]) for item in values), ver)
            for acct, values, ver in identity_state
        )
        env_stamp = (identities_stamp, selected_accounts, selected_card_accounts, deselected_card_accounts)
        rules_stamp = core.projection_digest([sorted(cat["id"] for cat in categories),
                                              [_semantic(rule) for rule in applied]])
        prev_entry = _cached_rows(row_scope_key)
        if prev_entry is not None and prev_entry[0] == env_stamp:
            prev_rows = prev_entry[2]
            same_rules_and_cats = prev_entry[1] == rules_stamp
        next_rows = {}
    records = _records(ledger, identities, metadata, annotations, {row["id"]: row for row in categories}, applied,
                       account_secret=account_secret if classify else None, account_key_id=account_key_id, owner=owner,
                       selected_accounts=selected_accounts, selected_card_accounts=selected_card_accounts,
                       deselected_card_accounts=deselected_card_accounts, prev_rows=prev_rows,
                       same_rules_and_cats=same_rules_and_cats, next_rows=next_rows)
    account_state = [{"id": row.id, "connection_id": row.connection_id, "enabled": row.enabled,
                      "configured": row.configured, "control_version": row.control_version, "kind": row.kind,
                      "kind_confirmed_at": row.kind_confirmed_at} for row in accounts]
    snapshot = {"owner": owner, "accounts": account_state, "categories": categories, "rules": rules,
                "decisions": decisions, "identities": identities, "transactions": [row for row in records if row["eligible"]],
                "counts": _scope_counts(session, owner, accounts), "_records": records, "_accounts": accounts}
    semantic = {"version": 1, "classification_version": core.CLASSIFICATION_VERSION, "owner": owner,
                "counterparty_rule_key_id": account_key_id,
                "accounts": [{"id": row.id, "enabled": row.enabled,
                              "card": row.kind == "credit_card" and (not row.enabled or row.kind_confirmed_at is not None)}
                             for row in accounts],
                "identities": identity_state,
                "ledger": [[row.account_id, row.entry_reference, record["payload"], row.uncertain, row.source]
                           for row, record in zip(ledger, records, strict=True)],
                "metadata": sorted([[row.account_id, row.entry_reference, row.ledger_fingerprint,
                                     payload, row.version] for row, payload in metadata.values()]),
                "annotations": sorted([_semantic(_entity(row)) for row in annotations.values()], key=lambda item: (item["account_id"], item["entry_reference"])),
                "categories": [_semantic(row) for row in categories], "rules": [_semantic(row) for row in rules],
                "decisions": [_semantic(row) for row in decisions]}
    snapshot["digest"] = core.projection_digest(semantic)
    if next_rows is not None:
        _remember_rows(row_scope_key, (env_stamp, rules_stamp, next_rows))
    if classify:
        _accepted_projection(snapshot)
    return snapshot


def _decision_keys(decision):
    return ((decision["debit_account_id"], decision["debit_ref"]),
            (decision["credit_account_id"], decision["credit_ref"]))


def _leg(key, records, selected):
    row = records.get(key)
    return {"account_id": key[0], "entry_reference": key[1], "selected": key[0] in selected,
            "fingerprint": None if row is None else row["transfer_fp"],
            "amount": None if row is None else row["payload"]["amount"],
            "currency": None if row is None else row["payload"]["currency"],
            "date": None if row is None else core.effective_date(row["payload"])}


def _valid_pair(debit, credit):
    if debit is None or credit is None or not debit["eligible"] or not credit["eligible"]:
        return False
    first, second = debit["payload"], credit["payload"]
    return (debit["account_id"] != credit["account_id"] and first["credit_debit_indicator"] == "DBIT"
            and second["credit_debit_indicator"] == "CRDT" and first["currency"] == second["currency"]
            and core.compare_money(first["amount"], second["amount"]) == 0 and core.compare_money(first["amount"], "0") > 0
            and abs((date.fromisoformat(core.effective_date(first)) - date.fromisoformat(core.effective_date(second))).days) <= 3)


def _decision_view(decision, records, selected, owned):
    debit_key, credit_key = _decision_keys(decision)
    if (debit_key[0] not in owned or credit_key[0] not in owned
            or decision["status"] not in ("accepted", "review", "rejected", "undone")
            or decision["source"] not in ("account_identity", "heuristic", "manual")):
        raise AnalyticsError()
    debit, credit = records.get(debit_key), records.get(credit_key)
    boundary = debit_key[0] not in selected or credit_key[0] not in selected
    stale = decision["status"] == "review" or decision["rule_version"] != 1
    for key, row, fingerprint in ((debit_key, debit, decision["debit_fingerprint"]),
                                   (credit_key, credit, decision["credit_fingerprint"])):
        if key[0] in selected and (row is None or not row["eligible"] or row["transfer_fp"] != fingerprint):
            stale = True
    status = decision["status"]
    if status == "accepted":
        if boundary:
            status = "boundary"
        elif stale or not _valid_pair(debit, credit):
            status, stale = "review", True
    first, second = _leg(debit_key, records, selected), _leg(credit_key, records, selected)
    distance = None if first["date"] is None or second["date"] is None else abs(
        (date.fromisoformat(first["date"]) - date.fromisoformat(second["date"])).days)
    return {"id": decision["id"], "version": decision["version"], "status": status,
            "source": decision["source"], "debit": first, "credit": second,
            "date_distance": distance, "ambiguous": False, "stale": stale, "boundary": boundary}


def _candidates(snapshot, blocked, reserved):
    from .transfer_match import TransferEntry, TransferInputError, TransferMatchLimitError, match_transfers

    entries = []
    for row in snapshot["transactions"]:
        payload, metadata = row["payload"], row["metadata"] or {}
        field = "creditor_accounts" if payload["credit_debit_indicator"] == "DBIT" else "debtor_accounts"
        # The projection has validated amounts, dates and identity shape. Transfer matching
        # canonicalises unsigned amounts itself, so only remove the sign on valid negative zero.
        entries.append(TransferEntry(snapshot["owner"], row["account_id"], row["entry_reference"],
                      payload["amount"].lstrip("-"), payload["currency"], payload["credit_debit_indicator"],
                      payload.get("booking_date") or payload.get("value_date"), row["transfer_fp"],
                      tuple(core.identity_pair_set(metadata.get(field, []))),
                      eligible=row["effective"]["kind"] != "excluded"))
    selected = {row["id"] for row in snapshot["accounts"] if row["enabled"]}
    own = {key: _identity_pairs(value) for key, value in snapshot["identities"].items() if key in selected}
    try:
        return match_transfers(snapshot["owner"], entries, own, blocked_pairs=frozenset(blocked),
                               reserved_entries=frozenset(reserved), max_edges=MAX_EDGES), False
    except TransferMatchLimitError:
        return (), True
    except TransferInputError:
        raise AnalyticsError() from None


def _receipt_merchant_fallback(row, key, receipt_merchants):
    merchant = receipt_merchants.get(key)
    if merchant is None:
        return None
    title = normalized_loan_label(" ".join(row["_match_texts"]["description"].split()))
    if loan_debit_kind(title) in ("instalment", "insurance"):
        return None
    return merchant


def _invoice_hint_amounts_bounded(observed_amounts):
    amounts = [Fraction(value) for value in observed_amounts]
    return max(amounts) * 2 <= min(amounts) * 3


def _filter_invoice_backed_hints(hints, receipt_seeded):
    lane_counts = Counter((hint.account_ids, hint.currency, hint.normalized_label) for hint in hints)
    filtered = []
    for hint in hints:
        bank_count = sum(1 for item in hint.evidence if (item.account_id, item.entry_reference) not in receipt_seeded)
        if bank_count < 3:
            if lane_counts[(hint.account_ids, hint.currency, hint.normalized_label)] > 1:
                continue
            if not _invoice_hint_amounts_bounded(hint.observed_amounts):
                continue
        filtered.append(hint)
    return tuple(filtered)


def _hint_evidence_keys(hint):
    return {(item.account_id, item.entry_reference) for item in hint.evidence}


def _merge_receipt_hints(bank_hints, invoice_hints, invoice_entries):
    from .recurring import _hint_sort_key

    result = list(bank_hints)
    bank_evidence = [_hint_evidence_keys(hint) for hint in bank_hints]
    anchors = {key: index for index, keys in enumerate(bank_evidence) for key in keys}
    for hint in invoice_hints:
        evidence = _hint_evidence_keys(hint)
        if evidence.isdisjoint(invoice_entries):
            continue
        overlaps = {anchors[key] for key in evidence & anchors.keys()}
        if not overlaps:
            result.append(hint)
        elif len(overlaps) == 1:
            index = next(iter(overlaps))
            if bank_evidence[index] < evidence:
                # Supplement a single intact bank series and retain its label provenance.
                bank = bank_hints[index]
                result[index] = replace(hint, label=bank.label, normalized_label=bank.normalized_label,
                                        label_source=bank.label_source, receipt_label=False)
    return tuple(sorted(result, key=_hint_sort_key))


def _recurring_hints(snapshot, loan_rows=None, *, revive_rules=False):
    from .recurring import RecurringEntry, RecurringInputError, _clean_label, detect_recurring_charges

    entries = []
    revived = set()
    invoice_entries = {}
    loan_rows = {} if loan_rows is None else loan_rows
    receipt_merchants = snapshot.get("receipt_merchants") or {}
    for row in snapshot["transactions"]:
        payload, metadata = row["payload"], row["metadata"] or {}
        # A one-off label is real spending and not a commitment, so it cannot seed a hint.
        if core.active_one_off_label(row["annotation"], payload["amount"]) is not None:
            continue
        description = "\n".join(payload["remittance_information"])
        creditor = metadata.get("creditor_name")
        kind = row["effective"]["kind"]
        key = row["account_id"], row["entry_reference"]
        prefer_remittance = loan_rows.get(key)
        if prefer_remittance is not None:
            if prefer_remittance:
                # Title distinguishes contracts when the creditor is the same bank or the owner.
                creditor = None
            # Snapshot callers never revive: excluded series must not leak into recurring, the picker, or pace.
            if revive_rules and row["effective"]["source"] == "rule":
                if kind != "expense":
                    revived.add(key)
                kind = row["_default_kind"]
        entry = RecurringEntry(
            owner=snapshot["owner"],
            account_id=row["account_id"],
            entry_reference=row["entry_reference"],
            amount=core.canonical_money(payload["amount"]),
            currency=payload["currency"],
            direction=payload["credit_debit_indicator"],
            effective_kind=kind,
            date=core.effective_date(payload),
            fingerprint=row["financial_fp"],
            counterparty_name=creditor,
            description=description,
        )
        entries.append(entry)
        if not prefer_remittance and not (creditor and _clean_label(creditor)):
            if merchant := _receipt_merchant_fallback(row, key, receipt_merchants):
                invoice_entries[key] = replace(entry, counterparty_name=merchant, receipt_merchant=True)
    selected = frozenset(row["id"] for row in snapshot["accounts"] if row["enabled"])
    try:
        hints = detect_recurring_charges(snapshot["owner"], entries, selected, max_entries=MAX_ROWS)
        if invoice_entries:
            augmented = detect_recurring_charges(snapshot["owner"], (invoice_entries.get(entry.key, entry) for entry in entries),
                                                selected, max_entries=MAX_ROWS)
            supported = _filter_invoice_backed_hints(augmented, invoice_entries)
            hints = _merge_receipt_hints(hints, supported, invoice_entries)
    except RecurringInputError:
        raise AnalyticsError() from None
    if revived:
        # A series built only from rule-excluded evidence can only explain a schedule.
        return tuple(replace(hint, matching_only=True)
                     if all((item.account_id, item.entry_reference) in revived for item in hint.evidence) else hint
                     for hint in hints)
    return hints


def _remittance_preferences(loan_rows):
    return {key: True for key, prefer in loan_rows.items() if prefer}


def _snapshot_recurring(snapshot):
    hints = snapshot.get("_recurring")
    if hints is None:
        hints = _recurring_hints(snapshot, _remittance_preferences(_loan_row_preferences(snapshot)), revive_rules=False)
        snapshot["_recurring"] = hints
    return hints


def _currency_recurring_hints(snapshot, currency):
    hints = _snapshot_recurring(snapshot)
    return hints if currency is None else tuple(hint for hint in hints if hint.currency == currency)


def _latest(rows, last_date):
    """At most :data:`MAX_RECURRING_HINTS` rows in their own order. The ones that ended first are left out."""
    newest = sorted(range(len(rows)), key=lambda index: last_date(rows[index]), reverse=True)[:MAX_RECURRING_HINTS]
    return [rows[index] for index in sorted(newest)]


def _listed_recurring(hints):
    return _latest(hints, lambda hint: hint.last_date)


def _mortgage_debit_evidence(session, owner, snapshot, currency):
    _sync_receipt_merchants(session, owner, snapshot)
    hints = _listed_recurring(_currency_recurring_hints(snapshot, currency))
    return {
        (hint.evidence[-1].account_id, hint.evidence[-1].entry_reference): key
        for hint in hints if (key := forecast_mod.recurring_evidence_key(hint)) is not None
    }


def _debit_title(row):
    return normalized_loan_label(" ".join(row["_match_texts"]["description"].split()))


def _loan_remittance_preference(row):
    creditor = ((row["metadata"] or {}).get("creditor_name") or "").strip()
    from_rule = row["effective"]["source"] == "rule"
    if not creditor and not from_rule:
        return None
    title = _debit_title(row)
    if bank_loan_debit_kind(title):
        return True
    if from_rule and loan_debit_kind(normalized_loan_label(creditor) if creditor else title) in ("instalment", "insurance"):
        return False
    return None


def _compute_loan_rows(transactions):
    return {
        (row["account_id"], row["entry_reference"]): preference
        for row in transactions if (preference := _loan_remittance_preference(row)) is not None
    }


def _loan_row_preferences(snapshot):
    rows = snapshot.get("_forecast_loan_rows")
    if rows is None:
        rows = snapshot["_forecast_loan_rows"] = _compute_loan_rows(snapshot["transactions"])
    return rows


def _forecast_recurring(snapshot):
    hints = snapshot.get("_forecast_recurring")
    if hints is not None:
        return hints
    loan_rows = _loan_row_preferences(snapshot)
    if not loan_rows:
        return _snapshot_recurring(snapshot)
    hints = _recurring_hints(snapshot, loan_rows, revive_rules=True)
    snapshot["_forecast_recurring"] = hints
    return hints


def _last_report_date(hint, rows):
    if not hint.evidence:
        return None
    latest = hint.evidence[-1]
    row = rows.get((latest.account_id, latest.entry_reference))
    if (row is None or not row["eligible"] or row["effective"]["kind"] != "expense"
            or row["financial_fp"] != latest.fingerprint):
        return None
    payload = row["payload"]
    posting = core.effective_date(payload)
    if payload["credit_debit_indicator"] != "DBIT" or posting != latest.date or posting != hint.last_date:
        return None
    return payload.get("transaction_date") or posting


def _wire_recurring(hint, report_rows=None):
    evidence = hint.evidence[-MAX_RECURRING_EVIDENCE:]
    result = {
        "label": hint.label,
        "label_source": hint.label_source,
        "amount": hint.amount,
        "currency": hint.currency,
        "cadence": hint.cadence,
        "occurrence_count": hint.occurrence_count,
        "distinct_months": hint.distinct_months,
        "first_date": hint.first_date,
        "last_date": hint.last_date,
        "min_gap_days": hint.min_gap_days,
        "max_gap_days": hint.max_gap_days,
        "account_ids": list(hint.account_ids),
        "evidence": [
            {"account_id": item.account_id, "entry_reference": item.entry_reference, "date": item.date}
            for item in evidence
        ],
        "evidence_truncated": len(hint.evidence) > MAX_RECURRING_EVIDENCE,
    }
    if report_rows is not None:
        if (report_date := _last_report_date(hint, report_rows)) is not None:
            result["last_report_date"] = report_date
        if evidence_key := forecast_mod.recurring_evidence_key(hint):
            result["last_evidence_key"] = evidence_key
    return result


def _limits_version(rows):
    return core.projection_digest([
        "category-limits-v1",
        [[row["id"], row["category_id"], row["currency"], row["monthly_limit"],
          row["warning_percent"], row["enabled"], row["version"]] for row in rows],
    ])


def _schedules_version(owner, schedules):
    return core.projection_digest([
        "mortgage-schedules-v1",
        owner,
        [[row["id"], row["label"], row["amount"], row["currency"], row["due_day"], row["start_date"],
          row["end_date"], row["remind_days_before"], row["destination_kind"], row["enabled"],
          row["version"], row["paid_months"]] for row in schedules],
    ])


def _mortgage_models(owner, schedules):
    return [
        MortgageSchedule(
            owner=owner, schedule_id=item["id"], label=item["label"], amount=item["amount"],
            currency=item["currency"], due_day=item["due_day"], start_date=item["start_date"],
            destination_kind=item["destination_kind"], end_date=item["end_date"],
            remind_days_before=item["remind_days_before"], paid_months=frozenset(item["paid_months"]),
            enabled=item["enabled"], match_references=item.get("match_references"),
            auto_paid_months=frozenset(item.get("auto_paid_months", ())),
        )
        for item in schedules
    ]


def _wire_mortgage_reminder(item):
    return {
        "schedule_id": item.schedule_id,
        "label": item.label,
        "amount": item.amount,
        "currency": item.currency,
        "due_date": item.due_date,
        "days_until_due": item.days_until_due,
        "status": item.status,
        "reminder_active": item.reminder_active,
        "destination_kind": item.destination_kind,
        "freshness_stale": item.freshness_stale,
        "ledger_as_of": item.ledger_as_of,
        "rule_version": item.rule_version,
    }


def _category_parents(categories):
    """Category id to parent id. A missing parent is a root; limits then count that subtree."""
    return {row["id"]: row.get("parent_id") or None for row in categories.values()}


def _spending_limit_statuses(owner, period, limit_rows, category_totals, categories):
    from .spending_limits import (CategoryLimit, CategorySpending, SpendingLimitInputError,
                                  evaluate_spending_limits)

    limits = [
        CategoryLimit(owner=owner, category_id=row["category_id"], currency=row["currency"],
                      monthly_limit=row["monthly_limit"], enabled=row["enabled"],
                      warning_percent=row["warning_percent"])
        for row in limit_rows
    ]
    spending = [
        CategorySpending(owner=owner, category_id=row["category_id"], currency=row["currency"],
                         expenses=row["expenses"], refunds=row["refunds"], archived=row["archived"])
        for row in category_totals
    ]
    try:
        evaluated = evaluate_spending_limits(owner, period, limits, spending, parents=_category_parents(categories))
    except SpendingLimitInputError:
        raise AnalyticsError() from None
    return [
        {
            "period": item.period,
            "category_id": item.category_id,
            "name": categories[item.category_id]["name"],
            "archived": categories[item.category_id]["archived"],
            "currency": item.currency,
            "monthly_limit": item.monthly_limit,
            "expenses": item.expenses,
            "refunds": item.refunds,
            "net_spending": item.net_spending,
            "remaining": item.remaining,
            "over_by": item.over_by,
            "percent_used_floor": item.percent_used_floor,
            "warning_percent": item.warning_percent,
            "status": item.status,
        }
        for item in evaluated
    ]


def _mark_transfer(row, status, identifier):
    priority = {"none": 0, "rejected": 1, "undone": 1, "suggested": 2, "boundary": 3, "review": 4, "accepted": 5}
    if priority[status] > priority[row["transfer"]["status"]]:
        row["transfer"].update(status="rejected" if status == "undone" else status, decision_id=identifier)


def _accepted_projection(snapshot):
    records = {(row["account_id"], row["entry_reference"]): row for row in snapshot["_records"]}
    selected = {row["id"] for row in snapshot["accounts"] if row["enabled"]}
    owned = {row["id"] for row in snapshot["accounts"]}
    transfers, blocked, reserved = [], set(), set()
    for decision in snapshot["decisions"]:
        debit, credit = _decision_keys(decision)
        view = _decision_view(decision, records, selected, owned)
        transfers.append(view)
        if decision["status"] in ("accepted", "review"):
            reserved.update((debit, credit))
        else:
            blocked.add((debit, credit))
        for key in (debit, credit):
            row = records.get(key)
            if row is not None:
                _mark_transfer(row, view["status"], view["id"])
                if view["status"] == "accepted":
                    row["effective"] = {"kind": "transfer", "category_id": None, "source": "transfer", "rule_id": None}
    snapshot["_transfers"], snapshot["_blocked"], snapshot["_reserved"] = transfers, blocked, reserved


def _transfer_projection(snapshot):
    records = {(row["account_id"], row["entry_reference"]): row for row in snapshot["_records"]}
    selected = {row["id"] for row in snapshot["accounts"] if row["enabled"]}
    transfers = snapshot["_transfers"]
    candidates, limited = _candidates(snapshot, snapshot["_blocked"], snapshot["_reserved"])
    for candidate in candidates:
        transfers.append({"id": None, "version": 0, "status": "suggested", "source": candidate.source,
                          "debit": _leg(candidate.debit_key, records, selected),
                          "credit": _leg(candidate.credit_key, records, selected),
                          "date_distance": candidate.date_distance, "ambiguous": candidate.ambiguous,
                          "stale": False, "boundary": False})
        for key in (candidate.debit_key, candidate.credit_key):
            row = records[key]
            _mark_transfer(row, "suggested", None)
            row["transfer"].update(candidate_count=row["transfer"]["candidate_count"] + 1,
                                   ambiguous=row["transfer"]["ambiguous"] or candidate.ambiguous)
    snapshot["_transfers"], snapshot["_scan_limited"] = transfers, limited


def _period_rows(snapshot, start, end, currency):
    return [row for row in snapshot["transactions"] if start <= core.effective_date(row["payload"]) <= end
            and (currency is None or row["payload"]["currency"] == currency)]


def _period_transfers(snapshot, start, end, currency):
    return [row for row in snapshot["_transfers"] if any(leg["selected"] and leg["date"] is not None
            and start <= leg["date"] <= end and (currency is None or leg["currency"] == currency)
            for leg in (row["debit"], row["credit"]))]


def _totals(rows):
    grouped = {}
    for row in rows:
        payload, kind = row["payload"], row["effective"]["kind"]
        values = grouped.setdefault(payload["currency"], {field: [] for field in _TOTAL_FIELDS})
        debit = payload["credit_debit_indicator"] == "DBIT"
        values["gross_debits" if debit else "gross_credits"].append(payload["amount"])
        if kind in ("excluded", "transfer"):
            field = kind + ("_debits" if debit else "_credits")
        else:
            field = {"expense": "expenses", "refund": "refunds"}.get(kind, kind)
        values[field].append(payload["amount"])
    result = []
    for currency, values in sorted(grouped.items()):
        total = {field: core.sum_money(amounts) for field, amounts in values.items()}
        total["net_spending"] = core.sum_money([total["expenses"], core.negate_money(total["refunds"])])
        result.append({"currency": currency, **total})
    return result


def _mortgage_pass_through_category(owner):
    """Mortgage category whose legs stay put when labelled, or ``None`` when pass-through is off."""
    configs = month_budget_mod.load_month_config()
    settings = None if configs is None else configs.get(owner)
    pair = None if settings is None else settings.pass_through
    return None if pair is None else pair.mortgage_category_id


def _category_totals(rows, categories, *, split_one_offs=False, pass_through_category_id=None,
                     one_off_secret=None):
    """Expense and refund nets by category.

    ``split_one_offs`` moves a labelled row into its own entry (``one_off`` true, ``name`` is the label,
    ``category_id`` stays the underlying category, ``one_off_key`` identifies the member transactions).
    A pass-through mortgage leg stays in its category so rent matching does not drift. Spending limits
    keep the default and still count the amount in that category. An empty category bucket is omitted
    once every row has moved out.
    """
    names = {row["id"]: row for row in categories}
    grouped = defaultdict(list)
    for row in rows:
        if row["effective"]["kind"] not in ("expense", "refund"):
            continue
        identifier = row["effective"]["category_id"]
        currency = row["payload"]["currency"]
        label = None
        # None is the uncategorised bucket, not a pass-through category. Compare only a real id.
        protected = pass_through_category_id is not None and identifier == pass_through_category_id
        if split_one_offs and not protected:
            label = core.active_one_off_label(row["annotation"], row["payload"]["amount"])
        grouped[(label is not None, label, identifier, currency)].append(row)

    def ordering(item):
        one_off, label, identifier, currency = item[0]
        return (one_off, identifier or "", label or "", currency)

    result = []
    for (one_off, label, identifier, currency), values in sorted(grouped.items(), key=ordering):
        total = _totals(values)[0]
        category = names.get(identifier)
        entry = {"category_id": identifier, "name": label if one_off else (None if category is None else category["name"]),
                 "archived": False if category is None else category["archived"], "currency": currency,
                 **{field: total[field] for field in ("expenses", "refunds", "net_spending")}}
        if split_one_offs:
            entry["one_off"] = one_off
            entry["one_off_key"] = core.one_off_key(
                ((row["account_id"], row["entry_reference"]) for row in values), one_off_secret,
            ) if one_off else None
        result.append(entry)
    return result


def _receipt_shop_name(raw_shop_name, shop_name, forwarded_sender_domain):
    candidate = raw_shop_name or shop_name
    return redact_digit_field(candidate) if candidate else forwarded_sender_domain


def _can_view_receipt_links(session, owner, device_id=None, actor=None):
    """Receipt-link projection needs ``budget.receipts.match`` held by the caller on this ledger (#413)."""
    actor = owner if actor is None else actor
    if not device_token.receipts_enabled() or not receipts_in_ceiling():
        return False
    if authz.policy_phase(session) != authz.POLICY_PHASE_LEGACY and not authz.authorize(
        session, actor, "budget.receipts.match", owner=owner,
    ):
        return False
    if device_id is None:
        return True
    token = session.get(db.BudgetReceiptDeviceToken, device_id)
    return (
        token is not None
        and token.owner == owner
        and (token.actor or token.owner) == actor
        and token.revoked_at is None
        and "budget.receipts.match" in device_token._issued_mask(token)
    )


def _linked_receipts_for_transactions(session, owner, keys):
    """Fetch 1:1 or group-linked receipt summaries for one transaction page in a single indexed LEFT JOIN."""
    t = db.BudgetTransaction
    r1 = aliased(db.BudgetReceipt, name="r1")
    s1 = aliased(db.BudgetShop, name="s1")
    g = aliased(db.BudgetReceiptLinkGroup, name="g")
    mc = aliased(db.BudgetReceiptLinkMember, name="mc")
    m1 = aliased(db.BudgetReceiptLinkMember, name="m1")
    mr1 = aliased(db.BudgetReceipt, name="mr1")
    first_mr = aliased(db.BudgetReceipt, name="first_mr")
    first_ms = aliased(db.BudgetShop, name="first_ms")

    member_count_sq = (
        select(func.count())
        .where(mc.group_id == g.id, mc.owner == owner)
        .correlate(g)
        .scalar_subquery()
    )
    first_member_id_sq = (
        select(m1.receipt_id)
        .join(mr1, mr1.id == m1.receipt_id)
        .where(m1.group_id == g.id, m1.owner == owner)
        .order_by(mr1.receipt_date.desc(), mr1.id.asc())
        .limit(1)
        .correlate(g)
        .scalar_subquery()
    )
    stmt = (
        select(
            t.account_id,
            t.entry_reference,
            r1.id,
            r1.raw_shop_name,
            s1.name,
            r1.forwarded_sender_domain,
            r1.total_amount,
            r1.currency,
            r1.status,
            g.tx_amount,
            g.currency,
            g.status,
            member_count_sq,
            first_mr.id,
            first_mr.raw_shop_name,
            first_ms.name,
            first_mr.forwarded_sender_domain,
        )
        .select_from(t)
        .outerjoin(
            r1,
            and_(
                r1.linked_account_id == t.account_id,
                r1.linked_entry_ref == t.entry_reference,
                r1.owner == owner,
                text("r1.status IN ('confirmed', 'needs_review')"),
                r1.linked_account_id.is_not(None),
                r1.linked_entry_ref.is_not(None),
            ),
        )
        .outerjoin(s1, and_(s1.id == r1.shop_id, s1.owner == owner))
        .outerjoin(
            g,
            and_(
                g.account_id == t.account_id,
                g.entry_reference == t.entry_reference,
                g.owner == owner,
            ),
        )
        .outerjoin(first_mr, and_(first_mr.id == first_member_id_sq, first_mr.owner == owner))
        .outerjoin(first_ms, and_(first_ms.id == first_mr.shop_id, first_ms.owner == owner))
        .where(tuple_(t.account_id, t.entry_reference).in_(keys))
    )
    result = {}
    for (
        acct_id, entry_ref,
        r1_id, r1_raw_shop, r1_shop, r1_domain, r1_total, r1_currency, r1_status,
        g_total, g_currency, g_status, g_count,
        gm_id, gm_raw_shop, gm_shop, gm_domain,
    ) in session.execute(stmt):
        if r1_id is not None:
            result[(acct_id, entry_ref)] = {
                "receipt_id": r1_id,
                "shop_name": _receipt_shop_name(r1_raw_shop, r1_shop, r1_domain),
                "total": r1_total,
                "currency": r1_currency,
                "status": r1_status,
            }
        elif gm_id is not None:
            base = _receipt_shop_name(gm_raw_shop, gm_shop, gm_domain)
            extra = int(g_count) - 1
            shop_name = (f"{base} +{extra}" if base else f"+{extra}") if extra > 0 else base
            result[(acct_id, entry_ref)] = {
                "receipt_id": gm_id,
                "shop_name": shop_name,
                "total": g_total,
                "currency": g_currency,
                "status": g_status,
            }
    return result


def _wire_transaction(row):
    metadata = row["metadata"]
    accounts = row["_counterparty_accounts"]
    account_key, masked = accounts[0] if len(accounts) == 1 else (None, None)
    return {"account_id": row["account_id"], "entry_reference": row["entry_reference"],
            **{field: row["payload"].get(field) for field in _PAYLOAD_FIELDS},
            "source": row["source"], "observed_at": row["observed_at"], "api_observed_at": row["api_observed_at"],
            "fingerprint": row["financial_fp"], "transfer_fingerprint": row["transfer_fp"],
            "counterparty_account_key": account_key, "counterparty_account": masked,
            "annotation": {key: value for key, value in row["annotation"].items() if key != "budget_period"},
            "effective": row["effective"], "transfer": row["transfer"],
            "metadata": None if metadata is None else {key: metadata.get(key) for key in ("creditor_name", "debtor_name", "mcc")}}


def _month_settings_for_list(owner):
    """The month settings, or ``None``. A broken configuration stops the month budget, but not the list of entries."""
    try:
        return month_budget_mod.owner_month_settings(owner)
    except BudgetConfigError:
        return None


def _counts_towards(row, settings):
    """The month that a budget income counts towards, and the ones the owner can choose. ``None`` for other entries."""
    effective = row["effective"]
    if (settings is None or effective["kind"] != "income"
            or effective["category_id"] not in settings.income_category_ids):
        return None
    posted, start_day = core.effective_date(row["payload"]), settings.income_window_start_day
    choices = month_budget_mod.income_period_choices(posted, start_day)
    period = month_budget_mod.income_period(row, posted, start_day)
    # A choice made before the start day of the window changed stays visible.
    return {"period": period, "automatic": choices[1], "choices": sorted({*choices, period})}


def _currency(value):
    if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[A-Z]{3}", value, re.ASCII)):
        raise AnalyticsError()
    return value


def _forecast_query(months=None, currency=None):
    try:
        return forecast_mod.validate_forecast_query(months, currency)
    except forecast_mod.ForecastInputError:
        raise AnalyticsError() from None


def _monthly_budget_query(period=None, currency=None):
    try:
        return month_budget_mod.validate_monthly_budget_query(period, currency)
    except month_budget_mod.MonthInputError:
        raise AnalyticsError() from None


def _monthly_budget_charts_query(period=None, currency=None, history=None):
    try:
        return month_budget_mod.validate_monthly_budget_charts_query(period, currency, history)
    except month_budget_mod.MonthInputError:
        raise AnalyticsError() from None


def _settled_mark(row):
    return None if row is None else {"on": month_budget_mod.warsaw_date(row.settled_at)[0], "amount": row.amount}


def _projection_revision(session, owner):
    revision = db.BudgetProjectionRevision
    return session.execute(
        select(revision.generation, revision.revision).where(revision.owner == owner)
    ).one()


def clear_projection_cache():
    with _cache_lock:
        _cache.clear()
        _row_cache.clear()


def _cached_rows(key):
    with _cache_lock:
        value = _row_cache.get(key)
        if value is not None:
            _row_cache.move_to_end(key)
        return value


def _remember_rows(key, value):
    with _cache_lock:
        for other in [item for item in _row_cache if item[:2] == key[:2]]:
            del _row_cache[other]
        _row_cache[key] = value
        while len(_row_cache) > CACHE_ENTRIES:
            _row_cache.popitem(last=False)


def _cached(key):
    with _cache_lock:
        value = _cache.get(key)
        if value is not None:
            _cache.move_to_end(key)
        return value


def _remember(key, value):
    with _cache_lock:
        for other in [item for item in _cache if item[:2] == key[:2]]:
            del _cache[other]  # one projection per database and owner
        _cache[key] = value
        while len(_cache) > CACHE_ENTRIES:
            _cache.popitem(last=False)


def _stopped(stop) -> bool:
    return stop is not None and bool(stop())


def _load_warm_target(store, owner: str, stop):
    with store.sessions() as session:
        session.execute(text("BEGIN"))
        if _stopped(stop):
            return None
        try:
            store._owner(session, owner)
        except (BudgetAccessDenied, BudgetUsersBackendRequired):
            return False
        context = store._rule_key_context(required=False) or (None, None)
        _secret, key_id = context
        key = (session.get_bind(), owner, MAX_ROWS, MAX_EDGES, key_id, core.CLASSIFICATION_VERSION,
               _projection_revision(session, owner))
        existing = _cached(key)
        candidate = None
        if existing is None:
            if _stopped(stop):
                return None
            candidate = store._account_projection(session, owner, rule_key_context=context)
            _transfer_projection(candidate)
            del candidate["_accounts"]
        base = candidate if existing is None else existing
        fingerprints = {
            (row["account_id"], row["entry_reference"]): row["financial_fp"] for row in base["transactions"]
        }
        merchants = _unambiguous_receipt_merchants(_receipt_merchant_rows(session, owner), fingerprints)
        loan_rows = _compute_loan_rows(base["transactions"])
        if candidate is not None:
            candidate["receipt_merchants"] = merchants
            candidate["_forecast_loan_rows"] = loan_rows
        return key, existing, candidate, merchants, loan_rows


def _needs_recurring_warmup(existing, merchants, loan_rows) -> tuple[bool, bool]:
    same_merchants = existing is not None and existing.get("receipt_merchants") == merchants
    need_recurring = not same_merchants or "_recurring" not in existing
    need_forecast = bool(loan_rows) and (not same_merchants or "_forecast_recurring" not in existing)
    return need_recurring, need_forecast


def _remember_warm_candidate(key, value):
    cand_gen, cand_rev = key[6]
    with _cache_lock:
        existing = _cache.get(key)
        if existing is not None:
            _cache.move_to_end(key)
            return existing, False
        same_owner = [item for item in _cache if item[:2] == key[:2]]
        if any(item[:-1] != key[:-1] or item[6][0] != cand_gen or item[6][1] >= cand_rev for item in same_owner):
            return None, False
        for other in same_owner:
            del _cache[other]
        _cache[key] = value
        while len(_cache) > CACHE_ENTRIES:
            _cache.popitem(last=False)
        return value, True


def _publish_candidate_snapshot(key, candidate, merchants, loan_rows, stop):
    with _read_lock:
        if _stopped(stop):
            return None
        live, inserted = _remember_warm_candidate(key, candidate)
        if live is not None and not inserted:
            live.setdefault("_forecast_loan_rows", loan_rows)
            live.setdefault("receipt_merchants", merchants)
        return live


def _publish_warmed_recurring(key, merchants, loan_rows, recurring_hints, forecast_hints, stop) -> bool:
    with _read_lock:
        if _stopped(stop):
            return False
        live = _cached(key)
        if live is None:
            return False
        live.setdefault("_forecast_loan_rows", loan_rows)
        live.setdefault("receipt_merchants", merchants)
        if live.get("receipt_merchants") == merchants:
            if recurring_hints is not None:
                live.setdefault("_recurring", recurring_hints)
            if forecast_hints is not None:
                live.setdefault("_forecast_recurring", forecast_hints)
        return True


class BudgetAnalyticsViews(BudgetAnalyticsStore):
    def _projection(self, session, owner):
        """Shared, read-only projection for this transaction's committed state; callers never mutate it."""
        BudgetHTTPStore._owner(session, owner)
        context = self._rule_key_context(required=False) or (None, None)
        _secret, key_id = context
        # Authorization has pinned the SQLite snapshot shared by the revision
        # and the ledger rows. The engine fences a reopened or replaced file.
        key = (session.get_bind(), owner, MAX_ROWS, MAX_EDGES, key_id, core.CLASSIFICATION_VERSION,
               _projection_revision(session, owner))
        value = _cached(key)
        if value is None:
            # Callers hold _read_lock while the read snapshot is materialized.
            value = self._account_projection(session, owner, rule_key_context=context)
            _transfer_projection(value)
            del value["_accounts"]  # ORM rows never outlive their session
            _remember(key, value)
        return value

    def _warm_owner_unbound(self, owner: str, stop) -> bool:
        if _stopped(stop):
            return False
        loaded = _load_warm_target(self, owner, stop)
        if not isinstance(loaded, tuple):
            return False
        key, existing, candidate, merchants, loan_rows = loaded
        if candidate is not None:
            existing = _publish_candidate_snapshot(key, candidate, merchants, loan_rows, stop)
            if existing is None:
                return False
        need_recurring, need_forecast = _needs_recurring_warmup(existing, merchants, loan_rows)
        if not need_recurring and not need_forecast:
            return True
        if _stopped(stop):
            return False
        detached = {**existing, "receipt_merchants": merchants}
        recurring_hints = (
            _recurring_hints(detached, _remittance_preferences(loan_rows), revive_rules=False)
            if need_recurring else None
        )
        forecast_hints = (
            _recurring_hints(detached, loan_rows, revive_rules=True)
            if need_forecast and not _stopped(stop) else None
        )
        if _stopped(stop):
            return False
        return _publish_warmed_recurring(key, merchants, loan_rows, recurring_hints, forecast_hints, stop)

    def warm_owner(self, owner: str, *, stop=None) -> bool:
        """Materialize and cache the shared ledger and recurring projections for ``owner``."""
        return contextvars.Context().run(self._warm_owner_unbound, owner, stop)

    def _receipt_links(self, session, owner, device_id=None):
        """Whether to project linked receipts; a yes adds ``budget.receipts.match`` to the
        permissions the response depends on, so the final binding check re-verifies it (#413)."""
        allowed = _can_view_receipt_links(session, owner, device_id, self._viewer)
        if allowed:
            self.response_permissions = self.response_permissions | {"budget.receipts.match"}
        return allowed

    def _freshness(self, session, snapshot, now):
        owner = snapshot["owner"]
        connections = {row.id: row for row in session.scalars(select(db.BudgetConnection).where(db.BudgetConnection.owner == owner))}
        components = {(row.account_id, row.operation): row for row in session.scalars(select(db.BudgetComponent).join(db.BudgetAccount).where(
            db.BudgetAccount.owner == owner, db.BudgetAccount.enabled, db.BudgetAccount.closed.is_(False)))}
        accounts = session.scalars(select(db.BudgetAccount).join(db.BudgetConnection).where(
            db.BudgetAccount.owner == owner, db.BudgetConnection.owner == owner, db.BudgetAccount.enabled,
            db.BudgetAccount.closed.is_(False)).order_by(db.BudgetAccount.id))
        shared = {key: self._shared_state(session, row) for key, row in connections.items()}
        return [{"account_id": account.id, **{operation: self._component_status(
            components.get((account.id, operation)), operation, account, connections[account.connection_id], now,
            shared[account.connection_id]) for operation in ("transactions", "balances")}}
            for account in accounts]

    def overview(self, owner, period, *, currency=None):
        start, end = core.parse_period(period)
        currency = _currency(currency)
        with _read_lock, self._read(owner) as session:
            snapshot = self._projection(session, owner)
            rows = _period_rows(snapshot, start, end, currency)
            months = defaultdict(list)
            for row in rows:
                months[core.effective_date(row["payload"])[:7]].append(row)
            transfers = _period_transfers(snapshot, start, end, currency)
            summary = {status: sum(row["status"] == status for row in transfers)
                       for status in ("suggested", "accepted", "review", "rejected", "boundary")}
            summary["scan_limited"] = snapshot["_scan_limited"]
            return {"period": period, "start": start, "end": end, "snapshot_digest": snapshot["digest"],
                    "scope": {**snapshot["counts"], "freshness": self._freshness(session, snapshot, self._now())},
                    "currencies": _totals(rows), "months": [{"month": month, "currencies": _totals(values)}
                        for month, values in sorted(months.items())],
                    "categories": _category_totals(
                        rows, snapshot["categories"], split_one_offs=True,
                        pass_through_category_id=_mortgage_pass_through_category(owner),
                        one_off_secret=self._cursor_secret),
                    "transfer_summary": summary}

    def _cursor_encode(self, context, snapshot, index, now):
        payload = {"context": context, "snapshot": snapshot, "index": index, "issued": now, "expires": now + CURSOR_TTL}
        data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        nonce = os.urandom(12)
        return base64.urlsafe_b64encode(nonce + self._cipher.encrypt(nonce, data, _DOMAIN)).rstrip(b"=").decode("ascii")

    def _cursor_index(self, cursor, context, snapshot, now):
        if cursor is None:
            return 0
        try:
            if not isinstance(cursor, str) or not 1 <= len(cursor) <= MAX_CURSOR:
                raise ValueError
            raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
            payload = json.loads(self._cipher.decrypt(raw[:12], raw[12:], _DOMAIN))
            if (not isinstance(payload, dict) or set(payload) != {"context", "snapshot", "index", "issued", "expires"}
                    or payload["context"] != context or type(payload["index"]) is not int or payload["index"] < 0):
                raise ValueError
            issued, expires = payload["issued"], payload["expires"]
            if (type(issued) not in (int, float) or type(expires) not in (int, float)
                    or not math.isfinite(issued) or not math.isfinite(expires)
                    or not issued <= now < expires <= issued + CURSOR_TTL):
                raise ValueError
        except (ValueError, TypeError, InvalidTag, RecursionError, OverflowError):
            raise AnalyticsError() from None
        if payload["snapshot"] != snapshot:
            raise AnalyticsError("budget_analytics_stale_cursor", 409)
        return payload["index"]

    def _page(self, rows, cursor, filters, snapshot):
        limit, now = filters["limit"], self._now()
        if type(limit) is not int or not 1 <= limit <= 200:
            raise AnalyticsError()
        if self._viewer not in (None, filters["owner"]):
            filters = {**filters, "actor": self._viewer}  # a delegate's cursor never replays for anyone else (#413)
        context = core.projection_digest(filters)
        index = self._cursor_index(cursor, context, snapshot, now)
        if index > len(rows):
            raise AnalyticsError()
        end = min(len(rows), index + limit)
        next_cursor = self._cursor_encode(context, snapshot, end, now) if end < len(rows) else None
        return rows[index:end], next_cursor

    def _validate_transaction_filters(self, category_id, kind, query):
        if kind is not None and (not isinstance(kind, str) or kind not in _KINDS):
            raise AnalyticsError()
        if category_id is not None and (not isinstance(category_id, str) or not category_id or len(category_id) > 128):
            raise AnalyticsError()
        if query is not None and (not isinstance(query, str) or len(query) > 256):
            raise AnalyticsError()
        return None if query is None else query.casefold().strip()

    def _transactions_response(self, owner, period, start, end, cursor, filters, select_rows, *,
                               include_receipts=False, include_income_months=False):
        category_id, kind, query = filters["category_id"], filters["kind"], filters["query"]
        with _read_lock, self._read(owner) as session:
            snapshot = self._projection(session, owner)
            if (category_id not in (None, "uncategorised")
                    and category_id not in {row["id"] for row in snapshot["categories"]}):
                raise AnalyticsError("budget_analytics_not_found", 404)
            rows = [row for row in select_rows(snapshot) if _row_filter(row, category_id, kind, query)]
            rows.sort(key=lambda row: (core.effective_date(row["payload"]), row["account_id"], row["entry_reference"]),
                      reverse=True)
            page, next_cursor = self._page(rows, cursor, filters, snapshot["digest"])
            wired = deepcopy([_wire_transaction(row) for row in page])
            if include_income_months:
                settings = _month_settings_for_list(owner)
                for item, row in zip(wired, page):
                    item["annotation"]["budget_period"] = row["annotation"]["budget_period"]
                    item["counts_towards"] = _counts_towards(row, settings)
            if include_receipts and self._receipt_links(session, owner, self._viewer_device):
                receipts_by_key = (
                    _linked_receipts_for_transactions(
                        session, owner, [(row["account_id"], row["entry_reference"]) for row in page],
                    )
                    if page
                    else {}
                )
                for item in wired:
                    item["receipt"] = receipts_by_key.get((item["account_id"], item["entry_reference"]))
            return {"period": period, "start": start, "end": end, "snapshot_digest": snapshot["digest"],
                    "transactions": wired, "filtered_total": len(rows),
                    "next_cursor": next_cursor}

    def transactions(self, owner, period, *, currency=None, category_id=None, kind=None, query=None, limit=50,
                     cursor=None, include_receipts=False, include_income_months=False):
        start, end = core.parse_period(period)
        currency = _currency(currency)
        query = self._validate_transaction_filters(category_id, kind, query)
        filters = {"owner": owner, "operation": "transactions", "period": period, "currency": currency,
                   "category_id": category_id, "kind": kind, "query": query, "limit": limit}
        return self._transactions_response(
            owner, period, start, end, cursor, filters,
            lambda snapshot: _period_rows(snapshot, start, end, currency),
            include_receipts=include_receipts, include_income_months=include_income_months,
        )

    def uncategorised(self, owner, period=None):
        # Older browser builds may send the month of their transaction view.
        _monthly_budget_query(period)
        try:
            end, _ = month_budget_mod.warsaw_date(self._now())
        except month_budget_mod.MonthDataError:
            raise AnalyticsError(_DATA_ERROR, 500) from None
        today = date.fromisoformat(end)
        year = today.year - 1
        anniversary_day = min(today.day, monthrange(year, today.month)[1])
        start = (date(year, today.month, anniversary_day) + timedelta(days=1)).isoformat()
        with _read_lock, self._read(owner) as session:
            snapshot = self._projection(session, owner)
            return {"groups": uncategorised_mod.groups(
                session, snapshot, _period_rows(snapshot, start, end, None),
                include_receipts=self._receipt_links(session, owner),
            )}

    def transactions_by_keys(self, owner, *, row_keys, currency=None, category_id=None, kind=None, query=None,
                             limit=50, cursor=None, include_receipts=False, include_income_months=False):
        if row_keys is None:
            raise AnalyticsError()
        parsed_keys = core.parse_row_keys(row_keys)
        currency = _currency(currency)
        query = self._validate_transaction_filters(category_id, kind, query)
        filters = {"owner": owner, "operation": "transactions-by-keys",
                   "row_keys": [list(item) for item in parsed_keys], "currency": currency,
                   "category_id": category_id, "kind": kind, "query": query, "limit": limit}
        key_set = set(parsed_keys)
        return self._transactions_response(
            owner, "", "", "", cursor, filters,
            lambda snapshot: [row for row in snapshot["transactions"]
                              if (row["account_id"], row["entry_reference"]) in key_set
                              and (currency is None or row["payload"]["currency"] == currency)],
            include_receipts=include_receipts, include_income_months=include_income_months,
        )

    def transfers(self, owner, period, *, currency=None, status="suggested", limit=50, cursor=None):
        start, end = core.parse_period(period)
        currency = _currency(currency)
        if status not in ("suggested", "accepted", "review", "boundary", "rejected", "undone"):
            raise AnalyticsError()
        filters = {"owner": owner, "operation": "transfers", "period": period, "currency": currency,
                   "status": status, "limit": limit}
        with _read_lock, self._read(owner) as session:
            snapshot = self._projection(session, owner)
            rows = [row for row in _period_transfers(snapshot, start, end, currency) if row["status"] == status]
            rows.sort(key=lambda row: (max(row["debit"]["date"] or "", row["credit"]["date"] or ""),
                                       row["debit"]["account_id"], row["debit"]["entry_reference"],
                                       row["credit"]["account_id"], row["credit"]["entry_reference"]), reverse=True)
            page, next_cursor = self._page(rows, cursor, filters, snapshot["digest"])
            return {"period": period, "start": start, "end": end, "snapshot_digest": snapshot["digest"],
                    "transfers": deepcopy(page), "filtered_total": len(rows), "next_cursor": next_cursor,
                    "scan_limited": snapshot["_scan_limited"]}

    def recurring(self, owner, *, currency=None, include_report_dates=False):
        from .recurring import RULE_VERSION

        currency = _currency(currency)
        with _read_lock, self._read(owner) as session:
            snapshot = _merchant_snapshot(session, owner, self._projection(session, owner))
            hints = _currency_recurring_hints(snapshot, currency)
            page = _listed_recurring(hints)
            report_rows = ({(row["account_id"], row["entry_reference"]): row for row in snapshot["transactions"]}
                           if include_report_dates else None)
            return {"snapshot_digest": snapshot["digest"], "rule_version": RULE_VERSION,
                    "total_hints": len(hints), "truncated": len(hints) > MAX_RECURRING_HINTS,
                    "hints": [_wire_recurring(item, report_rows) for item in page]}

    def mortgage_reference_candidates(self, owner):
        """List distinct masked references from the owner's recurring hints, keyed with the rule key."""
        with _read_lock, self._read(owner) as session:
            secret, _key_id = self._rule_key_context()
            snapshot = self._projection(session, owner)
            _sync_receipt_merchants(session, owner, snapshot)
            candidates, last_dates = {}, {}
            for hint in _snapshot_recurring(snapshot):
                if hint.receipt_label:
                    continue
                for candidate in loan_reference_candidates(hint.label, owner=owner, secret=secret):
                    key = candidate["hash"]
                    candidates.setdefault(key, {**candidate, "label": candidate["label"][:256]})
                    last_dates[key] = max(last_dates.get(key, ""), hint.last_date)
            return {"candidates": _latest(list(candidates.values()), lambda candidate: last_dates[candidate["hash"]])}

    def spending_limits(self, owner, period, *, currency=None):
        from .spending_limits import RULE_VERSION

        if not isinstance(period, str) or len(period) != 7:
            raise AnalyticsError()
        start, end = core.parse_period(period)
        currency = _currency(currency)
        with _read_lock, self._read(owner) as session:
            snapshot = self._projection(session, owner)
            categories = {row["id"]: row for row in snapshot["categories"]}
            all_limits = [_dict(row, _CATEGORY_LIMIT_FIELDS) for row in session.scalars(
                select(db.BudgetCategoryLimit).where(db.BudgetCategoryLimit.owner == owner)
                .order_by(db.BudgetCategoryLimit.currency, db.BudgetCategoryLimit.category_id,
                          db.BudgetCategoryLimit.id))]
            if any(row["category_id"] not in categories for row in all_limits):
                raise AnalyticsError()
            limits_version = _limits_version(all_limits)
            filtered = all_limits if currency is None else [row for row in all_limits if row["currency"] == currency]
            totals = _category_totals(_period_rows(snapshot, start, end, currency), snapshot["categories"])
            statuses = _spending_limit_statuses(owner, period, filtered, totals, categories)
            return {"period": period, "start": start, "end": end, "snapshot_digest": snapshot["digest"],
                    "limits_version": limits_version, "rule_version": RULE_VERSION,
                    "limits": filtered, "statuses": statuses}

    @staticmethod
    def _ledger_as_of(session, owner, evaluation_date, *, closed=False):
        selected = select(db.BudgetAccount.id).join(db.BudgetConnection).where(
            db.BudgetAccount.owner == owner, db.BudgetConnection.owner == owner, db.BudgetAccount.enabled,
            db.BudgetAccount.closed.is_(closed))
        component_ts = session.scalar(select(func.max(db.BudgetComponent.last_success)).where(
            db.BudgetComponent.account_id.in_(selected), db.BudgetComponent.operation == "transactions"))
        tx_ts = session.scalar(select(func.max(db.BudgetTransaction.observed_at)).where(
            db.BudgetTransaction.account_id.in_(selected), db.BudgetTransaction.uncertain.is_(False)))
        stamps = [ts for ts in (component_ts, tx_ts) if ts is not None]
        if not stamps:
            return None
        observed = datetime.fromtimestamp(max(stamps), timezone.utc).date().isoformat()
        return min(observed, evaluation_date)

    @classmethod
    def _ledger_freshness(cls, session, owner, evaluation_date):
        has_open = session.scalar(
            select(db.BudgetAccount.id).join(db.BudgetConnection).where(
                db.BudgetAccount.owner == owner, db.BudgetConnection.owner == owner,
                db.BudgetAccount.enabled, db.BudgetAccount.closed.is_(False),
            ).limit(1)
        ) is not None
        return cls._ledger_as_of(session, owner, evaluation_date, closed=not has_open), has_open

    def _mortgage_reminders_in_session(self, session, owner, evaluation_date, *, use_cache=True):
        from .mortgage_reminders import MortgageLimitError, evaluate_mortgage_reminders

        key_context = self._rule_key_context(required=False)
        rows = list(session.scalars(
            select(db.BudgetMortgageSchedule).where(db.BudgetMortgageSchedule.owner == owner)
            .order_by(db.BudgetMortgageSchedule.id)))
        payments_by_schedule = defaultdict(list)
        for payment in session.scalars(
            select(db.BudgetMortgagePayment).where(db.BudgetMortgagePayment.owner == owner)
            .order_by(db.BudgetMortgagePayment.schedule_id, db.BudgetMortgagePayment.month)):
            payments_by_schedule[payment.schedule_id].append(payment.month)
        schedules = [self._mortgage_schedule_dict(row, payments_by_schedule[row.id], key_context) for row in rows]
        ledger_as_of, has_open_accounts = self._ledger_freshness(session, owner, evaluation_date)
        models = _mortgage_models(owner, schedules)
        try:
            reminders = evaluate_mortgage_reminders(owner, evaluation_date, models,
                                                    ledger_as_of=ledger_as_of,
                                                    has_open_accounts=has_open_accounts)
            auto_paid = {}
            if key_context is not None and any(model.enabled and model.match_references for model in models):
                snapshot = self._projection(session, owner) if use_cache else self._account_projection(session, owner)
                _sync_receipt_merchants(session, owner, snapshot)
                auto_paid = forecast_mod.schedule_evidence_paid_months(
                    owner=owner,
                    evaluation_date=evaluation_date,
                    account_timestamps=self._forecast_account_timestamps(session, owner),
                    schedules=models,
                    hints=month_forecast_mod.moved_series(
                        _forecast_recurring(snapshot), snapshot["transactions"],
                        self._closed_accounts(session, owner), evaluation_date=evaluation_date),
                    reference_secret=key_context[0],
                )
            for row in schedules:
                row["auto_paid_months"] = sorted(auto_paid.get(row["id"], ()))
            if auto_paid:
                models = [replace(model, auto_paid_months=auto_paid[model.schedule_id])
                          if model.schedule_id in auto_paid else model for model in models]
                reminders = evaluate_mortgage_reminders(owner, evaluation_date, models,
                                                        ledger_as_of=ledger_as_of,
                                                        has_open_accounts=has_open_accounts)
        except MortgageLimitError:
            raise AnalyticsError(_LIMIT_ERROR, 413) from None
        except (MortgageInputError, forecast_mod.ForecastDataError):
            raise AnalyticsError(_DATA_ERROR, 500) from None
        return schedules, ledger_as_of, reminders

    def mortgages(self, owner, *, include_match_references=False, include_auto_paid_months=False):
        """Evaluate owner-private mortgage schedules against server UTC today in one read snapshot."""
        from .mortgage_reminders import RULE_VERSION

        evaluation_date = datetime.fromtimestamp(self._now(), timezone.utc).date().isoformat()
        with _read_lock, self._read(owner) as session:
            schedules, ledger_as_of, reminders = self._mortgage_reminders_in_session(
                session, owner, evaluation_date)
            if not include_auto_paid_months:
                for schedule in schedules:
                    schedule.pop("auto_paid_months", None)
            result = {
                "evaluation_date": evaluation_date,
                "evaluation_timezone": "UTC",
                "ledger_as_of": ledger_as_of,
                "schedules_version": _schedules_version(owner, schedules),
                "rule_version": RULE_VERSION,
                "schedules": schedules,
                "reminders": [_wire_mortgage_reminder(item) for item in reminders],
            }
            # Links need the rule key. Without it the response reads like a client before 0.64.0.
            if include_match_references and self._rule_key_context(required=False) is not None:
                result["match_references_supported"] = True
            else:
                for schedule in schedules:
                    schedule.pop("match_references")
            return result

    @staticmethod
    def _forecast_account_timestamps(session, owner):
        account = db.BudgetAccount
        component = db.BudgetComponent
        transaction = db.BudgetTransaction
        component_ts = select(component.last_success).where(
            component.account_id == account.id, component.operation == "transactions").scalar_subquery()
        tx_ts = select(func.max(transaction.observed_at)).where(
            transaction.account_id == account.id, transaction.uncertain.is_(False)).scalar_subquery()
        rows = session.execute(select(account.id, component_ts, tx_ts).join(db.BudgetConnection).where(
            account.owner == owner, db.BudgetConnection.owner == owner, account.enabled, account.closed.is_(False)))
        return {account_id: (component_stamp, tx_stamp) for account_id, component_stamp, tx_stamp in rows}

    def _forecast_schedules(self, session, owner, key_context):
        schedule = db.BudgetMortgageSchedule
        payment = db.BudgetMortgagePayment
        rows = list(session.scalars(select(schedule).where(schedule.owner == owner)
                                    .order_by(schedule.id).limit(MAX_SCHEDULES + 1)))
        if len(rows) > MAX_SCHEDULES:
            raise forecast_mod.ForecastLimitError()
        paid = {row.id: [] for row in rows}
        payments = session.execute(select(payment.schedule_id, payment.month).where(payment.owner == owner)
                                   .order_by(payment.schedule_id, payment.month).execution_options(yield_per=256))
        for schedule_id, month in payments:
            if schedule_id not in paid:
                raise forecast_mod.ForecastDataError()
            marks = paid[schedule_id]
            if len(marks) >= MAX_PAID_MONTHS:
                raise forecast_mod.ForecastLimitError()
            marks.append(month)
        return [self._mortgage_schedule_dict(row, paid[row.id], key_context) for row in rows]

    def forecast(self, owner, *, months=None, currency=None, include_match_references=True, include_schedule_links=False,
                 include_late_paid_links: bool = False):
        """Project private commitments from one read-only SQLite snapshot."""
        months, currency = _forecast_query(months, currency)
        # Schedules and hints key references with one rule key read. Without it nothing links by reference.
        key_context = self._rule_key_context(required=False)
        try:
            with _read_lock, self._read(owner) as session:
                evaluation_date = datetime.fromtimestamp(self._now(), timezone.utc).date().isoformat()
                snapshot = _merchant_snapshot(session, owner, self._projection(session, owner))
                schedules = self._forecast_schedules(session, owner, key_context)
                schedules_version = _schedules_version(owner, schedules)
                account_timestamps = self._forecast_account_timestamps(session, owner)
                closed_ledger_as_of = (
                    None if account_timestamps else self._ledger_as_of(session, owner, evaluation_date, closed=True)
                )
                schedule_models = _mortgage_models(owner, schedules)
                hints = _forecast_recurring(snapshot)
                closed_accounts = self._closed_accounts(session, owner)
            # The detached inputs describe one SQLite snapshot. Pairing needs no shared lock.
            hints = month_forecast_mod.moved_series(
                hints, snapshot["transactions"], closed_accounts, evaluation_date=evaluation_date)
            baselines, estimator, conflicts = forecast_mod.baselines_for_snapshot(
                snapshot, evaluation_date, hints, schedule_models, account_timestamps=account_timestamps)
            result = forecast_mod.evaluate_forecast(
                owner=owner, evaluation_date=evaluation_date, months=months, currency=currency,
                account_timestamps=account_timestamps, excluded_accounts=snapshot["counts"]["excluded_accounts"],
                schedules=schedule_models,
                hints=month_forecast_mod.without_closed_series(hints, closed_accounts),
                snapshot_digest=snapshot["digest"], schedules_version=schedules_version,
                baselines=baselines, baseline_estimator=estimator, baseline_conflicts=conflicts,
                include_schedule_links=include_schedule_links,
                include_late_paid_links=include_late_paid_links,
                reference_secret=None if key_context is None else key_context[0],
                closed_ledger_as_of=closed_ledger_as_of,
            )
            if not include_match_references:
                for match in result["deduplications"]:
                    match.pop("match_type", None)
                    match.pop("amount_delta", None)
            return result
        except forecast_mod.ForecastLimitError:
            raise AnalyticsError(_LIMIT_ERROR, 413) from None
        except forecast_mod.ForecastDataError:
            raise AnalyticsError(_DATA_ERROR, 500) from None
        except AnalyticsError as exc:
            if exc.status == 400:
                raise AnalyticsError(_DATA_ERROR, 500) from None
            raise

    def loans(self, owner, *, months=None, currency=None):
        """Evaluate owner-private loan/mortgage schedules, linked insurance, and unlinked loan debits."""
        horizon, target_currency = _forecast_query(months, currency)
        key_context = self._rule_key_context(required=False)
        try:
            with _read_lock, self._read(owner) as session:
                evaluation_date = datetime.fromtimestamp(self._now(), timezone.utc).date().isoformat()
                snapshot = _merchant_snapshot(session, owner, self._projection(session, owner))
                schedules = self._forecast_schedules(session, owner, key_context)
                schedules_version = _schedules_version(owner, schedules)
                account_timestamps = self._forecast_account_timestamps(session, owner)
                ledger_as_of = self._ledger_as_of(session, owner, evaluation_date, closed=not account_timestamps)
                schedule_models = _mortgage_models(owner, schedules)
                hints = _forecast_recurring(snapshot)
                closed_accounts = self._closed_accounts(session, owner)
            return loans_mod.evaluate_loans(
                owner=owner,
                evaluation_date=evaluation_date,
                ledger_as_of=ledger_as_of,
                months=horizon,
                currency=target_currency,
                account_timestamps=account_timestamps,
                excluded_accounts=snapshot["counts"]["excluded_accounts"],
                schedules=schedule_models,
                hints=month_forecast_mod.moved_series(
                    hints, snapshot["transactions"], closed_accounts, evaluation_date=evaluation_date),
                snapshot_digest=snapshot["digest"],
                schedules_version=schedules_version,
                reference_secret=None if key_context is None else key_context[0],
            )
        except (loans_mod.LoansLimitError, forecast_mod.ForecastLimitError):
            raise AnalyticsError(_LIMIT_ERROR, 413) from None
        except (loans_mod.LoansDataError, forecast_mod.ForecastDataError):
            raise AnalyticsError(_DATA_ERROR, 500) from None
        except AnalyticsError as exc:
            if exc.status == 400:
                raise AnalyticsError(_DATA_ERROR, 500) from None
            raise

    @staticmethod
    def _selected_transaction_component_timestamps(session, owner):
        account = db.BudgetAccount
        component = db.BudgetComponent
        component_ts = select(component.last_success).where(
            component.account_id == account.id, component.operation == "transactions").scalar_subquery()
        rows = session.execute(select(account.id, component_ts).join(db.BudgetConnection).where(
            account.owner == owner, db.BudgetConnection.owner == owner, account.enabled, account.closed.is_(False)))
        return {account_id: stamp for account_id, stamp in rows}

    @staticmethod
    def _closed_accounts(session, owner):
        return frozenset(session.scalars(select(db.BudgetAccount.id).where(
            db.BudgetAccount.owner == owner, db.BudgetAccount.closed)))

    @staticmethod
    def _selected_card_exposure_inputs(session, owner):
        rows = session.execute(
            select(db.BudgetAccount.id, db.BudgetAccount.balances_json)
            .join(db.BudgetConnection)
            .where(
                db.BudgetAccount.owner == owner,
                db.BudgetConnection.owner == owner,
                db.BudgetAccount.enabled,
                db.BudgetAccount.closed.is_(False),
                db.BudgetAccount.kind == "credit_card",
                db.BudgetAccount.kind_confirmed_at.is_not(None),
            )
            .order_by(db.BudgetAccount.id)
        ).all()
        if not rows:
            return {}, {}, {}
        card_ids = [account_id for account_id, _ in rows]
        balances = {}
        for account_id, raw_balances in rows:
            try:
                parsed = json.loads(raw_balances)
            except (ValueError, TypeError):
                raise AnalyticsError(_DATA_ERROR, 500) from None
            if not isinstance(parsed, list):
                raise AnalyticsError(_DATA_ERROR, 500)
            balances[account_id] = parsed
        comp_rows = session.execute(
            select(db.BudgetComponent.account_id, db.BudgetComponent.last_success).where(
                db.BudgetComponent.account_id.in_(card_ids),
                db.BudgetComponent.operation == "balances",
            )
        )
        balance_timestamps = {account_id: stamp for account_id, stamp in comp_rows}
        try:
            credit_limits = load_credit_limits(session, card_ids)
        except BudgetStoreError:
            raise AnalyticsError(_DATA_ERROR, 500) from None
        return balances, credit_limits, balance_timestamps

    def _month_forecast(self, session, owner, snapshot, *, settings, evaluated_at, currency, key_context,
                        include_liquidity, include_savings_runway=False, accounts, in_transit):
        """The month-end forecast with everything it needs besides the ledger, from the same snapshot.

        With ``include_savings_runway`` also how long the savings last, from the same money overview.
        """
        # The money overview uses income only. The month evaluation checks every row itself.
        income = [row for row in snapshot["transactions"] if row["effective"]["kind"] == "income"]
        evaluation_date = month_budget_mod.warsaw_date(evaluated_at)[0]
        currency = month_budget_mod.validate_monthly_budget_query(None, currency)[1]
        money = money_mod.evaluate_money(evaluated_at=evaluated_at, accounts=accounts, transactions=income,
                                         categories=snapshot["categories"], settings=settings,
                                         in_transit=in_transit)
        forecast = month_forecast_mod.MonthForecast(
            include_liquidity=include_liquidity,
            owner=owner, evaluation_date=evaluation_date, currency=currency,
            hints=month_forecast_mod.joined_series(
                _forecast_recurring(_merchant_snapshot(session, owner, snapshot)),
                evaluation_date=evaluation_date),
            schedules=_mortgage_models(owner, self._forecast_schedules(session, owner, key_context)),
            account_timestamps=self._forecast_account_timestamps(session, owner), accounts=accounts, money=money,
            mortgage_category_id=None if settings.pass_through is None else settings.pass_through.mortgage_category_id,
            closed_accounts=self._closed_accounts(session, owner),
            reference_secret=None if key_context is None else key_context[0],
        )
        runway = None if not include_savings_runway else savings_runway_mod.SavingsRunway(
            evaluation_date=evaluation_date, currency=currency, money=money)
        return forecast, runway

    @staticmethod
    def _knows_savings(session, account_ids, currency):
        """Whether one of the accounts is for savings in ``currency``. An unknown currency can be this one."""
        account, display = db.BudgetAccount, db.BudgetAccountDisplay
        rows = session.execute(
            select(account.balances_json, display.currency).outerjoin(display, display.account_id == account.id)
            .where(account.id.in_(account_ids), account.kind == "savings", account.kind_confirmed_at.is_not(None)))
        try:
            currencies = [{row.currency, *observed_balance_currencies(row)} - {None} for row in rows]
        except (KeyError, TypeError, ValueError):
            raise AnalyticsError(_DATA_ERROR, 500) from None
        return any(currency in known or not known for known in currencies)

    def _month_result(self, session, owner, snapshot, *, period, currency, evaluated_at, settings, selected_only=False):
        """``selected_only`` leaves out the accounts that the owner hasn't selected, for a view that isn't the owner's."""
        currency = month_budget_mod.validate_monthly_budget_query(None, currency)[1]
        ended = month_result_mod.ended_period(period, month_budget_mod.warsaw_date(evaluated_at)[1])
        accounts = [row for row in snapshot["accounts"] if row["enabled"] or not selected_only]
        return month_result_mod.MonthResult(
            owner=owner, period=period, currency=currency, evaluated_at=evaluated_at, settings=settings,
            accounts=accounts, identities=snapshot["identities"], transfers=snapshot["_transfers"],
            savings_known=self._knows_savings(session, [row["id"] for row in accounts], currency),
            settled=_settled_mark(session.get(db.BudgetMonthSettlement, (owner, ended, currency))))

    def _evaluate_monthly_budget_snapshot(self, owner, *, period, currency, evaluator, include_pass_through_evidence,
                                          include_expected_rent_pass_through=False, include_forecast=False,
                                          include_month_result=False, include_income_suggestions=False,
                                          include_in_transit=False, include_left_out=False,
                                          include_allowance=False, include_liquidity=False,
                                          include_savings_runway=False):
        key_context = self._rule_key_context(required=False) if include_forecast else None
        try:
            with _read_lock, self._read(owner) as session:
                evaluated_at = float(self._now())
                _, current_month = month_budget_mod.warsaw_date(evaluated_at)
                if period is not None and period > current_month:
                    raise month_budget_mod.MonthInputError()
                month_configs = month_budget_mod.load_month_config()
                settings = None if month_configs is None else month_configs.get(owner)
                snapshot = self._projection(session, owner)
                evidence = None
                if include_pass_through_evidence and settings is not None and settings.pass_through is not None:
                    evidence = _mortgage_debit_evidence(session, owner, snapshot, currency)
                all_limits = [_dict(row, _CATEGORY_LIMIT_FIELDS) for row in session.scalars(
                    select(db.BudgetCategoryLimit).where(db.BudgetCategoryLimit.owner == owner)
                    .order_by(db.BudgetCategoryLimit.currency, db.BudgetCategoryLimit.category_id,
                              db.BudgetCategoryLimit.id))]
                account_timestamps = self._selected_transaction_component_timestamps(session, owner)
                account_kinds = {row["id"]: row["kind"] for row in snapshot["accounts"]
                                 if row["enabled"] and row["kind_confirmed_at"] is not None}
                card_balances, card_limits, card_balance_ts = self._selected_card_exposure_inputs(session, owner)
                in_transit = ()
                forecast = runway = None
                if settings is not None:
                    accounts = self._money_accounts(session, owner)
                    in_transit = _in_transit(owner, snapshot, accounts, evaluated_at)
                    if include_forecast and period in (None, current_month):
                        forecast, runway = self._month_forecast(
                            session, owner, snapshot, settings=settings, evaluated_at=evaluated_at, currency=currency,
                            key_context=key_context, include_liquidity=include_liquidity,
                            include_savings_runway=include_savings_runway, accounts=accounts, in_transit=in_transit)
                month_result = None if not include_month_result else self._month_result(
                    session, owner, snapshot, period=period, currency=currency, evaluated_at=evaluated_at,
                    settings=settings)
                result = evaluator(
                    owner=owner, period=period, currency=currency, evaluated_at=evaluated_at,
                    transactions=snapshot["transactions"], transfers=snapshot["_transfers"],
                    scan_limited=snapshot["_scan_limited"], categories=snapshot["categories"],
                    rules=snapshot["rules"], identities=snapshot["identities"], limits=all_limits,
                    account_component_timestamps=account_timestamps, account_kinds=account_kinds, settings=settings,
                    account_balances=card_balances, account_credit_limits=card_limits,
                    account_balance_timestamps=card_balance_ts, one_off_secret=self._cursor_secret,
                    mortgage_debit_evidence=evidence,
                    include_expected_rent_pass_through=include_expected_rent_pass_through,
                    closed_accounts=self._closed_accounts(session, owner), forecast=forecast,
                    month_result=month_result, include_income_suggestions=include_income_suggestions,
                    savings_runway=runway,
                    in_transit_keys=frozenset(
                        (item["from_account_id"], item["entry_reference"]) for item in in_transit
                    ),
                )
                if include_savings_runway:
                    # Like the forecast: null for a past month and without a configured budget.
                    result.get("budget", result).setdefault("savings_runway", None)
                if include_forecast:
                    shown = result.get("budget", result).setdefault("forecast", None)
                    if not include_in_transit and shown is not None and shown["savings"] is not None:
                        del shown["savings"]["in_transit"]
                    if not include_left_out and shown is not None:
                        del shown["everyday"]["left_out"]
                    if not include_allowance and shown is not None:
                        del shown["allowance"]
                return result
        except month_budget_mod.MonthInputError:
            raise AnalyticsError() from None
        except (month_budget_mod.MonthLimitError, forecast_mod.ForecastLimitError):
            raise AnalyticsError(_LIMIT_ERROR, 413) from None
        except (month_budget_mod.MonthDataError, forecast_mod.ForecastDataError, MortgageInputError):
            raise AnalyticsError(_DATA_ERROR, 500) from None
        except AnalyticsError as exc:
            if exc.status == 400:
                raise AnalyticsError(_DATA_ERROR, 500) from None
            raise

    def monthly_budget(self, owner, *, period=None, currency=None, include_pass_through_evidence=False,
                       include_expected_rent_pass_through=False, include_forecast=False, include_month_result=False,
                       include_income_suggestions=False, include_in_transit=False, include_left_out=False,
                       include_allowance=False, include_liquidity=False, include_savings_runway=False):
        """Evaluate owner-private monthly budget dashboard in one read-only SQLite snapshot."""
        period, currency = _monthly_budget_query(period, currency)
        return self._evaluate_monthly_budget_snapshot(
            owner, period=period, currency=currency, evaluator=month_budget_mod.evaluate_monthly_budget,
            include_pass_through_evidence=include_pass_through_evidence,
            include_expected_rent_pass_through=include_expected_rent_pass_through, include_forecast=include_forecast,
            include_month_result=include_month_result, include_income_suggestions=include_income_suggestions,
            include_in_transit=include_in_transit, include_left_out=include_left_out,
            include_allowance=include_allowance, include_liquidity=include_liquidity,
            include_savings_runway=include_savings_runway,
        )

    def monthly_budget_charts(self, owner, *, period=None, currency=None, history=None, include_pass_through_evidence=False,
                              include_expected_rent_pass_through=False, include_forecast=False,
                              include_month_result=False, include_income_suggestions=False,
                              include_in_transit=False, include_left_out=False,
                              include_allowance=False, include_liquidity=False, include_savings_runway=False):
        """Evaluate owner-private monthly budget dashboard and chart series in one read-only SQLite snapshot."""
        period, currency, history_months = _monthly_budget_charts_query(period, currency, history)
        return self._evaluate_monthly_budget_snapshot(
            owner,
            period=period,
            currency=currency,
            evaluator=lambda **kwargs: month_budget_mod.evaluate_monthly_budget_charts(**kwargs, history=history_months),
            include_pass_through_evidence=include_pass_through_evidence,
            include_expected_rent_pass_through=include_expected_rent_pass_through, include_forecast=include_forecast,
            include_month_result=include_month_result, include_income_suggestions=include_income_suggestions,
            include_in_transit=include_in_transit, include_left_out=include_left_out,
            include_allowance=include_allowance, include_liquidity=include_liquidity,
            include_savings_runway=include_savings_runway,
        )

    _ANY = object()

    def settle_month(self, owner, *, period, currency, amount, expected_settled=_ANY):
        """Mark an ended month as settled with savings, or take the mark back if ``amount`` is ``None``.

        ``amount`` is the result that the person saw. ``expected_settled`` optionally checks the settled mark they saw
        (``None`` means none). The mark is refused if either has changed since then.
        """
        period, currency = _monthly_budget_query(period, currency)
        if expected_settled is not self._ANY and expected_settled is not None:
            try:
                expected_day = date.fromisoformat(expected_settled["on"]).isoformat()
            except ValueError as exc:
                raise AnalyticsError() from exc
            expected_settled = {"on": expected_day, "amount": core.canonical_money(expected_settled["amount"])}
        now = float(self._now())
        if period >= month_budget_mod.warsaw_date(now)[1]:
            raise AnalyticsError()
        revision = None
        if amount is not None:
            amount = core.canonical_money(amount)
            with self._read(owner) as session:
                revision = _projection_revision(session, owner)
            result = self.monthly_budget(owner, period=period, currency=currency, include_month_result=True)["month_result"]
        with self.transaction(owner, "budget.edit") as session:
            self._owner(session, owner)
            # An unchanged revision means that the result, evaluated in between, still belongs to this ledger.
            if amount is not None and (_projection_revision(session, owner) != revision or result is None
                                       or result["amount"] != amount):
                raise AnalyticsError("budget_analytics_conflict", 409)
            row = session.get(db.BudgetMonthSettlement, (owner, period, currency))
            before = _settled_mark(row)
            if expected_settled is not self._ANY and before != expected_settled:
                raise AnalyticsError("budget_analytics_conflict", 409)
            changed = amount != (None if row is None else row.amount)
            if changed and amount is None:
                session.delete(row)
                row = None
            elif changed:
                row = session.merge(db.BudgetMonthSettlement(
                    owner=owner, period=period, currency=currency, amount=amount, settled_at=now))
            if changed:
                self._analytics_audit(session, owner, "month_settlement", f"{period}:{currency}",
                                      "undo" if amount is None else "settle", before, _settled_mark(row))
            return {"period": period, "currency": currency, "settled": _settled_mark(row), "changed": changed}

    @staticmethod
    def _money_accounts(session, owner, *, with_closed=False):
        """Every selected account with its stored balances, label and fetch time."""
        account, display, identity = db.BudgetAccount, db.BudgetAccountDisplay, db.BudgetAccountIdentity
        fetched_at = select(db.BudgetComponent.last_success).where(
            db.BudgetComponent.account_id == account.id, db.BudgetComponent.operation == "balances").scalar_subquery()
        transactions_fetched_at = select(db.BudgetComponent.last_success).where(
            db.BudgetComponent.account_id == account.id,
            db.BudgetComponent.operation == "transactions").scalar_subquery()
        rows = session.execute(
            select(account.id, account.kind, account.kind_confirmed_at, account.balances_json,
                   db.BudgetConnection.bank_name, display.product, display.currency, display.masked_suffix,
                   identity.identities_json, fetched_at, transactions_fetched_at, account.closed)
            .join(db.BudgetConnection)
            .outerjoin(display, display.account_id == account.id)
            .outerjoin(identity, and_(identity.account_id == account.id, identity.owner == account.owner))
            .where(account.owner == owner, db.BudgetConnection.owner == owner, account.enabled,
                   *(() if with_closed else (account.closed.is_(False),)))
            .order_by(account.id)).all()
        try:
            account_ids = [row[0] for row in rows]
            limits = load_credit_limits(session, account_ids)
            coverages = load_ledger_coverages(session, account_ids)
            holders = load_holders(session, account_ids)
            unresolved_by_account = defaultdict(list)
            coverage_blocked_accounts: set[str] = set()
            if account_ids:
                for acc_id, payload_raw in session.execute(
                    select(db.BudgetUnresolved.account_id, db.BudgetUnresolved.payload_json)
                    .where(db.BudgetUnresolved.account_id.in_(account_ids))
                    .order_by(db.BudgetUnresolved.account_id, db.BudgetUnresolved.ordinal)
                ):
                    unresolved_by_account[acc_id].append(json.loads(payload_raw))
                # Uncertain transactions and offline import quarantines also invalidate clean-read coverage (#714, #769).
                coverage_blocked_accounts.update(session.scalars(
                    select(db.BudgetTransaction.account_id)
                    .where(db.BudgetTransaction.account_id.in_(account_ids), db.BudgetTransaction.uncertain.is_(True))
                    .distinct()
                ))
                coverage_blocked_accounts.update(session.scalars(
                    select(db.BudgetImportBatch.account_id)
                    .join(db.BudgetImportUnresolved, db.BudgetImportUnresolved.batch_id == db.BudgetImportBatch.id)
                    .where(db.BudgetImportBatch.account_id.in_(account_ids))
                    .distinct()
                ))
            result = []
            for row in rows:
                label = account_label_mod.account_label(row[7], row[8])
                suffix = None if label is None else label[-account_label_mod.SUFFIX_LENGTH:]
                result.append({
                    "id": row[0], "kind": "unknown" if row[2] is None else row[1], "balances": json.loads(row[3]),
                    "bank_name": row[4], "product": row[5], "currency": row[6], "masked_suffix": suffix,
                    "fetched_at": row[9], "transactions_fetched_at": row[10], "credit_limit": limits.get(row[0]),
                    "holder": holders.get(row[0]), "ledger_coverage": coverages.get(row[0]),
                    "unresolved": unresolved_by_account[row[0]], "coverage_blocked": row[0] in coverage_blocked_accounts,
                    "closed": row[11],
                })
            return result
        except (BudgetStoreError, ValueError, TypeError):
            raise AnalyticsError(_DATA_ERROR, 500) from None

    def money(self, owner):
        """The money on the selected accounts and the income that came in, from one read-only snapshot."""
        try:
            with _read_lock, self._read(owner) as session:
                evaluated_at = float(self._now())
                configs = month_budget_mod.load_month_config()
                snapshot = self._projection(session, owner)
                accounts = self._money_accounts(session, owner)
                return money_mod.evaluate_money(
                    evaluated_at=evaluated_at, accounts=accounts, transactions=snapshot["transactions"],
                    categories=snapshot["categories"], settings=None if configs is None else configs.get(owner),
                    in_transit=_in_transit(owner, snapshot, accounts, evaluated_at))
        except month_budget_mod.MonthLimitError:
            raise AnalyticsError(_LIMIT_ERROR, 413) from None
        except month_budget_mod.MonthDataError:
            raise AnalyticsError(_DATA_ERROR, 500) from None
        except AnalyticsError as exc:
            if exc.status == 400:
                raise AnalyticsError(_DATA_ERROR, 500) from None
            raise

    @staticmethod
    def _booked_balances(session, owner, since):
        """The booked balance (ITBD) of the selected accounts on each day from ``since`` on."""
        account, balance = db.BudgetAccount, db.BudgetBalanceDay
        return session.execute(
            select(balance.account_id, balance.day, balance.currency, balance.amount, balance.reference_date)
            .join(account, account.id == balance.account_id)
            .where(account.owner == owner, account.enabled, balance.balance_type == "ITBD", balance.day >= since)
            .order_by(balance.day)).mappings().all()

    def money_flow(self, owner, *, period=None):
        """Where the money of each selected account came from and went in a month, from one read-only snapshot."""
        _monthly_budget_query(period)
        try:
            with _read_lock, self._read(owner) as session:
                configs = month_budget_mod.load_month_config()
                snapshot = self._projection(session, owner)
                flow = money_flow_mod.MoneyFlow(
                    owner=owner, period=period, evaluated_at=float(self._now()),
                    settings=None if configs is None else configs.get(owner), accounts=snapshot["accounts"],
                    selected=self._money_accounts(session, owner, with_closed=True), identities=snapshot["identities"],
                    transfers=snapshot["_transfers"], categories=snapshot["categories"])
                return flow.evaluate(snapshot["transactions"],
                                     self._booked_balances(session, owner, flow.balances_since))
        except month_budget_mod.MonthInputError:
            raise AnalyticsError() from None
        except month_budget_mod.MonthLimitError:
            raise AnalyticsError(_LIMIT_ERROR, 413) from None
        except month_budget_mod.MonthDataError:
            raise AnalyticsError(_DATA_ERROR, 500) from None
        except AnalyticsError as exc:
            if exc.status == 400:
                raise AnalyticsError(_DATA_ERROR, 500) from None
            raise

    def cashflow_projection(self, owner, *, currency=None, horizon_days=cashflow_mod.DEFAULT_HORIZON_DAYS,
                            include_credit_card_debt=False, include_category_baselines=False, scenarios=()):
        """Project daily single-currency cashflow over 1..90 days from one read-only SQLite snapshot."""
        parsed = cashflow_mod.parse_cashflow_arguments({
            "currency": currency,
            "horizon_days": horizon_days,
            "include_credit_card_debt": include_credit_card_debt,
            "include_category_baselines": include_category_baselines,
            "scenarios": scenarios,
        })
        key_context = self._rule_key_context(required=False)
        try:
            with _read_lock, self._read(owner) as session:
                evaluated_at = float(self._now())
                evaluation_date = month_budget_mod.warsaw_date(evaluated_at)[0]
                configs = month_budget_mod.load_month_config()
                settings = None if configs is None else configs.get(owner)
                snapshot = _merchant_snapshot(session, owner, self._projection(session, owner))
                accounts = self._money_accounts(session, owner)
                schedules = self._forecast_schedules(session, owner, key_context)
                schedules_version = _schedules_version(owner, schedules)
                account_timestamps = self._forecast_account_timestamps(session, owner)
                schedule_models = _mortgage_models(owner, schedules)
                cutoff_snapshot = (
                    {
                        **{k: v for k, v in snapshot.items() if k not in ("_recurring", "_forecast_recurring")},
                        "transactions": [
                            row for row in snapshot["transactions"]
                            if (core.effective_date(row["payload"]) or "") <= evaluation_date
                        ],
                    }
                    if any((core.effective_date(row["payload"]) or "") > evaluation_date
                           for row in snapshot["transactions"])
                    else snapshot
                )
                hints = _forecast_recurring(cutoff_snapshot)
                closed_accounts = self._closed_accounts(session, owner)
                in_transit = _in_transit(owner, snapshot, accounts, evaluated_at)
            hints = month_forecast_mod.moved_series(
                hints, cutoff_snapshot["transactions"], closed_accounts, evaluation_date=evaluation_date)
            baselines, estimator, conflicts = (
                forecast_mod.baselines_for_snapshot(
                    cutoff_snapshot, evaluation_date, hints, schedule_models, account_timestamps=account_timestamps,
                )
                if parsed["include_category_baselines"]
                else ((), "median", ())
            )
            return cashflow_mod.evaluate_cashflow_projection(
                owner=owner, evaluated_at=evaluated_at, accounts=accounts,
                transactions=snapshot["transactions"], categories=snapshot["categories"],
                settings=settings, account_timestamps=account_timestamps,
                excluded_accounts=snapshot["counts"]["excluded_accounts"],
                schedules=schedule_models,
                hints=month_forecast_mod.without_closed_series(hints, closed_accounts),
                snapshot_digest=snapshot["digest"], schedules_version=schedules_version,
                identities=snapshot["identities"], transfers=snapshot["_transfers"],
                scan_limited=snapshot["_scan_limited"], in_transit=in_transit,
                baselines=baselines, baseline_estimator=estimator, baseline_conflicts=conflicts,
                reference_secret=None if key_context is None else key_context[0],
                **parsed,
            )
        except cashflow_mod.CashflowInputError:
            raise AnalyticsError() from None
        except (cashflow_mod.CashflowLimitError, forecast_mod.ForecastLimitError):
            raise AnalyticsError(_LIMIT_ERROR, 413) from None
        except (cashflow_mod.CashflowDataError, forecast_mod.ForecastDataError):
            raise AnalyticsError(_DATA_ERROR, 500) from None
        except AnalyticsError as exc:
            if exc.status == 400:
                raise AnalyticsError(_DATA_ERROR, 500) from None
            raise

    @staticmethod
    def _inbox_consent_entries(session, owner, evaluated_at):
        from .renewal_reminders import (ConsentRenewalTarget, RenewalInputError, RenewalLimitError,
                                        evaluate_renewal_reminders)

        rows = list(session.scalars(
            select(db.BudgetConnection).where(db.BudgetConnection.owner == owner)
            .order_by(db.BudgetConnection.id)))
        generations = {row.id: row.consent_generation for row in rows}
        targets = [
            ConsentRenewalTarget(
                owner=owner, connection_id=row.id, bank_name=row.bank_name, valid_until=row.valid_until,
                destination_kind="owner_inbox", destination_target=None,
                enabled=row.enabled, paused=row.paused, attention=row.attention,
            )
            for row in rows
        ]
        try:
            reminders = evaluate_renewal_reminders(owner, evaluated_at, targets)
        except RenewalLimitError:
            raise AnalyticsError(_LIMIT_ERROR, 413) from None
        except RenewalInputError:
            raise AnalyticsError(_DATA_ERROR, 500) from None
        entries = []
        for item in reminders:
            if not item.reminder_due:
                continue
            entries.append({
                "kind": inbox_mod.KIND_CONSENT,
                "subject_id": inbox_mod.opaque_subject_id(owner, inbox_mod.KIND_CONSENT, item.connection_id),
                "milestone": inbox_mod.consent_milestone(
                    generations[item.connection_id], item.valid_until, item.status,
                    item.active_milestone, item.attention,
                ),
                "ref": inbox_mod.consent_ref(connection_id=item.connection_id),
                "params": inbox_mod.consent_params(
                    status=item.status, valid_until=item.valid_until, days_remaining=item.days_remaining,
                    attention=item.attention, paused=item.paused,
                ),
            })
        return entries

    def _inbox_mortgage_entries(self, session, owner, evaluation_date, *, use_cache=True):
        _, _, reminders = self._mortgage_reminders_in_session(session, owner, evaluation_date, use_cache=use_cache)
        return [
            {
                "kind": inbox_mod.KIND_MORTGAGE,
                "subject_id": inbox_mod.opaque_subject_id(owner, inbox_mod.KIND_MORTGAGE, item.schedule_id),
                "milestone": inbox_mod.mortgage_milestone(item.due_date, item.status),
                "ref": inbox_mod.mortgage_ref(schedule_id=item.schedule_id),
                "params": inbox_mod.mortgage_params(
                    status=item.status, due_date=item.due_date, days_until_due=item.days_until_due,
                    currency=item.currency, freshness_stale=item.freshness_stale,
                ),
            }
            for item in reminders if item.reminder_active
        ]

    def _inbox_spending_entries(self, session, owner, period, *, use_cache):
        from .spending_limits import (CategoryLimit, CategorySpending, SpendingLimitCapError,
                                      SpendingLimitInputError, evaluate_spending_limits)

        all_limits = [_dict(row, _CATEGORY_LIMIT_FIELDS) for row in session.scalars(
            select(db.BudgetCategoryLimit).where(db.BudgetCategoryLimit.owner == owner)
            .order_by(db.BudgetCategoryLimit.currency, db.BudgetCategoryLimit.category_id,
                      db.BudgetCategoryLimit.id))]
        if any(row["enabled"] for row in all_limits):
            snapshot = self._projection(session, owner) if use_cache else self._account_projection(session, owner)
            categories = {row["id"]: row for row in snapshot["categories"]}
            start, end = core.parse_period(period)
            totals = _category_totals(_period_rows(snapshot, start, end, None), snapshot["categories"])
        else:
            categories = {row.id: _entity(row) for row in session.scalars(
                select(db.BudgetCategory).where(db.BudgetCategory.owner == owner)
                .order_by(db.BudgetCategory.id))}
            totals = []
        if any(row["category_id"] not in categories for row in all_limits):
            raise AnalyticsError(_DATA_ERROR, 500)
        limits = [
            CategoryLimit(owner=owner, category_id=row["category_id"], currency=row["currency"],
                          monthly_limit=row["monthly_limit"], enabled=row["enabled"],
                          warning_percent=row["warning_percent"])
            for row in all_limits
        ]
        spending = [
            CategorySpending(owner=owner, category_id=row["category_id"], currency=row["currency"],
                             expenses=row["expenses"], refunds=row["refunds"], archived=row["archived"])
            for row in totals
        ]
        try:
            evaluated = evaluate_spending_limits(owner, period, limits, spending, parents=_category_parents(categories))
        except SpendingLimitCapError:
            raise AnalyticsError(_LIMIT_ERROR, 413) from None
        except SpendingLimitInputError:
            raise AnalyticsError(_DATA_ERROR, 500) from None
        return [
            {
                "kind": inbox_mod.KIND_SPENDING,
                "subject_id": inbox_mod.opaque_subject_id(
                    owner, inbox_mod.KIND_SPENDING, f"{item.category_id}\0{item.currency}"),
                "milestone": inbox_mod.spending_limit_milestone(item.period, item.status),
                "ref": inbox_mod.spending_limit_ref(category_id=item.category_id, currency=item.currency),
                "params": inbox_mod.spending_limit_params(
                    status=item.status, period=item.period, currency=item.currency,
                    warning_percent=item.warning_percent, percent_used_floor=item.percent_used_floor,
                ),
            }
            for item in evaluated if item.status != "within"
        ]

    @staticmethod
    def _inbox_device_entries(session, owner):
        tokens = db.BudgetReceiptDeviceToken
        audit = db.BudgetAnalyticsAudit
        rows = session.execute(select(tokens.id, tokens.device_name, tokens.created_at, tokens.actor).where(
            tokens.owner == owner,
            select(audit.id).where(
                audit.owner == owner, audit.subject_id == tokens.id, audit.subject_type == "receipt_device_token",
                audit.action == device_token.NEW_DEVICE_LOGIN,
            ).exists(),
            ~select(audit.id).where(
                audit.owner == owner, audit.subject_id == tokens.id, audit.subject_type == "receipt_device_token",
                audit.action == device_token.DEVICE_ROTATE,
            ).exists(),
        ))
        entries = [
            inbox_mod.device_entry(owner, token_id, name, added_at, actor=actor)
            for token_id, name, added_at, actor in rows
        ]
        codes = db.NativeLoginCode
        redeemed = session.execute(select(codes.id, codes.username, audit.changed_at).join(
            audit,
            (audit.owner == owner) & (audit.subject_id == codes.id)
            & (audit.subject_type == "receipt_device_token") & (audit.action == device_token.NEW_DEVICE_LOGIN),
        ))
        entries.extend(
            inbox_mod.device_entry(owner, code_id, "Vesta QR", redeemed_at, actor=actor)
            for code_id, actor, redeemed_at in redeemed
        )
        return entries

    def _prune_expired_appointment_alerts(self, owner, evaluated_at):
        from ..appointments.config import is_enabled
        from ..appointments.store import AppointmentsStore

        if not is_enabled():
            return
        AppointmentsStore(self.sessions, clock=lambda: evaluated_at).prune_expired_alerts(owner)

    def _inbox_appointment_entries(self, session, owner, evaluated_at, *, prune_expired=True):
        from ..appointments.notify import active_inbox_entries

        return active_inbox_entries(
            session,
            owner,
            now=evaluated_at,
            session_secret=self._cursor_secret,
            prune_expired=prune_expired,
        )

    def _evaluate_active_inbox(self, session, owner, evaluated_at, evaluation_date, *, use_cache, kinds=None):
        selected = set(inbox_mod.LEGACY_INBOX_KINDS) if kinds is None else kinds
        entries = []
        try:
            if inbox_mod.KIND_DEVICE in selected:
                entries.extend(self._inbox_device_entries(session, owner))
            if inbox_mod.KIND_CONSENT in selected:
                entries.extend(self._inbox_consent_entries(session, owner, evaluated_at))
            if inbox_mod.KIND_MORTGAGE in selected:
                entries.extend(self._inbox_mortgage_entries(session, owner, evaluation_date, use_cache=use_cache))
            if inbox_mod.KIND_SPENDING in selected:
                entries.extend(self._inbox_spending_entries(session, owner, evaluation_date[:7], use_cache=use_cache))
            if (
                inbox_mod.KIND_APPOINTMENT_SLOT in selected
                or inbox_mod.KIND_APPOINTMENT_ATTENTION in selected
            ):
                entries.extend(
                    entry
                    for entry in self._inbox_appointment_entries(
                        session, owner, evaluated_at, prune_expired=not use_cache
                    )
                    if entry["kind"] in selected
                )
        except inbox_mod.OwnerInboxDataError:
            raise AnalyticsError(_DATA_ERROR, 500) from None
        return entries

    @staticmethod
    def _inbox_read_state(session, owner):
        state = session.get(db.BudgetOwnerInboxState, owner)
        reads_revision = 0 if state is None else state.reads_revision
        read_rows = list(session.scalars(
            select(db.BudgetOwnerInboxRead).where(db.BudgetOwnerInboxRead.owner == owner)
            .order_by(db.BudgetOwnerInboxRead.kind, db.BudgetOwnerInboxRead.subject_id,
                      db.BudgetOwnerInboxRead.milestone)))
        tuples = [(row.kind, row.subject_id, row.milestone, float(row.read_at)) for row in read_rows]
        try:
            reads_version = inbox_mod.reads_version_digest(owner, reads_revision, tuples)
        except inbox_mod.OwnerInboxDataError:
            raise AnalyticsError(_DATA_ERROR, 500) from None
        return state, reads_revision, read_rows, tuples, reads_version

    def inbox(self, owner, *, include_appointments=False):
        """Pure read-only live active alerts inbox evaluated in one SQLite read snapshot."""
        evaluated_at = float(self._now())
        evaluation_date = datetime.fromtimestamp(evaluated_at, timezone.utc).date().isoformat()
        kinds = set(inbox_mod.INBOX_KINDS) if include_appointments else set(inbox_mod.LEGACY_INBOX_KINDS)
        if include_appointments:
            self._prune_expired_appointment_alerts(owner, evaluated_at)
        with _read_lock, self._read(owner, permission=None) as session:
            _, reads_revision, read_rows, tuples, reads_version = self._inbox_read_state(session, owner)
            active = self._evaluate_active_inbox(
                session, owner, evaluated_at, evaluation_date, use_cache=True, kinds=kinds,
            )
            read_map = {(kind, subject_id, milestone): read_at for kind, subject_id, milestone, read_at in tuples}
            try:
                items = inbox_mod.build_inbox_items(active, read_map)
            except inbox_mod.OwnerInboxDataError:
                raise AnalyticsError(_DATA_ERROR, 500) from None
            budget_reads_count = sum(
                row.kind not in inbox_mod.APPOINTMENT_INBOX_KINDS for row in read_rows
            )
            return {
                "evaluation_date": evaluation_date,
                "evaluation_timezone": "UTC",
                "evaluated_at": evaluated_at,
                "reads_revision": reads_revision,
                "reads_version": reads_version,
                "reads_count": budget_reads_count,
                "reads_cap": inbox_mod.MAX_INBOX_READS,
                "unread_count": sum(not item["read"] for item in items),
                "rule_version": inbox_mod.RULE_VERSION,
                "items": items,
            }

    def _apply_inbox_mark_read(self, session, owner, changed_keys, read_rows, tuples, now):
        evaluation_date = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
        active = self._evaluate_active_inbox(
            session, owner, now, evaluation_date, use_cache=False,
            kinds={kind for kind, _, _ in changed_keys},
        )
        active_keys = {(entry["kind"], entry["subject_id"], entry["milestone"]) for entry in active}
        if any(key not in active_keys for key in changed_keys):
            raise AnalyticsError("budget_analytics_source_changed", 409)
        budget_existing = sum(row.kind not in inbox_mod.APPOINTMENT_INBOX_KINDS for row in read_rows)
        budget_added = sum(kind not in inbox_mod.APPOINTMENT_INBOX_KINDS for kind, _, _ in changed_keys)
        if budget_added and budget_existing + budget_added > inbox_mod.MAX_INBOX_READS:
            raise AnalyticsError(_LIMIT_ERROR, 413)
        for kind, subject_id, milestone in changed_keys:
            session.add(db.BudgetOwnerInboxRead(
                owner=owner, kind=kind, subject_id=subject_id, milestone=milestone, read_at=now))
        return tuples + [(kind, subject_id, milestone, now) for kind, subject_id, milestone in changed_keys]

    @staticmethod
    def _apply_inbox_unmark(session, changed_keys, existing_by_key, tuples):
        removed = set(changed_keys)
        for key in changed_keys:
            session.delete(existing_by_key[key])
        return [row for row in tuples if (row[0], row[1], row[2]) not in removed]

    def _record_inbox_mark_audit(self, session, owner, changed_keys, read, old_revision, new_revision):
        action = "mark_read" if read else "mark_unread"
        for kind, subject_id, milestone in changed_keys:
            if kind in inbox_mod.APPOINTMENT_INBOX_KINDS:
                continue
            token = inbox_mod.opaque_key_token(kind, subject_id, milestone)
            self._analytics_audit(
                session, owner, "owner_inbox_read", token, action,
                {"key_token": token, "kind": kind, "reads_revision": old_revision, "read": not read},
                {"key_token": token, "kind": kind, "reads_revision": new_revision, "read": read},
            )

    def mark_inbox(self, owner, *, items, read, expected_reads_version, include_appointments=False):
        """Atomically mark or unmark 1..100 inbox alert keys under anti-ABA reads_version CAS."""
        if (type(read) is not bool
                or not isinstance(expected_reads_version, str)
                or not inbox_mod._HEX64.fullmatch(expected_reads_version)):
            raise AnalyticsError()
        keys = inbox_mod.validate_mark_items(items)
        if not include_appointments and any(kind in inbox_mod.APPOINTMENT_INBOX_KINDS for kind, _, _ in keys):
            raise AnalyticsError()
        with self.transaction(owner) as session:
            self._owner(session, owner)
            state, reads_revision, read_rows, tuples, current_version = self._inbox_read_state(session, owner)
            if not hmac.compare_digest(current_version, expected_reads_version):
                raise AnalyticsError("budget_analytics_conflict", 409)
            existing_by_key = {(row.kind, row.subject_id, row.milestone): row for row in read_rows}
            changed_keys = [key for key in keys if (key not in existing_by_key if read else key in existing_by_key)]
            if not changed_keys:
                budget_reads_count = sum(
                    row.kind not in inbox_mod.APPOINTMENT_INBOX_KINDS for row in read_rows
                )
                return {
                    "read": read, "changed": False, "changed_count": 0,
                    "reads_revision": reads_revision, "reads_version": current_version,
                    "reads_count": budget_reads_count, "reads_cap": inbox_mod.MAX_INBOX_READS,
                }
            now = float(self._now())
            new_tuples = (
                self._apply_inbox_mark_read(session, owner, changed_keys, read_rows, tuples, now)
                if read else self._apply_inbox_unmark(session, changed_keys, existing_by_key, tuples)
            )
            new_revision = reads_revision + 1
            if state is None:
                session.add(db.BudgetOwnerInboxState(owner=owner, reads_revision=new_revision, updated_at=now))
            else:
                state.reads_revision, state.updated_at = new_revision, now
            session.flush()
            new_version = inbox_mod.reads_version_digest(owner, new_revision, new_tuples)
            self._record_inbox_mark_audit(session, owner, changed_keys, read, reads_revision, new_revision)
            budget_reads_count = sum(
                row[0] not in inbox_mod.APPOINTMENT_INBOX_KINDS for row in new_tuples
            )
            return {
                "read": read, "changed": True, "changed_count": len(changed_keys),
                "reads_revision": new_revision, "reads_version": new_version,
                "reads_count": budget_reads_count, "reads_cap": inbox_mod.MAX_INBOX_READS,
            }

    @staticmethod
    def _quarantine_counts(session, account_ids):
        if not account_ids:
            return {}, {}, {}
        uncertain = dict(session.execute(
            select(db.BudgetTransaction.account_id, func.count())
            .where(db.BudgetTransaction.account_id.in_(account_ids), db.BudgetTransaction.uncertain.is_(True))
            .group_by(db.BudgetTransaction.account_id)).all())
        unresolved = dict(session.execute(
            select(db.BudgetUnresolved.account_id, func.count())
            .where(db.BudgetUnresolved.account_id.in_(account_ids))
            .group_by(db.BudgetUnresolved.account_id)).all())
        imported = dict(session.execute(
            select(db.BudgetImportBatch.account_id, func.count())
            .select_from(db.BudgetImportUnresolved)
            .join(db.BudgetImportBatch, db.BudgetImportUnresolved.batch_id == db.BudgetImportBatch.id)
            .where(db.BudgetImportBatch.account_id.in_(account_ids))
            .group_by(db.BudgetImportBatch.account_id)).all())
        return uncertain, unresolved, imported

    @staticmethod
    def _check_quarantine_integrity(session, account_ids):
        if not account_ids:
            return
        probes = (
            select(1)
            .select_from(db.BudgetTransaction)
            .where(
                db.BudgetTransaction.account_id.in_(account_ids),
                db.BudgetTransaction.uncertain.is_(True),
                or_(
                    db.BudgetTransaction.source.is_(None),
                    db.BudgetTransaction.source.not_in(quarantine_mod._VALID_SOURCES),
                    _invalid_observed_at_expr(db.BudgetTransaction.observed_at),
                    _invalid_payload_expr(db.BudgetTransaction.payload_json),
                ),
            )
            .limit(1),
            select(1)
            .select_from(db.BudgetUnresolved)
            .where(
                db.BudgetUnresolved.account_id.in_(account_ids),
                or_(
                    _invalid_observed_at_expr(db.BudgetUnresolved.observed_at),
                    _invalid_payload_expr(db.BudgetUnresolved.payload_json),
                ),
            )
            .limit(1),
            select(1)
            .select_from(db.BudgetImportUnresolved)
            .join(db.BudgetImportBatch, db.BudgetImportUnresolved.batch_id == db.BudgetImportBatch.id)
            .where(
                db.BudgetImportBatch.account_id.in_(account_ids),
                or_(
                    db.BudgetImportUnresolved.reason.is_(None),
                    db.BudgetImportUnresolved.reason.not_in(quarantine_mod._IMPORT_REASONS),
                    _invalid_observed_at_expr(db.BudgetImportBatch.fetched_at),
                    _invalid_payload_expr(db.BudgetImportUnresolved.payload_json),
                ),
            )
            .limit(1),
        )
        for probe in probes:
            if session.scalar(probe) is not None:
                raise AnalyticsError(_DATA_ERROR, 500)

    @staticmethod
    def _quarantine_items(session, account_ids, selected_map, *, include_import_keys):
        if not account_ids:
            return []
        cap = quarantine_mod.MAX_QUARANTINE_ITEMS
        raw_items = []
        uncertain_date = _sql_item_date(db.BudgetTransaction.payload_json)
        uncertain_rows = session.scalars(
            select(db.BudgetTransaction)
            .where(db.BudgetTransaction.account_id.in_(account_ids), db.BudgetTransaction.uncertain.is_(True))
            .order_by(
                uncertain_date.desc().nulls_last(),
                db.BudgetTransaction.observed_at.desc(),
                db.BudgetTransaction.account_id,
                _sql_item_entry_ref(db.BudgetTransaction.payload_json),
                db.BudgetTransaction.entry_reference,
            )
            .limit(cap))
        for row in uncertain_rows:
            raw_items.append(quarantine_mod.extract_safe_item(
                bucket=quarantine_mod.BUCKET_UNCERTAIN, account_id=row.account_id,
                selected=selected_map[row.account_id], payload_json=row.payload_json,
                source=row.source, observed_at=row.observed_at,
            ))
        unresolved_payload = db.BudgetUnresolved.payload_json
        unresolved_date = _sql_item_date(unresolved_payload)
        unresolved_ref = func.json_extract(unresolved_payload, "$.entry_reference")
        unresolved_rows = session.scalars(
            select(db.BudgetUnresolved)
            .where(db.BudgetUnresolved.account_id.in_(account_ids))
            .order_by(
                unresolved_date.desc().nulls_last(),
                db.BudgetUnresolved.observed_at.desc(),
                db.BudgetUnresolved.account_id,
                func.coalesce(unresolved_ref, ""),
                _sql_unresolved_reason(unresolved_payload, unresolved_date, unresolved_ref),
                db.BudgetUnresolved.ordinal,
            )
            .limit(cap))
        for row in unresolved_rows:
            raw_items.append(quarantine_mod.extract_safe_item(
                bucket=quarantine_mod.BUCKET_UNRESOLVED, account_id=row.account_id,
                selected=selected_map[row.account_id], payload_json=row.payload_json,
                source="api", observed_at=row.observed_at,
            ))
        import_payload = db.BudgetImportUnresolved.payload_json
        import_date = _sql_item_date(import_payload)
        import_rows = session.execute(
            select(db.BudgetImportUnresolved, db.BudgetImportBatch.account_id, db.BudgetImportBatch.fetched_at)
            .join(db.BudgetImportBatch, db.BudgetImportUnresolved.batch_id == db.BudgetImportBatch.id)
            .where(db.BudgetImportBatch.account_id.in_(account_ids))
            .order_by(
                import_date.desc().nulls_last(),
                db.BudgetImportBatch.fetched_at.desc(),
                db.BudgetImportBatch.account_id,
                _sql_item_entry_ref(import_payload),
                db.BudgetImportUnresolved.reason,
                db.BudgetImportUnresolved.batch_id,
                db.BudgetImportUnresolved.ordinal,
            )
            .limit(cap)).all()
        batch_counts = {}
        if include_import_keys and import_rows:
            unresolved = db.BudgetImportUnresolved
            batch_counts = dict(session.execute(
                select(unresolved.batch_id, func.count())
                .where(unresolved.batch_id.in_({row.batch_id for row, _, _ in import_rows}))
                .group_by(unresolved.batch_id)
            ).all())
        for row, acc_id, fetched_at in import_rows:
            item = quarantine_mod.extract_safe_item(
                bucket=quarantine_mod.BUCKET_IMPORT_UNRESOLVED, account_id=acc_id,
                selected=selected_map[acc_id], payload_json=row.payload_json,
                source="offline_import", observed_at=fetched_at, stored_reason=row.reason,
            )
            if include_import_keys:
                item["import_key"] = {"batch_id": row.batch_id, "ordinal": row.ordinal}
                item["unresolved_count"] = batch_counts[row.batch_id]
            raw_items.append(item)
        return quarantine_mod.sort_quarantine_items(raw_items, limit=cap)

    def quarantine(self, owner, *, account_id=None, include_import_keys=False):
        """Pure read-only quarantine counts and safe ref/date/status/reason details (zero prose/amounts)."""
        if account_id is not None and (not isinstance(account_id, str) or not account_id or len(account_id) > 128):
            raise AnalyticsError()
        with _read_lock, self._read(owner) as session:
            accounts = list(session.scalars(
                select(db.BudgetAccount).join(db.BudgetConnection).where(
                    db.BudgetAccount.owner == owner, db.BudgetConnection.owner == owner)
                .order_by(db.BudgetAccount.id)))
            if account_id is not None:
                accounts = [row for row in accounts if row.id == account_id]
                if not accounts:
                    raise AnalyticsError("budget_analytics_not_found", 404)
            account_ids = [row.id for row in accounts]
            selected_map = {row.id: row.enabled for row in accounts}
            uncertain_counts, unresolved_counts, import_counts = self._quarantine_counts(session, account_ids)
            self._check_quarantine_integrity(session, account_ids)
            try:
                items = self._quarantine_items(session, account_ids, selected_map, include_import_keys=include_import_keys)
            except quarantine_mod.QuarantineDataError:
                raise AnalyticsError(_DATA_ERROR, 500) from None
            account_rows = []
            for acc in accounts:
                u_cnt = uncertain_counts.get(acc.id, 0)
                r_cnt = unresolved_counts.get(acc.id, 0)
                i_cnt = import_counts.get(acc.id, 0)
                account_rows.append({
                    "account_id": acc.id,
                    "selected": acc.enabled,
                    "uncertain_count": u_cnt,
                    "unresolved_count": r_cnt,
                    "import_unresolved_count": i_cnt,
                    "total_count": u_cnt + r_cnt + i_cnt,
                })
            total_u = sum(row["uncertain_count"] for row in account_rows)
            total_r = sum(row["unresolved_count"] for row in account_rows)
            total_i = sum(row["import_unresolved_count"] for row in account_rows)
            total_all = total_u + total_r + total_i
            return {
                "rule_version": quarantine_mod.RULE_VERSION,
                "summary": {
                    "uncertain_count": total_u,
                    "unresolved_count": total_r,
                    "import_unresolved_count": total_i,
                    "total_count": total_all,
                },
                "accounts": account_rows,
                "items_cap": quarantine_mod.MAX_QUARANTINE_ITEMS,
                "truncated": total_all > len(items),
                "items": items,
            }

    def dismiss_import_quarantine(self, owner, *, batch_id, ordinal=None):
        """Remove one or all unresolved rows of an owned batch and audit the change atomically."""
        with self.transaction(owner, permission="budget.edit") as session:
            account_id = session.scalar(
                select(db.BudgetImportBatch.account_id)
                .join(db.BudgetAccount).join(db.BudgetConnection)
                .where(db.BudgetImportBatch.id == batch_id,
                       db.BudgetAccount.owner == owner, db.BudgetConnection.owner == owner)
            )
            if account_id is None:
                raise AnalyticsError("budget_analytics_not_found", 404)
            unresolved = db.BudgetImportUnresolved
            statement = delete(unresolved).where(unresolved.batch_id == batch_id)
            if ordinal is not None:
                statement = statement.where(unresolved.ordinal == ordinal)
            count = session.execute(statement).rowcount
            if count:
                self._analytics_audit(
                    session, owner, "import_unresolved", batch_id, "dismiss",
                    {"ordinal": ordinal, "count": count}, {"ordinal": ordinal, "count": 0},
                )
            return {"dismissed_count": count}


def _invalid_observed_at_expr(col):
    return or_(func.typeof(col).not_in(("integer", "real")), col < 0, col >= float("inf"))


def _invalid_date_field_expr(payload_col, path):
    field_type = func.json_type(payload_col, path)
    value = func.json_extract(payload_col, path)
    return or_(
        and_(field_type.is_not(None), field_type.not_in(("null", "text"))),
        and_(
            field_type == "text",
            or_(func.length(value) != 10, func.date(value).is_not(value), value < "0001-01-01"),
        ),
    )


def _invalid_payload_expr(payload_col):
    ref_type = func.json_type(payload_col, "$.entry_reference")
    ref_val = func.json_extract(payload_col, "$.entry_reference")
    status_type = func.json_type(payload_col, "$.status")
    status_val = func.json_extract(payload_col, "$.status")
    return case(
        (func.typeof(payload_col) != "text", 1),
        (func.json_valid(payload_col) == 0, 1),
        (func.json_type(payload_col) != "object", 1),
        (or_(and_(ref_type.is_not(None), ref_type.not_in(("null", "text"))),
             and_(ref_type == "text", or_(func.length(ref_val) < 1,
                                          func.length(ref_val) > quarantine_mod._MAX_REFERENCE))), 1),
        (or_(and_(status_type.is_not(None), status_type.not_in(("null", "text"))),
             and_(status_type == "text", status_val.not_in(quarantine_mod._VALID_STATUSES))), 1),
        (_invalid_date_field_expr(payload_col, "$.booking_date"), 1),
        (_invalid_date_field_expr(payload_col, "$.value_date"), 1),
        else_=0,
    ) == 1


def _sql_item_date(payload_col):
    return func.coalesce(
        func.json_extract(payload_col, "$.booking_date"),
        func.json_extract(payload_col, "$.value_date"),
    )


def _sql_item_entry_ref(payload_col):
    return func.coalesce(func.json_extract(payload_col, "$.entry_reference"), "")


def _sql_unresolved_reason(payload_col, date_expr, raw_ref):
    return case(
        (func.json_extract(payload_col, "$.status").is_not("BOOK"), "non_booked_status"),
        (raw_ref.is_(None), "missing_reference"),
        (date_expr.is_(None), "missing_date"),
        else_="reference_conflict",
    )


def _row_filter(row, category_id, kind, query):
    identifier = row["effective"]["category_id"]
    if category_id == "uncategorised" and identifier is not None:
        return False
    if category_id not in (None, "uncategorised") and identifier != category_id:
        return False
    if kind is not None and row["effective"]["kind"] != kind:
        return False
    text = "\n".join(row["payload"]["remittance_information"])
    metadata = row["metadata"] or {}
    text += "\n" + (metadata.get("creditor_name") or "") + "\n" + (metadata.get("debtor_name") or "")
    return not query or query in text.casefold()
