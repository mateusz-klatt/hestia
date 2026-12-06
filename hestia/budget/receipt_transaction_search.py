"""Owner-private stored transaction search and manual selection validation."""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from functools import partial
import hashlib
import hmac
import json
import re
from typing import NamedTuple

from sqlalchemy import and_, bindparam, exists, func, literal_column, select, text, tuple_

from ..db import (
    BudgetAccount as Account, BudgetAccountDisplay as Display, BudgetConnection as Connection,
    BudgetReceipt as Receipt, BudgetReceiptLinkGroup as Group, BudgetReceiptLinkMember as Member,
    BudgetTransaction as Transaction, BudgetTransactionMetadata as Metadata, BudgetTransferLeg as Leg,
)
from .analytics_core import AnalyticsError, canonical_money, compare_money, financial_fingerprint, negate_money, sum_money
from .delegated_audit import MATCH_READ, record_delegated_read
from .ingress_credential import verify_request_binding
from .device_token import write_device_audit
from .receipt_fx_rates import NBP_QUOTE_UNITS, cached_quote, quote_currency, reference_day
from .receipt_parser import (ReceiptError, fold_text, merchant_tokens, merchant_word_tokens, normalize_shop_name,
                             redact_digit_field, redact_pan)
from .receipt_reconcile import _payload_party_name, evidence_json, link_evidence, resolved_party_names
from .receipt_store import (BudgetReceiptStore, _ACTIVE_LINK, _ROW_ID, _enabled_account_filters, _json,
                            _shift_clamped, _short_account_label)
from .views import BudgetHTTPStore, BudgetQueryError, _date_filter

MANUAL_LINK_VERSION = (0, 67, 0)
PICKER_DETAILS_VERSION = (0, 76, 0)
PICKER_FX_VERSION = (0, 77, 0)
_BOOKING_DATE = literal_column("""CASE WHEN json_valid(budget_transactions.payload_json) THEN coalesce(
    json_extract(budget_transactions.payload_json, '$.booking_date'),
    json_extract(budget_transactions.payload_json, '$.value_date'),
    json_extract(budget_transactions.payload_json, '$.transaction_date'),
    '0001-01-01'
) END""")
_MASKED_SUFFIX = re.compile(r"[A-Za-z0-9]{1,4}\Z")
_ACCOUNT_DIGITS = re.compile(r"\d{8,}")
_STALE = "budget_receipt_stale_source"
_OCCUPIED = "budget_receipt_tx_already_linked"
_SORT_KEYS = {"amount": ("amount_rank", "date_distance"), "date": ("date_distance", "amount_rank")}


class SearchFilters(NamedTuple):
    date_from: str
    date_to: str
    closest_date: str
    currency: str
    total: str | None
    fee_total: str | None
    amounts: tuple[tuple[str | None, str | None], ...]
    merchants: tuple[str, ...]
    query: str
    account_id: str | None


class FxBasis(NamedTuple):
    day: str
    currency: str
    rate: str
    estimate: str


class FxSearchFilters(NamedTuple):
    basis: FxBasis
    bounds: tuple[str | None, str | None]


def _amount_range(total, lower, upper):
    with localcontext(prec=256):
        value = Decimal(total)
        return tuple(format(value * multiplier / 100, "f") for multiplier in (lower, upper))


def _filters(values, receipt, today):
    try:
        day = _date_filter(values.get("receipt_date") or receipt.receipt_date)
        anchor = date.fromisoformat(day) if day else today
        date_from = _date_filter(values.get("date_from")) or _shift_clamped(anchor, -30 if day else -90).isoformat()
        date_to = _date_filter(values.get("date_to")) or _shift_clamped(anchor, 60 if day else 0).isoformat()
    except BudgetQueryError:
        raise ReceiptError() from None
    if not 0 <= (date.fromisoformat(date_to) - date.fromisoformat(date_from)).days <= 400:
        raise ReceiptError()
    minimum, maximum = values.get("amount_min"), values.get("amount_max")
    if minimum is not None and maximum is not None and compare_money(minimum, maximum) > 0:
        raise ReceiptError()
    total = values.get("total_amount") or receipt.total_amount
    fee = receipt.fee_amount if receipt.gateway else None
    fee_total = sum_money((total, fee)) if total is not None and fee is not None and compare_money(fee, "0") > 0 else None
    wide = values.get("wide", False)
    currency = receipt.currency or values.get("currency") or "PLN"
    amounts = ((minimum, maximum),)
    if minimum is None and maximum is None and total is not None:
        lower, upper = (80, 120) if wide else (95, 105)
        amounts = tuple(_amount_range(target, lower, upper) for target in (total, fee_total) if target is not None)
    merchants = ()
    if not wide:
        shop = receipt.raw_shop_name
        if receipt.forwarded_manually and shop == "przekazane ręcznie":
            shop = None
        merchants = tuple(sorted(merchant_tokens(shop, receipt.raw_nip).union(merchant_word_tokens(receipt.gateway))))
    return SearchFilters(date_from, date_to, day or date_to, currency, total, fee_total, amounts, merchants,
                         fold_text((values.get("query") or "").strip()), values.get("account_id"))


def _fx_basis(session, currency, day, total):
    unit = quote_currency(currency, "PLN")
    day = reference_day(day)
    if total is None or compare_money(total, "0") <= 0:
        return None
    quote = cached_quote(session, unit, day)
    if quote is None:
        return None
    with localcontext(prec=256):
        rate = Decimal(quote["mid"]) / NBP_QUOTE_UNITS.get(unit, 1)
        estimate = Decimal(total) * rate
        return FxBasis(day.isoformat(), currency, canonical_money(format(rate, "f")),
                       canonical_money(format(estimate, "f")))


def _fx_filters(session, receipt, values, filters):
    basis = _fx_basis(session, filters.currency, values.get("receipt_date") or receipt.receipt_date, filters.total)
    if basis is None:
        return None
    bounds = values.get("amount_min"), values.get("amount_max")
    if bounds == (None, None):
        lower, upper = (80, 120) if values.get("wide") else (95, 115)
        bounds = _amount_range(basis.estimate, lower, upper)
    return FxSearchFilters(basis, bounds)


def _bank_text(payload, metadata_json, metadata_fingerprint, fingerprint):
    creditor = None
    if metadata_fingerprint == fingerprint:
        try:
            creditor = _payload_party_name(_json(metadata_json), "creditor")
        except (TypeError, ValueError, RecursionError):
            pass
    title = payload.get("title") or payload.get("description")
    lines = payload.get("remittance_information")
    titles = [title] if isinstance(title, str) and title else []
    if isinstance(lines, list):
        titles.extend(line for line in lines if isinstance(line, str) and line)
    return creditor or _payload_party_name(payload, "creditor"), titles


def _amount_delta(amount, total):
    return None if total is None else sum_money((amount, negate_money(total)))


def _rank(payload_json, metadata_json, metadata_fingerprint, *, filters, fx=None):
    """Return a sortable exact amount distance for eligible rows, or SQL NULL."""
    try:
        payload = _json(payload_json)
        fingerprint = financial_fingerprint(payload)
        booking_date = _date_filter(payload.get("booking_date") or payload.get("value_date")
                                    or payload.get("transaction_date"))
    except (TypeError, ValueError, RecursionError, BudgetQueryError):
        return None
    if booking_date is None:
        return None
    amount = payload["amount"]
    is_fx = fx is not None and payload["currency"] == "PLN"
    ranges = (fx.bounds,) if is_fx else filters.amounts
    if not any((minimum is None or compare_money(amount, minimum) >= 0)
               and (maximum is None or compare_money(amount, maximum) <= 0)
               for minimum, maximum in ranges):
        return None
    if filters.query or filters.merchants:
        creditor, titles = _bank_text(payload, metadata_json, metadata_fingerprint, fingerprint)
        texts = [_private_text(value) or "" for value in [creditor, *titles]]
        if filters.query and not any(filters.query in fold_text(value) for value in texts):
            return None
        if filters.merchants and not set(filters.merchants).intersection(merchant_word_tokens("\n".join(texts))):
            return None
    target = fx.basis.estimate if is_fx else filters.total
    distance = (_amount_delta(amount, target) or "0").lstrip("-")
    if fx is not None and not is_fx:
        # With both currencies present, compare absolute amount differences in PLN.
        with localcontext(prec=512):
            distance = format((Decimal(distance) * Decimal(fx.basis.rate)).normalize(), "f")
    # A length prefix orders integral parts numerically. Canonical fractional parts
    # already sort lexically, including when one is a prefix of the other.
    return f"{len(distance.partition('.')[0]):03d}{distance}"


def _private_text(value):
    if not value or not value.strip():
        return None
    try:
        masked = _ACCOUNT_DIGITS.sub("••••", redact_pan(value))
        return redact_digit_field(masked)[:240]
    except ReceiptError:
        return None


def _other_receipt_filters(owner, receipt_id, account_id, reference):
    return (
        Receipt.owner == owner, Receipt.id != receipt_id, _ACTIVE_LINK,
        Receipt.linked_account_id.is_not(None), Receipt.linked_entry_ref.is_not(None),
        Receipt.linked_account_id == account_id, Receipt.linked_entry_ref == reference,
    )


def _other_receipt(owner, receipt_id, account_id, reference):
    return exists().where(*_other_receipt_filters(owner, receipt_id, account_id, reference))


def _group_reserved(owner, account_id, reference, *, own_receipt_id=None):
    reservation = exists().where(Group.owner == owner, Group.account_id == account_id, Group.entry_reference == reference)
    if own_receipt_id is not None:
        own_member = exists().where(Member.receipt_id == own_receipt_id, Member.owner == owner,
                                    Member.group_id == Group.id)
        reservation = reservation.where(Group.evidence_receipt_id.is_distinct_from(own_receipt_id), ~own_member)
    return reservation


def _transfer_leg(account_id, reference):
    return exists().where(Leg.account_id == account_id, Leg.entry_reference == reference)


def _query(owner, receipt_id, filters, after, limit, *, sort="amount", include_linked=False, fx=None):
    account_id, reference = Transaction.account_id, Transaction.entry_reference
    payload = Transaction.payload_json
    # CASE protects the JSON functions even when SQLite reorders predicates.
    valid_payload = func.iif(func.json_valid(payload), payload, None)
    currency = func.json_extract(valid_payload, "$.currency")
    currencies = (filters.currency, "PLN") if fx is not None else (filters.currency,)
    amount_rank = func.hestia_receipt_tx_rank(payload, Metadata.payload_json, Metadata.ledger_fingerprint)
    date_distance = func.abs(func.julianday(_BOOKING_DATE) - func.julianday(filters.closest_date))
    transfer_leg = _transfer_leg(account_id, reference)
    sort_keys = _SORT_KEYS[sort]
    statement = (
        select(_BOOKING_DATE.label("booking_date"), _ROW_ID.label("row_id"), account_id, reference, payload,
               amount_rank.label("amount_rank"), date_distance.label("date_distance"),
               Connection.bank_name, Display.product, Display.masked_suffix,
               Metadata.payload_json.label("metadata_json"), Metadata.ledger_fingerprint)
        .select_from(Account)
        .join(Transaction, account_id == Account.id)
        .join(Connection, Connection.id == Account.connection_id)
        .outerjoin(Display, Display.account_id == account_id)
        .outerjoin(Metadata, and_(Metadata.account_id == account_id, Metadata.entry_reference == reference,
                                  Metadata.owner == owner))
        .where(
            *_enabled_account_filters(owner, require_enabled_connection=False),
            Transaction.uncertain.is_(False),
            _BOOKING_DATE >= bindparam("picker_start", filters.date_from),
            _BOOKING_DATE <= bindparam("picker_end", filters.date_to),
            func.json_extract(valid_payload, "$.status") == "BOOK",
            func.json_extract(valid_payload, "$.credit_debit_indicator") == "DBIT",
            currency.in_(currencies),
        )
    )
    if include_linked:
        statement = statement.outerjoin(
            Receipt, and_(*_other_receipt_filters(owner, receipt_id, account_id, reference)),
        ).add_columns(
            Receipt.id.label("linked_receipt_id"),
            Receipt.raw_shop_name.label("linked_shop"),
            Receipt.receipt_date.label("linked_date"),
            _group_reserved(owner, account_id, reference).label("group_reserved"),
            transfer_leg.label("transfer_leg"),
        )
    else:
        statement = statement.where(
            ~_other_receipt(owner, receipt_id, account_id, reference),
            ~_group_reserved(owner, account_id, reference, own_receipt_id=receipt_id),
            ~transfer_leg,
        )
    statement = statement.where(amount_rank.is_not(None)).order_by(*sort_keys, _ROW_ID).limit(limit + 1)
    if filters.account_id is not None:
        statement = statement.where(account_id == filters.account_id)
    if after is not None:
        ranks = {"amount_rank": amount_rank, "date_distance": date_distance}
        statement = statement.where(tuple_(*(ranks[key] for key in sort_keys), _ROW_ID) > tuple_(*after))
    return statement


def _linked_to(entry, evidence_target):
    if entry.linked_receipt_id is not None:
        linked = {"kind": "receipt", "raw_shop_name": redact_digit_field(entry.linked_shop),
                  "receipt_date": entry.linked_date}
        if evidence_target is not None and evidence_target.id == entry.linked_receipt_id:
            linked["evidence"] = {"target_receipt_id": evidence_target.id,
                                  "target_expected_version": evidence_target.version}
        return linked
    if entry.group_reserved:
        return {"kind": "group"}
    if entry.transfer_leg:
        return {"kind": "transfer"}
    return None


class ReceiptTransactionSearch(BudgetReceiptStore):
    def _transaction_id(self, owner, receipt_id, row_id, account_id, reference, fingerprint, *, fx=None):
        parts = [owner, receipt_id, row_id, account_id, reference, fingerprint]
        if fx is not None:
            parts.append(fx)
        data = json.dumps(parts, ensure_ascii=True)
        digest = hmac.new(self._evidence_key, b"manual-transaction-v1\0" + data.encode("ascii"), hashlib.sha256)
        return f"{row_id}.{digest.hexdigest()}"

    def search_transactions(self, owner, values, *, include_picker_details=False, include_picker_fx=False):
        with self.sessions() as session:
            session.execute(text("BEGIN"))
            # A browser delegate resolves to its sole target ledger here (#413).
            owner = self._owner(session, owner, "budget.receipts.match")
            receipt = self._owned(session, owner, values["receipt_id"])
            now = self._now()
            filters = _filters(values, receipt, datetime.fromtimestamp(now, UTC).date())
            use_fx = include_picker_fx and values.get("fx", True) and filters.currency != "PLN"
            fx = _fx_filters(session, receipt, values, filters) if use_fx else None
            # The verified human is in the context: a cursor never replays for another actor (#413).
            context = {"operation": "receipt-transaction-search", "owner": owner, "actor": self._session_actor,
                       "receipt": receipt.id, "filters": json.dumps(filters, separators=(",", ":"))}
            sort = values.get("sort", "date") if include_picker_details else "amount"
            include_linked = include_picker_details and values.get("include_linked", False)
            if include_picker_details:
                context.update(sort=sort, include_linked=include_linked)
            if fx is not None:
                context["fx"] = json.dumps(fx, separators=(",", ":"))
            try:
                after = BudgetHTTPStore._decode_cursor(self, values.get("cursor"), context, now)
            except BudgetQueryError:
                raise ReceiptError() from None
            connection = session.connection().connection.driver_connection
            connection.create_function("hestia_receipt_tx_rank", 3, partial(_rank, filters=filters, fx=fx),
                                       deterministic=True)
            limit = values.get("limit", 25)
            statement = _query(
                owner, receipt.id, filters, None if after is None else json.loads(after[1]), limit,
                sort=sort, include_linked=include_linked, fx=fx,
            )
            if self._device_id is not None and filters.account_id is not None:
                # The manual picker uses enabled accounts without card-suffix filtering.
                accounts, _ = self._scope_accounts(session, owner, None)
                statement = statement.where(filters.account_id in accounts)
            results = session.execute(statement).all()
            page = results[:limit]
            next_cursor = None
            if len(results) > limit:
                last = page[-1]
                rank = json.dumps([*(getattr(last, key) for key in _SORT_KEYS[sort]), last.row_id],
                                  separators=(",", ":"))
                next_cursor = self._cursor(context, (last.booking_date, rank), now)
            items = [self._item(owner, receipt.id, entry, filters, fx=fx) for entry in page]
            if include_picker_details:
                self._add_picker_details(session, owner, receipt, filters, page, items, include_linked=include_linked)
            result = {"items": items, "next_cursor": next_cursor}
            if use_fx and fx is None:
                result["fx_unavailable"] = True
        if self._device_id is not None:
            with self.transaction() as session:
                verify_request_binding(session, owner, "budget.receipts.match")  # nothing leaves after a revoke
                write_device_audit(session, owner, self._device_id, "receipt_transaction_search", now,
                                   actor=self._session_actor)
        elif self._session_actor != owner:
            record_delegated_read(self.sessions, owner=owner, actor=self._session_actor,
                                  operation="transaction_search", now=now, subject_type=MATCH_READ,
                                  permission="budget.receipts.match")
        return result

    def _add_picker_details(self, session, owner, receipt, filters, page, items, *, include_linked):
        anchor = date.fromisoformat(filters.closest_date)
        target = None
        if (include_linked and self._can_attach_evidence()
                and any(entry.linked_receipt_id is not None for entry in page)):
            target = self._evidence_target(session, owner, receipt)
        for entry, item in zip(page, items):
            item["date_delta_days"] = (date.fromisoformat(entry.booking_date) - anchor).days
            item["linked_to"] = _linked_to(entry, target) if include_linked else None

    def _item(self, owner, receipt_id, entry, filters, *, fx):
        payload = _json(entry.payload_json)
        fingerprint = financial_fingerprint(payload)
        creditor, titles = _bank_text(payload, entry.metadata_json, entry.ledger_fingerprint, fingerprint)
        suffix = entry.masked_suffix
        label = _short_account_label(
            _private_text(entry.bank_name) or "", _private_text(entry.product),
            suffix if suffix and _MASKED_SUFFIX.fullmatch(suffix) else None,
        )
        basis = fx.basis if fx is not None and payload["currency"] == "PLN" else None
        delta = _amount_delta(payload["amount"], filters.total) if basis is None else None
        fee_delta = _amount_delta(payload["amount"], filters.fee_total) if basis is None else None
        item = {
            "id": self._transaction_id(owner, receipt_id, entry.row_id, entry.account_id,
                                       entry.entry_reference, fingerprint, fx=basis),
            "date": entry.booking_date,
            "amount": canonical_money(payload["amount"]), "currency": payload["currency"],
            "amount_delta": delta,
            "includes_fee": fee_delta is not None and compare_money(fee_delta.lstrip("-"), delta.lstrip("-")) < 0,
            "account_label": label, "counterparty": _private_text(creditor),
            "title": _private_text("\n".join(titles)),
        }
        if basis is not None:
            with localcontext(prec=512):
                estimate = Decimal(basis.estimate)
                delta_pct = (Decimal(payload["amount"]) / estimate - 1) * 100
                item["pln_estimate"] = canonical_money(format(estimate, ".2f"))
                item["delta_pct"] = canonical_money(format(delta_pct, ".2f"))
        return item

    def confirm_manual(self, owner, values, *, include_picker_fx=False):
        # Supply the established confirmation method with its internal link shape.
        # _confirmed_link fills both ledger keys inside the confirmation transaction.
        link = {"account_id": "manual", "entry_reference": "manual", "candidate_token": values["link"]["transaction_id"]}
        return self.confirm(owner, {**values, "link": link}, include_fx=include_picker_fx)

    def _confirmed_link(self, session, owner, cleaned, link, row, *, include_fx=False):
        transaction_id = link["candidate_token"]
        row_id = int(transaction_id.split(".", 1)[0])
        if row_id > 2**63 - 1:
            raise ReceiptError(_STALE, 409)
        transaction = session.scalar(
            select(Transaction).join(Account).join(Connection).where(
                _ROW_ID == row_id, *_enabled_account_filters(owner, require_enabled_connection=False),
            )
        )
        if transaction is None and self._device_id is not None:
            raise ReceiptError("budget_receipt_not_found", 404)
        currency = row.currency or cleaned["currency"]
        if (transaction is None or transaction.uncertain
                or cleaned["receipt_kind"] != "purchase" or cleaned["currency"] != currency):
            raise ReceiptError(_STALE, 409)
        account_id, reference = transaction.account_id, transaction.entry_reference
        try:
            payload = _json(transaction.payload_json)
            fingerprint = financial_fingerprint(payload)
        except (AnalyticsError, TypeError, ValueError, RecursionError):
            raise ReceiptError(_STALE, 409) from None
        fx = None
        if payload["currency"] != currency:
            if include_fx and payload["currency"] == "PLN":
                fx = _fx_basis(session, currency, cleaned["receipt_date"], cleaned["total_amount"])
            if fx is None:
                raise ReceiptError(_STALE, 409)
        if (payload["status"] != "BOOK" or payload["credit_debit_indicator"] != "DBIT"
                or not hmac.compare_digest(transaction_id, self._transaction_id(
                    owner, row.id, row_id, account_id, reference, fingerprint, fx=fx,
                ))):
            raise ReceiptError(_STALE, 409)
        if session.scalar(select(
            _other_receipt(owner, row.id, account_id, reference) | _group_reserved(owner, account_id, reference)
            | _transfer_leg(account_id, reference)
        )):
            raise ReceiptError(_OCCUPIED, 409)
        creditor, debtor = resolved_party_names(session, owner, account_id, reference, payload, fingerprint)
        evidence = link_evidence(
            owner, account_id, reference, payload, normalize_shop_name(cleaned["raw_shop_name"]),
            cleaned["raw_nip"], creditor, fingerprint, debtor=debtor,
        )
        link.update(account_id=account_id, entry_reference=reference)
        return fingerprint, evidence_json(evidence)
