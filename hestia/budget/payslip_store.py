"""Owner-only payslip persistence (issue #372).

Every accessor takes the owner and filters by it, so one user can never read,
list or delete another user's payslip. Only allowlisted headline figures and
coded component totals are stored: no employee identifiers, raw text or PDF
bytes. Every stored free-text string passes ``_payslip_safe``, which fails
closed instead of redacting.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
import unicodedata
import uuid

from sqlalchemy import delete, select

from ..db import (PAYSLIP_COMPONENT_CODES, PAYSLIP_MAX_YEAR, PAYSLIP_MIN_YEAR, BudgetPayslip as Payslip,
                  BudgetPayslipComponent as Component)
from .gmail_invoice import _safe_field
from .receipt_parser import DRAFT_TTL_SECONDS, ReceiptError, valid_nip

INVALID_REQUEST = "budget_payslip_invalid_request"
SENSITIVE_FIELD = "budget_payslip_sensitive_field"
NOT_FOUND = "budget_payslip_not_found"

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


class PayslipError(ValueError):
    """A fixed diagnostic code. The message never carries input text."""

    CODES = frozenset({INVALID_REQUEST, SENSITIVE_FIELD, NOT_FOUND})

    def __init__(self, code=INVALID_REQUEST, status=400):
        self.code = code if code in self.CODES else INVALID_REQUEST
        self.status = status if type(status) is int and status in (400, 404) else 400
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
    if _longest_digit_run(value) > MAX_DIGIT_RUN:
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


def _summary(row):
    result = {name: getattr(row, name) for name in ("id", "status", "source_kind", "currency", *_FIELDS)}
    result.update(linked=row.linked_account_id is not None, version=row.version,
                  created_at=row.created_at, updated_at=row.updated_at)
    return result


def create_payslip(session, owner, *, source_kind, now, fields=None, components=None, status=STATUS_DRAFT):
    """Validate and insert one payslip for ``owner``. Returns its detail dict."""
    if source_kind not in SOURCE_KINDS or status not in STATUSES:
        raise PayslipError()
    values = _clean_fields({} if fields is None else fields)
    _reject_owner_name(values.get(EMPLOYER_NAME), owner)
    parts = _clean_components({} if components is None else components)
    if status == STATUS_CONFIRMED and any(values.get(name) is None for name in _CONFIRMED_REQUIRED):
        raise PayslipError()
    row = Payslip(
        id=str(uuid.uuid4()), owner=owner, status=status, source_kind=source_kind, currency=CURRENCY,
        draft_expires_at=now + DRAFT_TTL_SECONDS if status == STATUS_DRAFT else None,
        version=1, created_at=now, updated_at=now, **values,
    )
    session.add(row)
    session.flush()
    session.add_all(Component(payslip_id=row.id, owner=owner, code=code, amount=amount)
                    for code, amount in parts.items())
    session.flush()
    return get_payslip(session, owner, row.id)


def get_payslip(session, owner, payslip_id):
    """The owner's payslip with its components, or ``None`` (also for another owner's id)."""
    row = session.scalar(select(Payslip).where(Payslip.id == payslip_id, Payslip.owner == owner))
    if row is None:
        return None
    order = {code: index for index, code in enumerate(PAYSLIP_COMPONENT_CODES)}
    parts = session.scalars(select(Component).where(Component.payslip_id == row.id, Component.owner == owner)).all()
    result = _summary(row)
    result["components"] = [{"code": part.code, "amount": part.amount}
                            for part in sorted(parts, key=lambda part: order[part.code])]
    return result


def list_payslips(session, owner, *, limit=MAX_PAGE):
    """The owner's payslips, newest pay period first, without components."""
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE:
        raise PayslipError()
    rows = session.scalars(
        select(Payslip).where(Payslip.owner == owner)
        .order_by(Payslip.pay_period.desc().nulls_last(), Payslip.id).limit(limit)
    ).all()
    return [_summary(row) for row in rows]


def delete_payslip(session, owner, payslip_id):
    """Delete the owner's payslip; its components cascade. Another owner's id is not found."""
    deleted = session.execute(delete(Payslip).where(Payslip.id == payslip_id, Payslip.owner == owner))
    if deleted.rowcount != 1:
        raise PayslipError(NOT_FOUND, 404)
