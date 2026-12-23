"""Weak, merchant-backed suggestions for same-currency receipt debits."""
from __future__ import annotations

from datetime import date
from fractions import Fraction

from ..db import BudgetAccount as Account
from .analytics_core import AnalyticsError, canonical_money, financial_fingerprint, negate_money, sum_money
from .receipt_match_rules import _distinctive_merchant_hit, _other_receipt_matches, _rounded_up_match, withdraws_cash
from .receipt_parser import normalize_shop_name
from .receipt_reconcile import (_json, bank_category_code, entry_reference_digest, link_evidence,
                                resolved_party_names_from_metadata)

SIMILAR_AMOUNT_RULE = "similar_amount"


def _amount_delta(total, bank_amount):
    delta = sum_money((bank_amount, negate_money(total)))
    difference = abs(Fraction(delta))
    if difference <= 5 and difference * 50 <= Fraction(total):
        return delta
    return None


def _similar_amount_match(owner, row, total, transaction, metadata):
    from .receipt_store import _receipt_bank_distance

    payload = _json(transaction.payload_json)
    if (not isinstance(payload, dict) or payload.get("status") != "BOOK"
            or payload.get("credit_debit_indicator") != "DBIT" or payload.get("currency") != "PLN"):
        return None
    distance = _receipt_bank_distance(payload, row)
    if distance is None:
        return None
    amount = canonical_money(payload.get("amount"))
    delta = None if amount == total else _amount_delta(total, amount)
    if amount != total and delta is None:
        return None
    fingerprint = financial_fingerprint(payload)
    if withdraws_cash(payload.get("remittance_information"), bank_category_code(metadata, owner, fingerprint)):
        return None
    if amount == total:
        # A hidden exact debit in the regular date window still takes precedence.
        return {"exact": True}
    creditor, debtor = resolved_party_names_from_metadata(owner, payload, fingerprint, metadata)
    if not _distinctive_merchant_hit(row, payload, creditor, debtor):
        return None
    return {"payload": payload, "amount": amount, "delta": delta, "distance": distance,
            "fingerprint": fingerprint, "creditor": creditor, "debtor": debtor}


def similar_amount_candidates(store, session, owner, row, total, scope_accounts, bounds, *, now=None):
    from .receipt_store import _indexed_date_probe

    if row.currency != "PLN" or row.receipt_kind != "purchase":
        return []
    sole = None
    for transaction, row_id, metadata in store._candidate_rows(
        session, owner,
        date_probe=_indexed_date_probe(scope_accounts, (bounds,)), with_metadata=True,
    ):
        try:
            match = _similar_amount_match(owner, row, total, transaction, metadata)
        except (AnalyticsError, ValueError, TypeError, RecursionError):
            continue
        if match is None:
            continue
        if match.get("exact") or sole is not None:
            return []
        sole = transaction, row_id, match
    if sole is None:
        return []

    transaction, row_id, match = sole
    account_id, reference = transaction.account_id, transaction.entry_reference
    account_kind = session.get(Account, account_id).kind
    payload, amount, fingerprint = match["payload"], match["amount"], match["fingerprint"]
    target = date.fromisoformat(row.receipt_date)
    try:
        # Do not repackage a round-up blocked by ambiguous transactions or competing receipts.
        if _rounded_up_match(store, row, total, target, transaction, account_kind) is not None:
            return []
        if _other_receipt_matches(store, session, owner, row, transaction, account_kind, payload, amount, now=now):
            return []
        evidence = link_evidence(
            owner, account_id, reference, payload, normalize_shop_name(row.raw_shop_name), row.raw_nip,
            match["creditor"], fingerprint, debtor=match["debtor"],
        )
        token = store._candidate_token(evidence, account_id, row_id, rule=SIMILAR_AMOUNT_RULE)
    except (AnalyticsError, ValueError, TypeError, RecursionError):
        return []
    return [{
        "account_id": account_id, "entry_reference": entry_reference_digest(reference),
        "amount": amount, "currency": "PLN", "credit_debit_indicator": "DBIT",
        "transaction_date": evidence["transaction_date"], "booking_date": evidence["booking_date"],
        "value_date": evidence["value_date"], "date_distance": match["distance"], "merchant_token_hit": True,
        "match_strength": "weak", "match_rule": SIMILAR_AMOUNT_RULE,
        "amount_delta": match["delta"], "candidate_token": token,
        **store._bank_texts(payload, match["creditor"]),
    }]
