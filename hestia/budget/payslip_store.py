"""Owner-only payslip persistence (issue #372).

Every accessor takes the owner and filters by it, so one user can never read,
list or delete another user's payslip. Only allowlisted headline figures and
coded component totals are stored: no employee identifiers, raw text or PDF
bytes. Every stored free-text string passes ``_payslip_safe``, which fails
closed instead of redacting.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal
import json
import unicodedata
import uuid

from sqlalchemy import and_, case, delete, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from ..db import (PAYSLIP_COMPONENT_CODES, PAYSLIP_MAX_YEAR, PAYSLIP_MIN_YEAR, BudgetAccount as Account,
                  BudgetAnalyticsAudit as Audit, BudgetConnection as Connection, BudgetPayslip as Payslip,
                  BudgetPayslipComponent as Component, BudgetReceipt as Receipt,
                  BudgetReceiptLinkGroup as ReceiptLinkGroup, BudgetTransaction as Transaction)
from .analytics_core import canonical_money
from .gmail_invoice import _safe_field
from .receipt_parser import DRAFT_TTL_SECONDS, ReceiptError, valid_nip
from .receipt_reconcile import _fingerprint

INVALID_REQUEST = "budget_payslip_invalid_request"
SENSITIVE_FIELD = "budget_payslip_sensitive_field"
NOT_FOUND = "budget_payslip_not_found"
CONFLICT = "budget_payslip_conflict"
QUOTA_EXCEEDED = "budget_payslip_quota_exceeded"
STALE_LINK = "budget_payslip_stale_link"

STATUS_DRAFT = "draft"
STATUS_CONFIRMED = "confirmed"
STATUSES = (STATUS_DRAFT, STATUS_CONFIRMED)
SOURCE_KINDS = ("paste", "pdf")
CURRENCY = "PLN"
MONEY_FIELDS = ("gross_amount", "net_amount", "pit_advance", "social_employee", "health")
EMPLOYER_NAME = "employer_name"
EMPLOYER_NIP = "employer_nip"
PAY_PERIOD = "pay_period"
PAYMENT_DATE = "payment_date"
_FIELDS = frozenset((EMPLOYER_NAME, EMPLOYER_NIP, PAY_PERIOD, PAYMENT_DATE, *MONEY_FIELDS))
_CONFIRMED_REQUIRED = (PAY_PERIOD, "gross_amount", "net_amount")
MAX_TEXT_CHARS = 128
MAX_DIGIT_RUN = 4
MAX_AMOUNT = Decimal("9999999.99")
_FRACTION_DIGITS = 2
_LINE_BREAK_CATEGORIES = frozenset(("Zl", "Zp"))
MAX_PAGE = 100
# The same active-draft quota as receipts: a draft past it is refused, not evicted.
MAX_DRAFTS = 20
AUDIT_SUBJECT = "payslip"
# A salary credit is offered from 5 days before to 10 days after the payslip's payment date: weekends,
# bank holidays and clearing-session lag delay the booking, and an employer may pay a few days early.
LINK_DAYS_BEFORE = 5
LINK_DAYS_AFTER = 10
# Without a payment date: the 15th of the pay-period month to the 12th of the next month (the Labour
# Code deadline is the 10th, plus booking lag), with the 10th as the anchor for date ordering.
_PERIOD_WINDOW_START_DAY = 15
_PERIOD_WINDOW_END_DAY = 12
_PERIOD_ANCHOR_DAY = 10
MAX_LINK_CANDIDATES = 10
_BANK_DATE_FIELDS = ("booking_date", "value_date")
_STATUS_CODES = (400, 404, 409, 413)


class PayslipError(ValueError):
    """A fixed diagnostic code. The message never carries input text."""

    CODES = frozenset({INVALID_REQUEST, SENSITIVE_FIELD, NOT_FOUND, CONFLICT, QUOTA_EXCEEDED, STALE_LINK})

    def __init__(self, code=INVALID_REQUEST, status=400):
        self.code = code if code in self.CODES else INVALID_REQUEST
        self.status = status if type(status) is int and status in _STATUS_CODES else 400
        super().__init__(self.code)


def _single_line(value):
    return not any(unicodedata.category(char)[0] == "C" or unicodedata.category(char) in _LINE_BREAK_CATEGORIES
                   for char in value)


def _longest_digit_run(value):
    longest = run = 0
    for char in value:
        run = run + 1 if char.isdecimal() else 0
        longest = max(longest, run)
    return longest


_AT_SIGNS = frozenset("@\uff20\ufe6b")


def _payslip_safe(value):
    """Return ``value`` unchanged, or fail closed if it may carry personal data.

    A stored string is one line of 1 to 128 characters with at least one
    letter, so pasted raw text cannot become a name. A run of five or more
    digits may be an employee number or national ID and is refused. The Gmail
    invoice per-field gate then checks PESEL checksums, PANs, IBANs and
    e-mail addresses.
    """
    if (not isinstance(value, str) or not 1 <= len(value) <= MAX_TEXT_CHARS or not _single_line(value)
            or not any(char.isalpha() for char in value)):
        raise PayslipError()
    if _longest_digit_run(value) > MAX_DIGIT_RUN or any(char in _AT_SIGNS for char in value):
        # Any at sign may be an e-mail address, including internationalised ones the gate misses.
        raise PayslipError(SENSITIVE_FIELD)
    try:
        safe = _safe_field(value)
    except ReceiptError:
        safe = None
    if safe is None:
        raise PayslipError(SENSITIVE_FIELD)
    return value


def _is_amount_shape(value):
    """ASCII ``<integer>.<2 digits>`` with no leading zero, such as ``0.50`` or ``1234.56``."""
    if not isinstance(value, str) or not value.isascii():
        return False
    integer, dot, fraction = value.partition(".")
    return (bool(dot) and len(fraction) == _FRACTION_DIGITS and integer.isdigit() and fraction.isdigit()
            and (integer == "0" or not integer.startswith("0")))


def _money(value):
    """An exact amount. Identifier-shaped input (a PESEL, an account number) is not a plausible amount."""
    if not _is_amount_shape(value) or Decimal(value) > MAX_AMOUNT:
        raise PayslipError()
    return value


def _iso(value, length, suffix=""):
    """An exact ISO date (``YYYY-MM-DD``) or month (``YYYY-MM``)."""
    if not isinstance(value, str) or len(value) != length:
        raise PayslipError()
    try:
        parsed = date.fromisoformat(value + suffix)
    except ValueError:
        raise PayslipError() from None
    if parsed.isoformat() != value + suffix or not PAYSLIP_MIN_YEAR <= parsed.year <= PAYSLIP_MAX_YEAR:
        raise PayslipError()
    return value


def _nip(value):
    if not valid_nip(value):
        raise PayslipError()
    return value


_VALIDATORS = {
    EMPLOYER_NAME: _payslip_safe,
    EMPLOYER_NIP: _nip,
    PAY_PERIOD: lambda value: _iso(value, 7, "-01"),
    PAYMENT_DATE: lambda value: _iso(value, 10),
    **dict.fromkeys(MONEY_FIELDS, _money),
}


def _clean_fields(fields):
    if not isinstance(fields, Mapping) or not _FIELDS.issuperset(fields):
        raise PayslipError()
    return {name: None if value is None else _VALIDATORS[name](value) for name, value in fields.items()}


def _word_tokens(value):
    """Casefolded alphanumeric runs, so a username only matches as whole words."""
    tokens, current = [], []
    for char in value.casefold():
        if char.isalnum():
            current.append(char)
        elif current:
            tokens.append("".join(current))
            current = []
    if current:
        tokens.append("".join(current))
    return tokens


def _reject_owner_name(name, owner):
    """The owner's own username is never an employer name; this catches a pasted employee block."""
    if name is None:
        return
    owner_tokens = _word_tokens(owner)
    if not owner_tokens or not owner.isascii():
        # Tokenless usernames and scripts written without spaces keep the strict substring check.
        if owner.casefold() in name.casefold():
            raise PayslipError(SENSITIVE_FIELD)
        return
    name_tokens, width = _word_tokens(name), len(owner_tokens)
    if any(name_tokens[start:start + width] == owner_tokens for start in range(len(name_tokens) - width + 1)):
        raise PayslipError(SENSITIVE_FIELD)


def _clean_components(components):
    if not isinstance(components, Mapping) or not set(PAYSLIP_COMPONENT_CODES).issuperset(components):
        raise PayslipError()
    return {code: _money(amount) for code, amount in components.items()}


def _linked_transaction(row):
    if row.linked_account_id is None:
        return None
    return {"account_id": row.linked_account_id, "entry_reference": row.linked_entry_ref}


def _list_link(row):
    link = _linked_transaction(row)
    return None if link is None else link | {"fingerprint": row.linked_fingerprint}


def _summary(row):
    result = {name: getattr(row, name) for name in ("id", "status", "source_kind", "currency", *_FIELDS)}
    result.update(linked=row.linked_account_id is not None, version=row.version,
                  draft_expires_at=row.draft_expires_at, created_at=row.created_at, updated_at=row.updated_at)
    return result


def _audit_payload(row, action):
    """Identifiers and state only: never amounts, names, periods, dates or the linked transaction."""
    return {"payslip_id": row.id, "action": action, "status": row.status, "version": row.version,
            "source_kind": row.source_kind, "linked": row.linked_account_id is not None}


def _write_audit(session, owner, action, before, after, now):
    def encode(value):
        return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"))

    session.add(Audit(owner=owner, subject_type=AUDIT_SUBJECT, subject_id=after["payslip_id"], action=action,
                      before_json=encode(before), after_json=encode(after), changed_at=now))


def _add_components(session, owner, payslip_id, parts):
    session.add_all(Component(payslip_id=payslip_id, owner=owner, code=code, amount=amount)
                    for code, amount in parts.items())
    session.flush()


def _require_confirmable(values):
    if any(values.get(name) is None for name in _CONFIRMED_REQUIRED):
        raise PayslipError()


def create_payslip(session, owner, *, source_kind, now, fields=None, components=None, status=STATUS_DRAFT):
    """Validate and insert one payslip for ``owner``. Returns its detail dict."""
    if source_kind not in SOURCE_KINDS or status not in STATUSES:
        raise PayslipError()
    values = _clean_fields({} if fields is None else fields)
    _reject_owner_name(values.get(EMPLOYER_NAME), owner)
    parts = _clean_components({} if components is None else components)
    if status == STATUS_CONFIRMED:
        _require_confirmable(values)
    row = Payslip(
        id=str(uuid.uuid4()), owner=owner, status=status, source_kind=source_kind, currency=CURRENCY,
        draft_expires_at=now + DRAFT_TTL_SECONDS if status == STATUS_DRAFT else None,
        version=1, created_at=now, updated_at=now, **values,
    )
    session.add(row)
    session.flush()
    _add_components(session, owner, row.id, parts)
    _write_audit(session, owner, "create", None, _audit_payload(row, "create"), now)
    return get_payslip(session, owner, row.id)


def get_payslip(session, owner, payslip_id):
    """The owner's payslip with its components, or ``None`` (also for another owner's id)."""
    row = session.scalar(select(Payslip).where(Payslip.id == payslip_id, Payslip.owner == owner)
                         .execution_options(populate_existing=True))
    if row is None:
        return None
    order = {code: index for index, code in enumerate(PAYSLIP_COMPONENT_CODES)}
    parts = session.scalars(select(Component).where(Component.payslip_id == row.id, Component.owner == owner)).all()
    result = _summary(row)
    result["components"] = [{"code": part.code, "amount": part.amount}
                            for part in sorted(parts, key=lambda part: order[part.code])]
    result["linked_transaction"] = _linked_transaction(row)
    return result


def _check_limit(limit):
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE:
        raise PayslipError()


def _ordered(owner):
    return (select(Payslip).where(Payslip.owner == owner)
            .order_by(Payslip.pay_period.desc().nulls_last(), Payslip.id))


def list_payslips(session, owner, *, limit=MAX_PAGE):
    """The owner's payslips, newest pay period first, without components."""
    _check_limit(limit)
    return [_summary(row) for row in session.scalars(_ordered(owner).limit(limit)).all()]


def _after(last):
    """Rows strictly after ``last`` under ``ORDER BY pay_period DESC NULLS LAST, id``."""
    if last.pay_period is None:
        return and_(Payslip.pay_period.is_(None), Payslip.id > last.id)
    return or_(Payslip.pay_period.is_(None), Payslip.pay_period < last.pay_period,
               and_(Payslip.pay_period == last.pay_period, Payslip.id > last.id))


def _owned(session, owner, payslip_id):
    row = session.scalar(select(Payslip).where(Payslip.id == payslip_id, Payslip.owner == owner)
                         .execution_options(populate_existing=True))
    if row is None:
        raise PayslipError(NOT_FOUND, 404)
    return row


def page_payslips(session, owner, *, limit=50, cursor=None, with_links=False):
    """One keyset page of summaries, ``with_links`` to their credits. ``cursor`` is the last id of the previous page.

    The cursor is an id the owner already holds, so it carries nothing new; a
    cursor that is not one of the owner's payslips (deleted meanwhile, or
    foreign) is an invalid request.
    """
    _check_limit(limit)
    query = _ordered(owner)
    if cursor is not None:
        try:
            last = _owned(session, owner, cursor)
        except PayslipError:
            raise PayslipError() from None
        query = query.where(_after(last))
    rows = session.scalars(query.limit(limit + 1)).all()
    page = [_summary(row) | ({"linked_transaction": _list_link(row)} if with_links else {}) for row in rows[:limit]]
    return {"payslips": page, "next_cursor": page[-1]["id"] if len(rows) > limit else None}


_SQLITE_MAX_INT = 2**63 - 1


def _version_match(owner, payslip_id, expected_version):
    """The compare-and-swap predicate: the owner's row, still at the version the caller saw.

    A version beyond SQLite's signed 64-bit range can never be current, so it binds as 0
    (stored versions are >= 1) and the swap fails as a conflict instead of overflowing.
    """
    if expected_version > _SQLITE_MAX_INT:
        expected_version = 0
    return Payslip.id == payslip_id, Payslip.owner == owner, Payslip.version == expected_version


def _swap_failed(session, owner, payslip_id):
    """A compare-and-swap matched no row. Re-read: gone (or foreign) is 404, otherwise a stale version is 409."""
    if session.scalar(select(Payslip.id).where(Payslip.id == payslip_id, Payslip.owner == owner)) is None:
        raise PayslipError(NOT_FOUND, 404)
    raise PayslipError(CONFLICT, 409)


def delete_payslip(session, owner, payslip_id, expected_version=None, *, now=None):
    """Delete the owner's payslip; its components cascade. Another owner's id is not found.

    With ``expected_version`` the delete is one compare-and-swap statement, so a
    payslip changed since that version is never erased (409); it is audited at ``now``.
    """
    match = ((Payslip.id == payslip_id, Payslip.owner == owner) if expected_version is None
             else _version_match(owner, payslip_id, expected_version))
    deleted = session.execute(delete(Payslip).where(*match).returning(
        Payslip.id, Payslip.status, Payslip.version, Payslip.source_kind, Payslip.linked_account_id,
    ).execution_options(synchronize_session=False)).all()
    if not deleted:
        _swap_failed(session, owner, payslip_id)
    if expected_version is not None:
        state = _audit_payload(deleted[0], "delete")
        _write_audit(session, owner, "delete", state, state, now)


def count_drafts(session, owner):
    return session.scalar(select(func.count()).select_from(Payslip).where(
        Payslip.owner == owner, Payslip.status == STATUS_DRAFT))


def purge_expired_drafts(session, owner, now):
    """Delete expired drafts (all owners when ``owner`` is None) and their audit trail. Returns the count.

    The draft status and expiry are checked in the DELETE itself, so a payslip
    confirmed concurrently (status confirmed, no expiry) is never erased.
    """
    query = delete(Payslip).where(Payslip.status == STATUS_DRAFT, Payslip.draft_expires_at < now)
    if owner is not None:
        query = query.where(Payslip.owner == owner)
    expired = session.execute(query.returning(Payslip.id, Payslip.owner)
                              .execution_options(synchronize_session=False)).all()
    for payslip_id, row_owner in expired:
        session.execute(delete(Audit).where(Audit.owner == row_owner, Audit.subject_type == AUDIT_SUBJECT,
                                            Audit.subject_id == payslip_id))
    return len(expired)


def create_draft(session, owner, *, source_kind, now, fields, components):
    """Purge the owner's expired drafts, enforce the draft quota and insert one draft."""
    purge_expired_drafts(session, owner, now)
    if count_drafts(session, owner) >= MAX_DRAFTS:
        raise PayslipError(QUOTA_EXCEEDED, 413)
    return create_payslip(session, owner, source_kind=source_kind, now=now, fields=fields, components=components)


def confirm_payslip(session, owner, payslip_id, *, expected_version, fields, components, now):
    """Store exactly the owner's submitted values and mark the payslip confirmed.

    ``fields`` must name every headline field (a value or ``None``); nothing is
    taken from the stored draft. Components replace the stored set.
    """
    if not isinstance(fields, Mapping) or set(fields) != _FIELDS:
        raise PayslipError()
    values = _clean_fields(fields)
    _reject_owner_name(values[EMPLOYER_NAME], owner)
    parts = _clean_components(components)
    _require_confirmable(values)
    current = _owned(session, owner, payslip_id)
    if current.version != expected_version or current.linked_account_id is not None:
        # A linked payslip is unlinked first, so edited figures never outlive the credit they were matched to.
        raise PayslipError(CONFLICT, 409)
    before = _audit_payload(current, "confirm")
    # Versions only grow, so a matching swap below leaves the state read above; of two
    # confirms at the same version only one statement matches.
    swapped = session.execute(
        update(Payslip).where(*_version_match(owner, payslip_id, expected_version),
                              Payslip.linked_account_id.is_(None))
        .values(**values, status=STATUS_CONFIRMED, draft_expires_at=None, version=expected_version + 1,
                updated_at=now)
        .execution_options(synchronize_session=False)
    )
    if swapped.rowcount != 1:
        _swap_failed(session, owner, payslip_id)
    session.execute(delete(Component).where(Component.payslip_id == payslip_id, Component.owner == owner))
    session.flush()
    _add_components(session, owner, payslip_id, parts)
    _write_audit(session, owner, "confirm", before, _audit_payload(_owned(session, owner, payslip_id), "confirm"),
                 now)
    return get_payslip(session, owner, payslip_id)


def _link_window(row):
    """``(first, last, anchor)`` dates for a confirmed payslip's salary credit."""
    if row.payment_date is not None:
        anchor = date.fromisoformat(row.payment_date)
        return anchor - timedelta(days=LINK_DAYS_BEFORE), anchor + timedelta(days=LINK_DAYS_AFTER), anchor
    month = date.fromisoformat(row.pay_period + "-01")
    following = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
    return (month.replace(day=_PERIOD_WINDOW_START_DAY), following.replace(day=_PERIOD_WINDOW_END_DAY),
            following.replace(day=_PERIOD_ANCHOR_DAY))


def _linkable(session, owner, payslip_id):
    row = _owned(session, owner, payslip_id)
    if row.status != STATUS_CONFIRMED:
        raise PayslipError(CONFLICT, 409)
    return row


def _candidate_rows(owner, row, first, last):
    """Booked, certain credits in the payslip's currency on the owner's enabled accounts, inside the window.

    Credits linked to another payslip, a receipt or a receipt link group are excluded. Amounts are
    compared exactly in Python, because bank payloads may carry non-canonical decimals.
    """
    bank = case((func.json_valid(Transaction.payload_json), Transaction.payload_json))
    window = [func.json_extract(bank, "$." + field).between(first.isoformat(), last.isoformat())
              for field in _BANK_DATE_FIELDS]
    key = (Transaction.account_id, Transaction.entry_reference)
    return (
        select(Transaction).join(Account, Account.id == Transaction.account_id)
        .join(Connection, Connection.id == Account.connection_id)
        .where(
            Account.owner == owner, Connection.owner == owner, Account.enabled.is_(True),
            Connection.enabled.is_(True), Transaction.uncertain.is_(False), or_(*window),
            func.json_extract(bank, "$.status") == "BOOK",
            func.json_extract(bank, "$.credit_debit_indicator") == "CRDT",
            func.json_extract(bank, "$.currency") == row.currency,
            ~exists().where(Payslip.linked_account_id == key[0], Payslip.linked_entry_ref == key[1],
                            Payslip.id != row.id),
            ~exists().where(Receipt.linked_account_id == key[0], Receipt.linked_entry_ref == key[1]),
            ~exists().where(ReceiptLinkGroup.account_id == key[0], ReceiptLinkGroup.entry_reference == key[1]),
        )
    )


def _bank_day(value):
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return day if day.isoformat() == value else None


def _candidate(row, transaction, first, last, anchor):
    """``(day distance, shown date, candidate)`` for a prefiltered credit that still matches, or ``None``."""
    fingerprint = _fingerprint(transaction)  # None unless booked, certain and well formed
    if fingerprint is None:
        return None
    payload = json.loads(transaction.payload_json)
    amount = canonical_money(payload["amount"])
    days = {field: _bank_day(payload.get(field)) for field in _BANK_DATE_FIELDS}
    inside = [day for day in days.values() if day is not None and first <= day <= last]
    if amount != canonical_money(row.net_amount) or not inside:
        return None
    shown = (days["booking_date"] or days["value_date"]).isoformat()
    candidate = {"account_id": transaction.account_id, "entry_reference": transaction.entry_reference,
                 "booking_date": shown, "amount": amount, "currency": payload["currency"],
                 "fingerprint": fingerprint}
    return min(abs((day - anchor).days) for day in inside), shown, candidate


def link_candidates(session, owner, payslip_id):
    """Up to ``MAX_LINK_CANDIDATES`` exact-net credits for the owner's confirmed payslip.

    Advisory only: nothing is linked here. The closest date to the anchor comes first, then the
    shown date, account and reference keep the order deterministic.
    """
    row = _linkable(session, owner, payslip_id)
    first, last, anchor = _link_window(row)
    ranked = [match for transaction in session.scalars(_candidate_rows(owner, row, first, last))
              if (match := _candidate(row, transaction, first, last, anchor)) is not None]
    ranked.sort(key=lambda match: (match[0], match[1], match[2]["account_id"], match[2]["entry_reference"]))
    return {"payslip_id": row.id, "version": row.version,
            "candidates": [candidate for _, _, candidate in ranked[:MAX_LINK_CANDIDATES]]}


def link_payslip(session, owner, payslip_id, *, expected_version, account_id, entry_reference, fingerprint, now):
    """Link the owner's confirmed, unlinked payslip to the credit the owner picked.

    The credit must still be a candidate under the same rules and its current fingerprint must equal
    the one the owner saw; otherwise the link is stale (409). The swap also re-checks the version.
    """
    row = _linkable(session, owner, payslip_id)
    if row.version != expected_version or row.linked_account_id is not None:
        raise PayslipError(CONFLICT, 409)
    first, last, anchor = _link_window(row)
    transaction = session.scalar(_candidate_rows(owner, row, first, last).where(
        Transaction.account_id == account_id, Transaction.entry_reference == entry_reference))
    match = None if transaction is None else _candidate(row, transaction, first, last, anchor)
    if match is None or match[2]["fingerprint"] != fingerprint:
        raise PayslipError(STALE_LINK, 409)
    before = _audit_payload(row, "link")
    try:
        swapped = session.execute(
            update(Payslip).where(*_version_match(owner, payslip_id, expected_version),
                                  Payslip.status == STATUS_CONFIRMED, Payslip.linked_account_id.is_(None))
            .values(linked_account_id=account_id, linked_entry_ref=entry_reference, linked_fingerprint=fingerprint,
                    version=expected_version + 1, updated_at=now)
            .execution_options(synchronize_session=False)
        )
    except IntegrityError:
        # The unique link index: another payslip took this credit between the check and the swap.
        raise PayslipError(STALE_LINK, 409) from None
    if swapped.rowcount != 1:
        _swap_failed(session, owner, payslip_id)
    _write_audit(session, owner, "link", before, _audit_payload(_owned(session, owner, payslip_id), "link"), now)
    return get_payslip(session, owner, payslip_id)


def unlink_payslip(session, owner, payslip_id, *, expected_version, now):
    """Clear the owner's payslip link. An unlinked payslip or a stale version is a conflict."""
    row = _owned(session, owner, payslip_id)
    if row.version != expected_version or row.linked_account_id is None:
        raise PayslipError(CONFLICT, 409)
    before = _audit_payload(row, "unlink")
    swapped = session.execute(
        update(Payslip).where(*_version_match(owner, payslip_id, expected_version),
                              Payslip.linked_account_id.is_not(None))
        .values(linked_account_id=None, linked_entry_ref=None, linked_fingerprint=None,
                version=expected_version + 1, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    if swapped.rowcount != 1:
        _swap_failed(session, owner, payslip_id)
    _write_audit(session, owner, "unlink", before, _audit_payload(_owned(session, owner, payslip_id), "unlink"),
                 now)
    return get_payslip(session, owner, payslip_id)
