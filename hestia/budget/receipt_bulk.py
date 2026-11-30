"""Bounded owner preview of unambiguous one-to-one receipt matches."""
from collections import Counter
from datetime import UTC, datetime

from sqlalchemy import Numeric, and_, cast, or_, select

from ..db import BudgetReceipt as Receipt
from .analytics_core import canonical_money, negate_money, sum_money
from .device_token import DeviceTokenError
from .receipt_parser import DRAFT_TTL_SECONDS, normalize_shop_name
from .receipt_reconcile import entry_reference_digest
from .receipt_store import BudgetReceiptStore, _receipt_grouped, _shift_clamped
from .receipt_transaction_search import _private_text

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


class ReceiptBulkPreview(BudgetReceiptStore):
    def bulk_preview(self, owner):
        with self._read(owner, permission=None) as session:
            if (self._device_id is not None or self._session_actor != owner
                    or not _PREVIEW_PERMISSIONS <= self._permissions):
                raise DeviceTokenError(403, "budget_forbidden")

            now = self._now()
            today = datetime.fromtimestamp(now, UTC).date()
            receipts = list(session.scalars(select(Receipt).where(
                Receipt.owner == owner,
                Receipt.status.in_(("draft", "imported", "needs_review")),
                Receipt.total_amount.is_not(None), cast(Receipt.total_amount, Numeric) > 0,
                Receipt.currency.is_not(None),
                Receipt.receipt_date.between(_shift_clamped(today, -_PREVIEW_LOOKBACK_DAYS).isoformat(),
                                             _shift_clamped(today, 1).isoformat()),
                or_(Receipt.payment_method.is_(None), Receipt.payment_method.not_in(("cash", "mixed"))),
                Receipt.evidence_for_receipt_id.is_(None), ~_receipt_grouped(owner, Receipt.id),
                or_(Receipt.status != "draft", and_(
                    Receipt.created_at > now - DRAFT_TTL_SECONDS,
                    or_(Receipt.raw_text_expires_at.is_(None), Receipt.raw_text_expires_at > now),
                )),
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
                own_draft = receipt.status == "draft" and receipt.submitted_by in (None, owner)
                if len(candidates) != 1 or not (own_draft or can_edit):
                    continue
                candidate, = candidates
                if not _strong_debit(receipt, candidate):
                    continue
                current_link = receipt.linked_account_id, entry_reference_digest(receipt.linked_entry_ref)
                if current_link == (None, None) or current_link == _debit_key(candidate):
                    choices.append((receipt, candidate))

            preview = []
            for receipt, candidate in choices:
                if contender_counts[_debit_key(candidate)] != 1:
                    continue
                if len(preview) == MAX_PREVIEW_ROWS:
                    truncated = True
                    break
                # Read the fingerprint-checked counterparty for the issued candidate in the same snapshot.
                _account, _reference, _transaction, _payload, _fingerprint, creditor, *_ = self._resolve_bank_token_tx(
                    session, owner, candidate, expect_group=False,
                    shop_name=normalize_shop_name(receipt.raw_shop_name), raw_nip=receipt.raw_nip,
                )
                preview.append({
                    "receipt": self._summary(session, receipt),
                    "candidate": candidate,
                    "counterparty": _private_text(creditor),
                    "amount_delta": sum_money((candidate["amount"], negate_money(receipt.total_amount))),
                })
            return {"rows": preview, "truncated": truncated}
