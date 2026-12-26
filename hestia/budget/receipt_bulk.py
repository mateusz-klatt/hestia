"""Bounded owner preview of unambiguous one-to-one receipt matches."""
from collections import Counter
from datetime import UTC, datetime

from sqlalchemy import Boolean, Float, Integer, Numeric, String, and_, case, cast, column, exists, func, or_, select, true, values

from ..db import AppMeta, BudgetReceipt as Receipt, BudgetTransaction as Transaction, BudgetTransactionMetadata
from .analytics_core import canonical_money, negate_money, sum_money
from .device_token import DeviceTokenError
from .receipt_bank_text import private_text
from .receipt_fx import _PLN_DEBIT_TOLERANCE_WITH_TOKEN, _TOLERANCE as _FX_TOLERANCE, receipt_conversion_key
from .receipt_fx_rates import NBP_CURRENCIES, NBP_QUOTE_UNITS, _PREFIX as _QUOTE_PREFIX
from .receipt_parser import RECEIPT_DRAFT_TTL_SECONDS, normalize_shop_name
from .receipt_reconcile import entry_reference_digest
from .receipt_store import BudgetReceiptStore, _receipt_grouped, _ROW_ID, _shift_clamped

MAX_PREVIEW_ROWS = 100
MAX_PREVIEW_RECEIPTS = 250
_PREVIEW_LOOKBACK_DAYS = 400
_PREVIEW_PERMISSIONS = {"budget.receipts.view", "budget.receipts.add", "budget.receipts.match"}


def _strong_debit(receipt, candidate):
    if candidate.get("fx") is not None or candidate["credit_debit_indicator"] != "DBIT":
        return False
    strength = candidate["match_strength"]
    return strength in {"id", "strong"} or (
        strength in {"nip", "distinctive"} and candidate["merchant_token_hit"]
        and candidate["amount"] == canonical_money(receipt.total_amount)
    )


def _debit_key(candidate):
    return candidate["account_id"], candidate["entry_reference"]


def _pending_receipts(owner, now):
    return (
        Receipt.owner == owner,
        Receipt.status.in_(("draft", "imported", "needs_review")),
        Receipt.total_amount.is_not(None), cast(Receipt.total_amount, Numeric) > 0,
        Receipt.currency.is_not(None),
        or_(Receipt.payment_method.is_(None), Receipt.payment_method.not_in(("cash", "mixed"))),
        Receipt.evidence_for_receipt_id.is_(None), ~_receipt_grouped(owner, Receipt.id),
        or_(Receipt.status != "draft", and_(
            Receipt.created_at > now - RECEIPT_DRAFT_TTL_SECONDS,
            or_(Receipt.raw_text_expires_at.is_(None), Receipt.raw_text_expires_at > now),
        )),
    )


def _reverse_dates(debits):
    # Reverse _match_date_bounds and the purchase-date-first #348 round-up window.
    day = Receipt.receipt_date
    due = Receipt.due_date
    invoice = Receipt.document_kind == "invoice"
    bank_dates = (debits.c.transaction_date, debits.c.booking_date, debits.c.value_date)

    def before(bank_day, days):
        return day <= func.coalesce(func.date(bank_day, f"+{days} days"), "9999-12-31")

    def invoice_window(start, end):
        return or_(*(and_(stamp.is_not(None), before(stamp, start), or_(
            day >= func.date(stamp, f"-{end} days"), due >= func.date(stamp, f"-{end} days"),
        )) for stamp in bank_dates))

    nearby = and_(~invoice, or_(*(and_(stamp.is_not(None), before(stamp, 4), day >= func.date(stamp, "-4 days"))
                                   for stamp in bank_dates)))
    exact_date = or_(nearby, and_(invoice, invoice_window(3, 120)))
    fx_date = or_(nearby, and_(invoice, invoice_window(1, 14)))
    round_date = or_(
        and_(debits.c.transaction_date.is_not(None), before(debits.c.transaction_date, 1),
             day >= func.date(debits.c.transaction_date, "-1 days")),
        and_(debits.c.transaction_date.is_(None),
             day.between(func.date(debits.c.booking_date, "-3 days"), debits.c.booking_date)),
    )
    return exact_date, fx_date, round_date


def _valid_json(raw):
    return case((func.json_valid(raw), raw), else_="{}")


def _possible_fx(debits, total, booked):
    metadata = _valid_json(BudgetTransactionMetadata.payload_json)
    original = "$.exchange_rate.instructed_amount"
    bank_evidence = or_(
        func.json_type(metadata, "$.exchange_rate") == "null",
        and_(func.json_extract(metadata, original + ".currency") == Receipt.currency,
             cast(func.json_extract(metadata, original + ".amount"), Float) == total),
    )
    # Free-text amounts can use different currencies, separators and field orders.
    # Only the labelled formats understood by the matcher trigger this conservative fallback.
    lines = func.json_each(Transaction.payload_json, "$.remittance_information").table_valued("value")
    remittance = func.lower(lines.c.value)
    remittance_evidence = exists(select(1).select_from(lines).where(
        func.upper(lines.c.value).contains(Receipt.currency),
        or_(remittance.contains("original amount"), remittance.contains("original transaction amount"),
            remittance.contains("kwota oryginalna"), remittance.contains("kwota w walucie")),
    ).correlate(Receipt, Transaction))
    charges = func.json_each(_valid_json(AppMeta.value), "$.charged").table_valued("value")
    charge = _valid_json(charges.c.value)
    explicit_receipt = exists(select(1).select_from(AppMeta).join(charges, true()).where(
        AppMeta.key == receipt_conversion_key("") + Receipt.id,
        func.json_extract(charge, "$.currency") == debits.c.currency,
        cast(func.json_extract(charge, "$.amount"), Float) == booked,
    ).correlate(Receipt, debits))

    receipt_pln = Receipt.currency == "PLN"
    quote_currency = case((receipt_pln, debits.c.currency), else_=Receipt.currency)
    quote_currency_supported = or_(
        and_(receipt_pln, debits.c.currency.in_(sorted(NBP_CURRENCIES))),
        and_(debits.c.currency == "PLN", Receipt.currency.in_(sorted(NBP_CURRENCIES))),
    )
    units = case(NBP_QUOTE_UNITS, value=quote_currency, else_=1)
    mid = cast(func.json_extract(_valid_json(AppMeta.value), "$.quote.mid"), Float) / units
    estimate = case((receipt_pln, total / mid), else_=total * mid)
    # A small margin preserves the FX tolerance boundary under SQLite's floating-point arithmetic.
    tolerance = float(_FX_TOLERANCE) + 1e-9
    # Bulk offers are debit-only, and the reverse probe conservatively includes potential merchant hits.
    upper_tolerance = case((receipt_pln, tolerance), else_=float(_PLN_DEBIT_TOLERANCE_WITH_TOKEN) + 1e-9)
    compatible_quote = exists(select(1).where(
        AppMeta.key == _QUOTE_PREFIX + quote_currency + ":" + Receipt.receipt_date,
        mid > 0,
        booked.between(estimate * (1 - tolerance), estimate * (1 + upper_tolerance)),
    ).correlate(Receipt, debits))
    return or_(bank_evidence, remittance_evidence, explicit_receipt,
               and_(quote_currency_supported, compatible_quote))


def _reserved_by_omitted_peers(session, owner, now, offers, scanned_ids, open_token):
    if not offers:
        return set()
    debits = values(
        column("offer_id", String), column("row_id", Integer), column("currency", String), column("amount", String),
        column("roundable", Boolean), column("transaction_date", String), column("booking_date", String),
        column("value_date", String),
    ).data([
        (receipt.id, open_token(candidate["candidate_token"])[1], candidate["currency"], candidate["amount"],
         "." not in candidate["amount"], candidate["transaction_date"], candidate["booking_date"], candidate["value_date"])
        for receipt, candidate in offers
    ]).cte("bulk_preview_debits")

    exact_date, fx_date, round_date = _reverse_dates(debits)
    total = cast(Receipt.total_amount, Float)
    booked = cast(debits.c.amount, Float)
    fee = cast(Receipt.fee_amount, Float)
    # Exact decimal calculation stays in the matcher. Widen the reverse checks enough
    # to cover floating-point rounding in fees and sub-unit round-ups at large amounts.
    amount_slack = func.max(total, booked) * 1e-12
    fee_adjusted = and_(fee > 0, func.abs(total - fee - booked) <= amount_slack)
    same_currency = and_(Receipt.currency == debits.c.currency, or_(
        and_(exact_date, or_(total == booked, fee_adjusted)),
        and_(round_date, debits.c.roundable, total <= booked, booked - total <= 1 + amount_slack),
    ))
    foreign_currency = and_(Receipt.currency != debits.c.currency, fx_date, _possible_fx(debits, total, booked))
    pending_peer = exists(select(1).where(
        *_pending_receipts(owner, now),
        Receipt.receipt_kind == "purchase", Receipt.id.not_in(scanned_ids),
        or_(same_currency, foreign_currency),
    ).correlate(debits, Transaction, BudgetTransactionMetadata))
    reserved = (select(debits.c.offer_id).select_from(debits)
                .join(Transaction, _ROW_ID == debits.c.row_id)
                .outerjoin(BudgetTransactionMetadata, and_(
                    BudgetTransactionMetadata.owner == owner,
                    BudgetTransactionMetadata.account_id == Transaction.account_id,
                    BudgetTransactionMetadata.entry_reference == Transaction.entry_reference,
                )).where(pending_peer))
    return set(session.scalars(reserved))


class ReceiptBulkPreview(BudgetReceiptStore):
    def bulk_preview(self, owner):
        with self._read(owner, permission=None) as session:
            # A browser delegate previews its sole target ledger (#413).
            owner = self._owner(session, owner)
            if self._device_id is not None or not _PREVIEW_PERMISSIONS <= self._permissions:
                raise DeviceTokenError(403, "budget_forbidden")

            now = self._now()
            today = datetime.fromtimestamp(now, UTC).date()
            receipts = list(session.scalars(select(Receipt).where(
                *_pending_receipts(owner, now),
                Receipt.receipt_date.between(_shift_clamped(today, -_PREVIEW_LOOKBACK_DAYS).isoformat(),
                                             _shift_clamped(today, 1).isoformat()),
            ).order_by(Receipt.receipt_date.desc(), Receipt.id).limit(MAX_PREVIEW_RECEIPTS + 1)))

            truncated = len(receipts) > MAX_PREVIEW_RECEIPTS
            contender_counts = Counter()
            choices = []
            can_edit = "budget.receipts.edit" in self._permissions
            for receipt in receipts[:MAX_PREVIEW_RECEIPTS]:
                # Every peer suggestion can reserve a debit, even beyond the detail display cap.
                candidates = self._candidates(
                    session, owner, receipt, {}, include_fx=True, uncapped=True,
                    include_receipt_id=receipt.id if receipt.linked_account_id is not None else None,
                )
                contender_counts.update({_debit_key(candidate) for candidate in candidates})
                own_draft = receipt.status == "draft" and (
                    receipt.submitted_by == self._session_actor
                    or (receipt.submitted_by is None and self._session_actor == owner))
                if len(candidates) != 1 or not (own_draft or can_edit):
                    continue
                candidate, = candidates
                # A date that Hestia filled in is no evidence: a person has to look at that receipt by itself (#740).
                if receipt.date_assumed or not _strong_debit(receipt, candidate):
                    continue
                current_link = receipt.linked_account_id, entry_reference_digest(receipt.linked_entry_ref)
                if current_link == (None, None) or current_link == _debit_key(candidate):
                    choices.append((receipt, candidate))

            uncontested = [(receipt, candidate) for receipt, candidate in choices
                           if contender_counts[_debit_key(candidate)] == 1]
            truncated = truncated or len(uncontested) > MAX_PREVIEW_ROWS
            offers = uncontested[:MAX_PREVIEW_ROWS]
            # Forward matching handled the scan's peers exactly. A single conservative reverse query
            # accounts for every remaining pending receipt without inheriting either offer limit.
            reserved = _reserved_by_omitted_peers(session, owner, now, offers,
                                                 [receipt.id for receipt in receipts[:MAX_PREVIEW_RECEIPTS]],
                                                 self._open_candidate_token)
            preview = []
            for receipt, candidate in offers:
                if receipt.id in reserved:
                    continue
                # Read the fingerprint-checked counterparty for the issued candidate in the same snapshot.
                _account, _reference, _transaction, _payload, _fingerprint, creditor, *_ = self._resolve_bank_token_tx(
                    session, owner, candidate, expect_group=False,
                    shop_name=normalize_shop_name(receipt.raw_shop_name), raw_nip=receipt.raw_nip,
                )
                preview.append({
                    "receipt": self._summary(session, receipt),
                    "candidate": candidate,
                    "counterparty": private_text(creditor),
                    "amount_delta": sum_money((candidate["amount"], negate_money(receipt.total_amount))),
                })
            return {"rows": preview, "truncated": truncated}
