"""Additional one-to-one bank match rules for receipts."""
from __future__ import annotations

from datetime import date
import re
from types import SimpleNamespace

from sqlalchemy import and_, or_, select

from ..db import BudgetReceipt as Receipt
from .analytics_core import AnalyticsError, canonical_money, compare_money, financial_fingerprint, negate_money, sum_money
from .receipt_parser import chain_for, fold_text, merchant_score_groups, merchant_word_tokens, normalize_shop_name
from .receipt_reconcile import (_bound_date, _json, bank_category_code, entry_reference_digest, link_evidence,
                                resolved_party_names_from_metadata)

MIN_DOCUMENT_ID_LENGTH = 6
_REMITTANCE_SECTION = re.compile(r"(?<=\s)[-–—](?=\s)|[;|]")
# Card schemes' category codes for cash: 6011 is a cash machine, 6010 the counter of a bank.
_CASH_CATEGORY_CODES = frozenset({"6010", "6011"})
_CASH_WORDS = re.compile(r"\b(?:atm|blik|card|cash|bankoma\w*|gotowk\w*|kart\w*)\b")


def invoice_number_pattern(invoice_number):
    if invoice_number is None:
        return None
    chars = [char for char in fold_text(invoice_number) if char.isalnum()]
    if len(chars) < MIN_DOCUMENT_ID_LENGTH:
        return None
    # Match the complete ID while letting the bank format its separators independently.
    number = r"[\W_]*".join(chars)
    return re.compile(rf"(?<![^\W_]){number}(?![^\W_])")


def remittance_has_invoice_number(pattern, payload):
    lines = payload.get("remittance_information")
    return isinstance(lines, list) and any(
        isinstance(line, str) and pattern.search(fold_text(line)) for line in lines
    )


def rounding_delta(total, bank_amount):
    if "." in bank_amount or compare_money(total, "0") <= 0:
        return None
    delta = sum_money((bank_amount, negate_money(total)))
    return delta if compare_money(delta, "0") > 0 and compare_money(delta, "0.99") <= 0 else None


def stored_rounding_delta(evidence_json):
    if evidence_json is None:
        return None
    try:
        evidence = _json(evidence_json)
    except (ValueError, TypeError, RecursionError):
        return None
    delta = evidence.get("rounding_delta") if isinstance(evidence, dict) else None
    return delta if isinstance(delta, str) else None


def _accepted_round_up(payload, target):
    """Use transaction_date in [d−1, d+1]. Fall back to booking_date in [d, d+3] only when it is absent."""
    transaction_day = _bound_date(payload.get("transaction_date"))
    if transaction_day is not None:
        distance = abs((date.fromisoformat(transaction_day) - target).days)
        return (transaction_day, distance) if distance <= 1 else None
    booking_day = _bound_date(payload.get("booking_date"))
    if booking_day is None:
        return None
    distance = (date.fromisoformat(booking_day) - target).days
    return (booking_day, distance) if 0 <= distance <= 3 else None


def _distinctive_merchant_hit(row, payload, creditor, debtor):
    from .receipt_store import _merchant_tx_match

    groups, generic_tokens = merchant_score_groups(row.raw_shop_name, row.raw_nip)
    return _merchant_tx_match(
        payload, creditor, debtor, direction="DBIT", raw_nip=row.raw_nip,
        chain=chain_for(row.raw_shop_name, row.raw_nip), groups=groups, generic_tokens=generic_tokens,
        is_gateway=False, id_hit=False,
    )["distinctive_score"] > 0


def withdraws_cash(lines, category_code=None):
    """True when a debit paid out cash. The bank's category code decides, or its text if there is no code."""
    if category_code is not None:
        return category_code in _CASH_CATEGORY_CODES
    if not isinstance(lines, list):
        return False
    texts = [" ".join(merchant_word_tokens(line)) for line in lines]
    if any(text.startswith(("zakup ", "platnosc ")) for text in texts):
        return False  # A purchase can pay out cash as well.
    text = " ".join(texts)
    return "cash advance" in text or (
        not {"wyplata", "withdrawal"}.isdisjoint(text.split()) and _CASH_WORDS.search(text) is not None
    )


def debit_in_round_up_window(payload, target):
    """Exact precedence uses either date, not the transaction-date fallback."""
    transaction_day = _bound_date(payload.get("transaction_date"))
    if transaction_day is not None and abs((date.fromisoformat(transaction_day) - target).days) <= 1:
        return True
    booking_day = _bound_date(payload.get("booking_date"))
    return booking_day is not None and 0 <= (date.fromisoformat(booking_day) - target).days <= 3


def _peer_date_clause(payload):
    """Receipts that can claim this debit as a round-up, an exact match, or an invoice ID.

    The reverse booking window [B−3, B] sits inside the purchase exact window of ±4.
    Invoice windows can extend from either the receipt date or the due date.
    """
    from .receipt_store import _shift_clamped

    days = [date.fromisoformat(bound) for key in ("transaction_date", "booking_date", "value_date")
            if (bound := _bound_date(payload.get(key))) is not None]
    earliest, latest = min(days), max(days)
    purchase_start = _shift_clamped(earliest, -4).isoformat()
    purchase_end = _shift_clamped(latest, 4).isoformat()
    invoice_due = _shift_clamped(earliest, -120).isoformat()
    return or_(
        Receipt.receipt_date.between(purchase_start, purchase_end),
        and_(
            Receipt.document_kind == "invoice",
            Receipt.receipt_date <= purchase_end,
            or_(Receipt.due_date >= invoice_due, Receipt.receipt_date >= invoice_due),
        ),
    )


def _exact_peer_claims(store, session, owner, peer, transaction, payload, amount, total, fee_total):
    from .receipt_store import _date_distance, _exact_claimable, _receipt_bank_distance

    if amount not in (total, fee_total):
        return False
    distance = _receipt_bank_distance(payload, peer)
    if distance is None and _date_distance(
        payload, peer.receipt_date, document_kind=peer.document_kind, due_date=peer.due_date, invoice_id=True,
    ) is None:
        return False
    scope_accounts, _ = store._scope_accounts(session, owner, peer)
    if transaction.account_id not in scope_accounts:
        return False
    tx_key = (transaction.account_id, transaction.entry_reference)
    invoice_pattern = store._invoice_match_pattern(peer)
    late_id_hit = (
        amount == total and distance is None and invoice_pattern is not None
        and tx_key in store._unique_id_matches(session, owner, peer, invoice_window=True)
    )
    # The caller has established that a different amount matches the fee-adjusted total.
    id_fee_total = amount if amount != total and tx_key in store._unique_id_matches(session, owner, peer) else None
    return _exact_claimable(
        payload, peer, amount, total, id_fee_total=id_fee_total,
        invoice_pattern=invoice_pattern, late_id_hit=late_id_hit,
    ) is not None


def round_up_card_debit(transaction, account_kind, lines, *, last4=None, mapped_accounts=None):
    from .gmail_card_match import _payment_matches, has_non_card_payment_phrase

    if not isinstance(lines, list) or any(not isinstance(line, str) for line in lines):
        return False
    if has_non_card_payment_phrase(lines):
        return False
    # A current-account card debit may put the purchase label after the merchant.
    # Keep the full lines as well so card suffixes can still be checked.
    sections = [section for line in lines for section in _REMITTANCE_SECTION.split(line)[1:]]
    return _payment_matches(SimpleNamespace(card_last4=last4), transaction, account_kind,
                            [*lines, *sections], mapped_accounts)


def _uses_card(store, row, transaction, account_kind, lines):
    last4 = getattr(row, "card_last4", None)
    return round_up_card_debit(transaction, account_kind, lines, last4=last4,
                               mapped_accounts=store._card_accounts.get(last4))


def _rounded_up_match(store, row, total, target, transaction, account_kind):
    payload = _json(transaction.payload_json)
    if (payload.get("status") != "BOOK" or payload.get("credit_debit_indicator") != "DBIT"
            or payload.get("currency") != row.currency):
        return None
    amount = canonical_money(payload.get("amount"))
    delta = rounding_delta(total, amount)
    accepted = _accepted_round_up(payload, target)
    if delta is None or accepted is None:
        return None
    day, distance = accepted
    lines = payload.get("remittance_information", [])
    if not _uses_card(store, row, transaction, account_kind, lines):
        return None
    return payload, amount, delta, day, distance, financial_fingerprint(payload)


def _unlinked_debit_peers(store, session, owner, row, payload, *, now=None):
    from .receipt_store import _fee_adjusted_total, _receipt_grouped

    cutoff = store._now() if now is None else now
    peers = select(Receipt).where(
        Receipt.owner == owner, Receipt.currency == payload["currency"],
        _peer_date_clause(payload),
        Receipt.receipt_kind == "purchase",
        or_(Receipt.payment_method.is_(None), Receipt.payment_method.not_in(("cash", "mixed"))),
        Receipt.evidence_for_receipt_id.is_(None), Receipt.linked_account_id.is_(None),
        Receipt.total_amount.is_not(None), ~_receipt_grouped(owner, Receipt.id),
        store._not_expired_draft_clause(cutoff),
    )
    row_id = getattr(row, "id", None)
    if row_id is not None:
        peers = peers.where(Receipt.id != row_id)
    for peer in session.scalars(peers):
        try:
            peer_total = canonical_money(peer.total_amount)
            fee_adjusted = _fee_adjusted_total(peer_total, peer.fee_amount)
        except AnalyticsError:
            continue
        yield peer, peer_total, fee_adjusted


def _held_by_row(row, transaction):
    return (
        transaction.account_id == getattr(row, "linked_account_id", None)
        and transaction.entry_reference == getattr(row, "linked_entry_ref", None)
    )


def has_exact_debit_peer(store, session, owner, row, transaction, payload, amount, *, now=None):
    return not _held_by_row(row, transaction) and any(
        _exact_peer_claims(store, session, owner, peer, transaction, payload, amount, peer_total, fee_adjusted)
        for peer, peer_total, fee_adjusted in _unlinked_debit_peers(store, session, owner, row, payload, now=now)
    )


def _other_receipt_matches(store, session, owner, row, transaction, account_kind, payload, amount, *, now=None):
    held_by_row = _held_by_row(row, transaction)
    for peer, peer_total, fee_adjusted in _unlinked_debit_peers(store, session, owner, row, payload, now=now):
        if not held_by_row and _exact_peer_claims(
            store, session, owner, peer, transaction, payload, amount, peer_total, fee_adjusted,
        ):
            return True
        rounds = False
        if peer_total != amount and rounding_delta(peer_total, amount) is not None:
            peer_day = _bound_date(peer.receipt_date)
            rounds = peer_day is not None and _accepted_round_up(payload, date.fromisoformat(peer_day)) is not None
        if rounds and _uses_card(
            store, peer, transaction, account_kind, payload.get("remittance_information", []),
        ):
            return True
    return False


def rounded_up_candidates(store, session, owner, row, total, scope_accounts, *, now=None):
    from .receipt_store import _indexed_date_probe, _shift_clamped, _valid_date

    if row.receipt_kind != "purchase" or "." not in total or not _valid_date(row.receipt_date):
        return []
    target = date.fromisoformat(row.receipt_date)
    # Scope each date index arm by account. An outer account predicate can make
    # SQLite walk the entire account instead of fetching the matched rowids.
    probe = _indexed_date_probe(scope_accounts, per_key={
        "transaction_date": ((_shift_clamped(target, -1), _shift_clamped(target, 1)),),
        "booking_date": ((target, _shift_clamped(target, 3)),),
    })
    sole = None
    for transaction, account_kind, occupied, row_id, metadata in store._candidate_rows(
        session, owner, include_receipt_id=getattr(row, "id", None),
        include_occupied=True,
        date_probe=probe, with_metadata=True, with_row_id=True,
    ):
        try:
            match = _rounded_up_match(store, row, total, target, transaction, account_kind)
        except (AnalyticsError, ValueError, TypeError, KeyError, RecursionError, AttributeError):
            continue
        if match is None:
            continue
        payload, *_, fingerprint = match
        if withdraws_cash(payload.get("remittance_information"), bank_category_code(metadata, owner, fingerprint)):
            continue
        if occupied or sole is not None:
            return []
        sole = transaction, account_kind, match, row_id, metadata
    if sole is None:
        return []

    transaction, account_kind, match, row_id, metadata = sole
    account_id, reference = transaction.account_id, transaction.entry_reference
    payload, amount, delta, _day, distance, fingerprint = match
    if _other_receipt_matches(store, session, owner, row, transaction, account_kind, payload, amount, now=now):
        return []
    creditor, debtor = resolved_party_names_from_metadata(owner, payload, fingerprint, metadata)
    try:
        merchant_hit = _distinctive_merchant_hit(row, payload, creditor, debtor)
        evidence = link_evidence(
            owner, account_id, reference, payload, normalize_shop_name(row.raw_shop_name), row.raw_nip,
            creditor, fingerprint, debtor=debtor,
        )
        token = store._candidate_token(evidence, account_id, row_id, rule="rounded_up")
    except (AnalyticsError, ValueError, TypeError, RecursionError):
        return []
    strength = ("strong" if distance == 0 else "medium") if merchant_hit else "weak"
    return [{
        "account_id": account_id, "entry_reference": entry_reference_digest(reference),
        "amount": amount, "currency": row.currency, "credit_debit_indicator": "DBIT",
        "transaction_date": evidence["transaction_date"], "booking_date": evidence["booking_date"],
        "value_date": evidence["value_date"], "date_distance": distance, "merchant_token_hit": merchant_hit,
        "match_strength": strength,
        "match_rule": "rounded_up", "rounding_delta": delta, "candidate_token": token,
        **store._bank_texts(payload, creditor),
    }]
