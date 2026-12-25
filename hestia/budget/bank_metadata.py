"""Optional structured bank evidence, separate from canonical ledger payloads.

Enable Banking AccountIdentification/GenericIdentification and Transaction fields:
https://enablebanking.com/docs/api/reference/ . No identity is inferred from a
session UID, identification hash, description, party private ID or bank name.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import re
import unicodedata

from .analytics_core import canonical_money

MAX_IDENTITIES = 16
MAX_METADATA_BYTES = 8 * 1024 * 1024
# GenericIdentification also includes personal identifiers, masked numbers and
# OAuth tokens. They are not account evidence and must never enter this sidecar.
_ACCOUNT_SCHEMES = frozenset({"IBAN", "BBAN", "BGNR", "PGNR"})
_IBAN = re.compile(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}\Z", re.ASCII)
_MCC = re.compile(r"[0-9]{4}\Z", re.ASCII)
_FP = re.compile(r"[a-f0-9]{64}\Z", re.ASCII)


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _iban(value):
    if not isinstance(value, str) or len(value) > 128 or not value.isascii():
        return None
    value = value.replace(" ", "").upper()
    if not _IBAN.fullmatch(value):
        return None
    digits = "".join(str(ord(char) - 55) if char.isalpha() else char for char in value[4:] + value[:4])
    return value if int(digits) % 97 == 1 else None


def _identity(value):
    if not isinstance(value, dict):
        return None
    scheme, identifier = value.get("scheme_name"), value.get("identification")
    if not isinstance(scheme, str) or scheme not in _ACCOUNT_SCHEMES:
        return None
    if scheme == "IBAN":
        identifier = _iban(identifier)
    elif (not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 128
          or not identifier.isascii() or any(ord(char) < 32 or ord(char) == 127 for char in identifier)):
        return None
    else:
        identifier = identifier.strip()
    return None if identifier is None else {"scheme": scheme, "identification": identifier}


def _aliases(identity, country):
    if identity["scheme"] != "BBAN":
        return []
    value = identity["identification"]
    iban = _iban(value)
    if iban is None and country == "PL" and re.fullmatch(r"[0-9]{26}", value, re.ASCII):
        iban = _iban("PL" + value)
    return [] if iban is None else [{"scheme": "IBAN", "identification": iban}]


def _generic_list(raw, country=None):
    if raw is None:
        return [], 0
    if not isinstance(raw, list) or len(raw) > MAX_IDENTITIES:
        return [], 1
    values, rejected = [], 0
    for item in raw:
        identity = _identity(item)
        if identity is None:
            rejected += 1
        else:
            values.append(identity)
            values.extend(_aliases(identity, country))
    return values, rejected


def _account_id(raw, country=None):
    if raw is None:
        return [], 0
    if not isinstance(raw, dict):
        return [], 1
    values, rejected = [], 0
    if raw.get("iban") is not None:
        identity = _identity({"scheme_name": "IBAN", "identification": raw["iban"]})
        if identity is None:
            rejected += 1
        else:
            values.append(identity)
    if raw.get("other") is not None:
        identity = _identity(raw["other"])
        if identity is None:
            rejected += 1
        else:
            values.append(identity)
            values.extend(_aliases(identity, country))
    return values, rejected


def _unique(values):
    identities = sorted({(item["scheme"], item["identification"]) for item in values})
    return (() if len(identities) > MAX_IDENTITIES else
            tuple({"scheme": scheme, "identification": identifier} for scheme, identifier in identities))


def _account_patch(raw, country=None):
    if raw is None:
        return (), 0
    if not isinstance(raw, dict):
        return (), 1
    values, rejected = _account_id(raw.get("account_id"), country)
    additional, bad = _generic_list(raw.get("all_account_ids"), country)
    unique = _unique(values + additional)
    return unique, rejected + bad + int(bool(values + additional) and not unique)


def normalize_account_identity(raw, *, country=None):
    """Return actual structured account numbers, never hashes or transient UIDs."""
    return _account_patch(raw, country)[0]


def _name(raw):
    if not isinstance(raw, dict) or raw.get("name") is None:
        return None, int(raw is not None and not isinstance(raw, dict))
    value = raw["name"]
    if not isinstance(value, str) or len(value) > 1024:
        return None, 1
    value = " ".join("".join(" " if char.isspace() else char for char in unicodedata.normalize("NFC", value)
                             if unicodedata.category(char) not in ("Cc", "Cf") or char.isspace()).split())
    return (value, 0) if 0 < len(value) <= 256 else (None, int(bool(value)))


def exchange_evidence(raw):
    """Allowlisted Enable Banking FX fields, excluding contract identifiers."""
    if not isinstance(raw, dict):
        return {}
    fields = {}
    for key, data, amount_key, currency_key in (
        ("instructed_amount", raw.get("instructed_amount"), "amount", "currency"),
        ("rate", raw, "exchange_rate", "unit_currency"),
    ):
        if not isinstance(data, dict):
            continue
        amount, currency = data.get(amount_key), data.get(currency_key)
        if (isinstance(amount, str) and re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,12})?", amount)
                and amount.strip("0.") and isinstance(currency, str) and re.fullmatch("[A-Z]{3}", currency)):
            if key == "instructed_amount":
                fields[key] = {"currency": currency, "amount": amount}
            else:
                fields.update(unit_currency=currency, exchange_rate=amount)
    return fields


def _exchange_meaning(evidence):
    components = {}
    if original := evidence.get("instructed_amount"):
        components["instructed_amount"] = (original["currency"], canonical_money(original["amount"]))
    if rate := evidence.get("exchange_rate"):
        components["exchange_rate"] = (evidence["unit_currency"], canonical_money(rate))
    return components


def _combine_exchange(current, incoming, *, order_independent=False):
    first, second = _exchange_meaning(current), _exchange_meaning(incoming)
    shared = first.keys() & second.keys()
    if any(first[key] != second[key] for key in shared):
        return None
    combined = {**incoming, **current}
    if order_independent:
        for key in shared:
            combined[key] = min(current[key], incoming[key], key=_json)
    return combined


def _transaction_patch(raw, country=None):
    if not isinstance(raw, dict):
        return {}, 1
    patch, rejected = {}, 0
    for party in ("creditor", "debtor"):
        name, bad = _name(raw.get(party))
        rejected += bad
        if name is not None:
            patch[party + "_name"] = name
        identities, bad = _account_id(raw.get(party + "_account"), country)
        additional, extra_bad = _generic_list(raw.get(party + "_account_additional_identification"), country)
        rejected += bad + extra_bad
        values = _unique(identities + additional)
        if values:
            patch[party + "_accounts"] = list(values)
        elif identities or additional:
            rejected += 1
    if exchange := exchange_evidence(raw.get("exchange_rate")):
        patch["exchange_rate"] = exchange
    mcc = raw.get("merchant_category_code")
    if mcc is not None:
        if isinstance(mcc, str) and _MCC.fullmatch(mcc):
            patch["mcc"] = mcc
        else:
            rejected += 1
    return patch, rejected


def normalize_transaction_metadata(raw, *, country=None):
    """Return names, account identifiers, FX evidence and MCC; invalid optional fields skip."""
    return _transaction_patch(raw, country)[0]


@dataclass(frozen=True)
class TransactionMetadata:
    entry_reference: str
    ledger_fingerprint: str
    payload: dict


@dataclass(frozen=True)
class BankMetadata:
    account_identities: tuple[dict, ...] = ()
    transactions: tuple[TransactionMetadata, ...] = ()
    digest: str = ""
    rejected: int = 0


class MetadataCollector:
    """Separate bounded sidecar budget; metadata overflow never rejects core money."""
    def __init__(self, account=None, *, country=None):
        self.country = country
        self.identities, self.rejected = _account_patch(account, country)
        self.rows, self.ambiguous, self.size = {}, {}, len(_json(self.identities))

    def add(self, raw, transaction):
        from .analytics_core import financial_fingerprint
        patch, bad = _transaction_patch(raw, self.country)
        self.rejected += bad
        ref = transaction.get("entry_reference")
        if not patch or not isinstance(ref, str) or not ref or len(ref) > 1024:
            return
        fp = financial_fingerprint(transaction)
        key = (ref, fp)
        merged = dict(self.rows.get(key, {}))
        conflicts = set(self.ambiguous.get(key, ()))
        for field, value in patch.items():
            if field in conflicts:
                continue
            if field in merged and merged[field] != value:
                if field == "exchange_rate":
                    merged[field] = _combine_exchange(merged[field], value, order_independent=True)
                    if merged[field] is not None:
                        continue
                else:
                    del merged[field]
                conflicts.add(field)
                self.rejected += 1
            else:
                merged[field] = value
        increase = len(_json((ref, fp, merged))) - (len(_json((ref, fp, self.rows[key]))) if key in self.rows else 0)
        if self.size + increase > MAX_METADATA_BYTES:
            self.rejected += 1
            return
        self.rows[key], self.ambiguous[key], self.size = merged, conflicts, self.size + increase

    def finish(self, *, context=None):
        if not self.identities and not self.rows and not self.rejected:
            return None
        rows = tuple(TransactionMetadata(ref, fp, patch) for (ref, fp), patch in sorted(self.rows.items()) if patch)
        digest = hashlib.sha256(_json({"context": context, "account": self.identities,
                         "transactions": [(row.entry_reference, row.ledger_fingerprint, row.payload) for row in rows]}).encode()).hexdigest()
        return BankMetadata(self.identities, rows, digest, self.rejected)


def parse_bank_metadata(raw, transactions, *, context=None, collector=None, country=None):
    """Parse a separate import sidecar, bound to unique core entries in that file."""
    country = context.get("country") if country is None and isinstance(context, dict) else country
    collector = MetadataCollector(country=country) if collector is None else collector
    if not isinstance(raw, dict):
        collector.rejected += 1
        return collector.finish(context=context)
    collector.rejected += len(set(raw) - {"account", "transactions"})
    identities, bad = _account_patch(raw.get("account"), collector.country)
    combined = (*collector.identities, *identities)
    collector.identities = _unique(combined)
    collector.rejected += bad + int(bool(combined) and not collector.identities)
    by_ref = {}
    for row in transactions:
        ref = row["entry_reference"]
        by_ref[ref] = row if ref not in by_ref else None
    rows = raw.get("transactions", [])
    if not isinstance(rows, list) or len(rows) > 100_000:
        collector.rejected += 1
    else:
        for item in rows:
            ref = item.get("entry_reference") if isinstance(item, dict) else None
            core = by_ref.get(ref) if isinstance(ref, str) else None
            if core is None:
                collector.rejected += 1
            else:
                collector.add(item, core)
    return collector.finish(context=context)


def _owned(session, account_id):
    from ..db import BudgetAccount, BudgetConnection
    if not isinstance(account_id, str):
        return None
    account = session.get(BudgetAccount, account_id)
    connection = None if account is None else session.get(BudgetConnection, account.connection_id)
    return account if connection is not None and account.owner == connection.owner else None


def _observation(source, observed_at):
    try:
        return source in ("api", "offline_import") and type(observed_at) in (int, float) and math.isfinite(observed_at) and observed_at >= 0
    except OverflowError:
        return False


def _outdated(row, source, observed_at):
    return row is not None and (observed_at < row.observed_at or row.source == "api" and source != "api")


def _identities_patch(patch):
    if not isinstance(patch, (tuple, list)) or len(patch) > MAX_IDENTITIES:
        return None
    values = []
    for item in patch:
        if not isinstance(item, dict) or set(item) != {"scheme", "identification"}:
            return None
        value = _identity({"scheme_name": item["scheme"], "identification": item["identification"]})
        if value != item:
            return None
        values.append(value)
    return _unique(values)


def _payload_patch(patch):
    if not isinstance(patch, dict) or set(patch) - {"creditor_name", "debtor_name", "creditor_accounts", "debtor_accounts", "mcc", "exchange_rate"}:
        return None
    result = {}
    for key, value in patch.items():
        if key.endswith("_accounts"):
            normalized = _identities_patch(value)
            if not normalized:
                return None
            result[key] = list(normalized)
        elif key == "exchange_rate":
            # Only normalized observations can carry an explicit conflict.
            if value is not None and (not value or exchange_evidence(value) != value):
                return None
            result[key] = value
        elif key == "mcc":
            if not isinstance(value, str) or not _MCC.fullmatch(value):
                return None
            result[key] = value
        else:
            normalized, bad = _name({"name": value})
            if normalized is None or bad or normalized != value:
                return None
            result[key] = value
    return result


def apply_account_identity(session, account_id, patch, source, observed_at):
    from ..db import BudgetAccountIdentity
    account = _owned(session, account_id)
    if account is None or not _observation(source, observed_at):
        return "invalid"
    patch = _identities_patch(patch)
    if patch is None:
        return "invalid"
    if not patch:
        return "empty"
    row = session.get(BudgetAccountIdentity, account_id)
    if row is not None and row.owner != account.owner:
        return "invalid"
    if _outdated(row, source, observed_at):
        return "older"
    value = _json(patch)
    if row is not None and row.identities_json == value:
        row.source, row.observed_at = source, max(row.observed_at, observed_at)
        return "unchanged"
    if row is None:
        session.add(BudgetAccountIdentity(account_id=account_id, owner=account.owner, identities_json=value,
                                         source=source, observed_at=observed_at, version=1))
    else:
        row.identities_json, row.source, row.observed_at = value, source, observed_at
        row.version += 1
    session.flush()
    return "updated"


def _merge_fields(row, ledger_fp, patch, source, observed_at):
    same = row is not None and row.ledger_fingerprint == ledger_fp
    retained = json.loads(row.payload_json) if same else {}
    provenance = json.loads(row.provenance_json) if same else {}
    accepted = False
    for key, value in patch.items():
        if key in retained:
            prior = provenance.get(key, {"source": row.source, "observed_at": row.observed_at})
            if prior["source"] == "api" and source != "api" or observed_at < prior["observed_at"]:
                continue
            current = retained[key]
            simultaneous = observed_at == prior["observed_at"]
            if key == "exchange_rate":
                if value is not None:
                    if current is None:
                        if simultaneous or "instructed_amount" not in value:
                            continue
                    elif simultaneous and source == prior["source"]:
                        value = _combine_exchange(current, value)
                    elif _exchange_meaning(current) == _exchange_meaning(value):
                        value = current
            elif simultaneous and source == prior["source"] and current != value:
                continue
        retained[key], provenance[key] = value, {"source": source, "observed_at": observed_at}
        accepted = True
    return retained, provenance, accepted, same


@dataclass(frozen=True)
class _MetaRow:
    owner: str
    ledger_fingerprint: str
    payload_json: str
    provenance_json: str
    source: str
    observed_at: float
    version: int


@dataclass(frozen=True)
class PreparedBankMetadata:
    raw: BankMetadata
    entries: tuple[tuple[str, str | None, bool, dict | None], ...]


@dataclass(frozen=True)
class BankMetadataPlan:
    counts: dict[str, int]
    inserts: tuple[dict[str, object], ...]
    updates: tuple[dict[str, object], ...]


def prepare_bank_metadata(metadata):
    """Validate and normalize transaction metadata patches before acquiring the database write lock."""
    if metadata is None:
        return None
    entries = []
    for item in metadata.transactions:
        fp = item.ledger_fingerprint
        valid_fp = isinstance(fp, str) and bool(_FP.fullmatch(fp))
        patch = _payload_patch(item.payload) if valid_fp else None
        entries.append((item.entry_reference, fp, valid_fp, patch))
    return PreparedBankMetadata(metadata, tuple(entries))


def _evaluate_metadata_entry(account_owner, valid_obs, ledger_fp, valid_fp, patch, source, observed_at,
                             canonical, row, *, skip_timestamp_only=False):
    if account_owner is None or not valid_obs or not valid_fp:
        return "invalid", row
    if canonical is None or canonical[0] or canonical[1] != ledger_fp:
        return "mismatch", row
    if patch is None:
        return "invalid", row
    if not patch:
        return "empty", row
    if row is not None and row.owner != account_owner:
        return "invalid", row
    old_prov = json.loads(row.provenance_json) if (row is not None and row.ledger_fingerprint == ledger_fp) else {}
    retained, provenance, accepted, same = _merge_fields(row, ledger_fp, patch, source, observed_at)
    if not accepted:
        return "older", row
    value = _json(retained)
    prov_json = _json(provenance)
    if same and row.payload_json == value:
        if (skip_timestamp_only and row.source == source
                and all(old_prov.get(key, {}).get("source") == source for key in provenance)):
            return "unchanged", row
        next_source, next_obs = (source, observed_at) if observed_at >= row.observed_at else (row.source, row.observed_at)
        return "unchanged", _MetaRow(row.owner, row.ledger_fingerprint, row.payload_json, prov_json,
                                     next_source, next_obs, row.version)
    if row is None:
        return "updated", _MetaRow(account_owner, ledger_fp, value, prov_json, source, observed_at, 1)
    next_source, next_obs = (
        (source, observed_at) if (not same or observed_at >= row.observed_at) else (row.source, row.observed_at)
    )
    return "updated", _MetaRow(row.owner, ledger_fp, value, prov_json, next_source, next_obs, row.version + 1)


def plan_bank_metadata(session, account_id, prepared: PreparedBankMetadata, canonical_state, *,
                       source, observed_at, skip_timestamp_only=False) -> BankMetadataPlan:
    """Compute which transaction metadata rows are new or changed without holding the write lock."""
    from sqlalchemy import select
    from ..db import BudgetTransaction, BudgetTransactionMetadata
    from .analytics_core import financial_fingerprint

    counts = {"updated": 0, "unchanged": 0, "older": 0, "empty": 0, "mismatch": 0, "invalid": 0,
              "rejected": prepared.raw.rejected}
    account = _owned(session, account_id)
    account_owner = None if account is None else account.owner
    valid_obs = _observation(source, observed_at)
    refs = sorted({entry[0] for entry in prepared.entries if isinstance(entry[0], str)})
    canonical_by_ref = dict(canonical_state)
    missing_refs = [ref for ref in refs if ref not in canonical_by_ref]
    for offset in range(0, len(missing_refs), 400):
        chunk = missing_refs[offset:offset + 400]
        for ref, uncertain, payload_json in session.execute(
            select(BudgetTransaction.entry_reference, BudgetTransaction.uncertain, BudgetTransaction.payload_json)
            .where(BudgetTransaction.account_id == account_id, BudgetTransaction.entry_reference.in_(chunk))
        ):
            is_uncertain = bool(uncertain)
            canonical_by_ref[ref] = (is_uncertain, None if is_uncertain else financial_fingerprint(json.loads(payload_json)))
    existing_meta = {}
    for offset in range(0, len(refs), 400):
        chunk = refs[offset:offset + 400]
        for ref, owner, fp, payload_json, prov_json, row_source, row_obs, version in session.execute(
            select(BudgetTransactionMetadata.entry_reference, BudgetTransactionMetadata.owner,
                   BudgetTransactionMetadata.ledger_fingerprint, BudgetTransactionMetadata.payload_json,
                   BudgetTransactionMetadata.provenance_json, BudgetTransactionMetadata.source,
                   BudgetTransactionMetadata.observed_at, BudgetTransactionMetadata.version)
            .where(BudgetTransactionMetadata.account_id == account_id, BudgetTransactionMetadata.entry_reference.in_(chunk))
        ):
            existing_meta[ref] = _MetaRow(owner, fp, payload_json, prov_json, row_source, row_obs, version)
    live_meta = dict(existing_meta)
    for ref, ledger_fp, valid_fp, patch in prepared.entries:
        state, updated = _evaluate_metadata_entry(
            account_owner, valid_obs, ledger_fp, valid_fp, patch, source, observed_at,
            canonical_by_ref.get(ref), live_meta.get(ref), skip_timestamp_only=skip_timestamp_only,
        )
        if updated is not None:
            live_meta[ref] = updated
        counts[state] += 1
    inserts, updates = [], []
    for ref, row in live_meta.items():
        prior = existing_meta.get(ref)
        if prior is None:
            inserts.append({"account_id": account_id, "entry_reference": ref, "owner": row.owner,
                            "ledger_fingerprint": row.ledger_fingerprint, "payload_json": row.payload_json,
                            "source": row.source, "observed_at": row.observed_at,
                            "provenance_json": row.provenance_json, "version": row.version})
        elif prior != row:
            updates.append({"b_account_id": account_id, "b_entry_reference": ref,
                            "ledger_fingerprint": row.ledger_fingerprint, "payload_json": row.payload_json,
                            "source": row.source, "observed_at": row.observed_at,
                            "provenance_json": row.provenance_json, "version": row.version})
    return BankMetadataPlan(counts, tuple(inserts), tuple(updates))


def apply_planned_bank_metadata(session, account_id, prepared: PreparedBankMetadata, plan: BankMetadataPlan, *,
                                source, observed_at, include_identity=True):
    """Write only the planned transaction metadata inserts and updates inside the caller's transaction."""
    from sqlalchemy import bindparam, insert, update
    from ..db import BudgetTransactionMetadata

    counts = dict(plan.counts)
    if include_identity:
        state = apply_account_identity(session, account_id, prepared.raw.account_identities, source, observed_at)
        counts[state] += 1
    conn = session.connection()
    if plan.inserts:
        conn.execute(insert(BudgetTransactionMetadata), list(plan.inserts))
    if plan.updates:
        stmt = (
            update(BudgetTransactionMetadata)
            .where(BudgetTransactionMetadata.account_id == bindparam("b_account_id"),
                   BudgetTransactionMetadata.entry_reference == bindparam("b_entry_reference"))
            .values(ledger_fingerprint=bindparam("ledger_fingerprint"), payload_json=bindparam("payload_json"),
                    source=bindparam("source"), observed_at=bindparam("observed_at"),
                    provenance_json=bindparam("provenance_json"), version=bindparam("version"))
        )
        conn.execute(stmt, list(plan.updates))
    session.flush()
    return counts


def apply_transaction_metadata(session, account_id, ref, ledger_fp, patch, source, observed_at):
    prepared = prepare_bank_metadata(BankMetadata(transactions=(TransactionMetadata(ref, ledger_fp, patch),)))
    plan = plan_bank_metadata(session, account_id, prepared, {}, source=source, observed_at=observed_at)
    counts = apply_planned_bank_metadata(
        session, account_id, prepared, plan, source=source, observed_at=observed_at, include_identity=False,
    )
    return next(state for state, count in counts.items() if state != "rejected" and count)


def apply_bank_metadata(session, account_id, metadata, *, source, observed_at):
    """Apply already-normalized observations only within the caller's transaction."""
    prepared = prepare_bank_metadata(metadata)
    if prepared is None:
        return None
    plan = plan_bank_metadata(session, account_id, prepared, {}, source=source, observed_at=observed_at)
    return apply_planned_bank_metadata(session, account_id, prepared, plan, source=source, observed_at=observed_at)
