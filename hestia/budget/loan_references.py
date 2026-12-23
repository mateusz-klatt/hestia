"""Extract masked references from recurring bank labels for mortgage schedule links."""
from __future__ import annotations

import hashlib
import hmac
import re
import unicodedata

MAX_MATCH_REFERENCES = 16
_ALNUM = r"[^\W_]"
_TOKEN = rf"(?:[0-9]{{2,}}(?:[ \u00a0][0-9]{{4}})+|{_ALNUM}+(?:[./-]{_ALNUM}+)*)"
_REFERENCES = re.compile(
    rf"\b(?:NR|NUMER|REF(?:ERENCJA|ERENCE)?|NO)[.:#\s]+(?P<numbered>{_TOKEN})(?!\w)"
    rf"|(?<!\w)(?P<token>{_TOKEN})(?!\w)", re.IGNORECASE,
)
# Some banks write a word straight after the number: "0123456789SKŁADKA".
_NUMBER_AND_WORD = re.compile(r"([0-9]{6,})([^\W\d_]{4,})")
_NON_ALNUM = re.compile(r"[^A-Z0-9]")
_TWO_DIGITS = re.compile(r"[0-9][A-Z]*[0-9]")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}|[0-9]{1,4}([./-])[0-9]{1,2}\1[0-9]{1,4}")
_BANK_INSTALMENT = re.compile(r"\b(?:RATA|SPLATA)\s+(?:KREDYTU|POZYCZKI)\b")
_EN_REPAYMENT = re.compile(
    r"\b(?:MORTGAGE|LOAN)\s+(?:REPAYMENT|INSTAL+MENT|PAYMENT)S?\b"
    r"|\b(?:REPAYMENT|INSTAL+MENT|PAYMENT)S?\s+(?:OF\s+)?(?:MORTGAGE|LOAN)\b"
)
_FEE = re.compile(
    r"\b(?:FEES?|CHARGES?|COMMISSIONS?|SERVICING|PROWIZJ[A-Z]*"
    r"|OPLAT[A-Z]*\s+(?:ZA\s+OBSLUGE|MANIPULACYJN[A-Z]*|KREDYTOW[A-Z]*|BANKOW[A-Z]*))\b"
)
_REPAYMENT_TERM = r"\b(?:REPAYMENTS?|INSTAL+MENTS?|PAYMENTS?|RATA|SPLATA)\b"
_JOINER = r"(?:\b(?:AND|WITH|PLUS|INCL(?:UDING)?|ORAZ)\b|\s+(?:I|Z)\s+|[+&])"
_COMBINED_REPAYMENT_FEE = re.compile(
    rf"(?:{_REPAYMENT_TERM}|\b(?:MORTGAGE|LOAN)\b)[^/\n]{{0,40}}{_JOINER}[^/\n]{{0,40}}{_FEE.pattern}"
    rf"|{_FEE.pattern}[^/\n]{{0,40}}{_JOINER}[^/\n]{{0,40}}{_REPAYMENT_TERM}"
)
# Banks also list the commission as one part of an instalment, often on a line of its own. Such a debit isn't a fee
# when a Polish title starts with the instalment ("SPLATA KREDYTU 123 PROWIZJA 10,00") or the loan ("KREDYT 123
# PROWIZJA 10,00"), when it lists the principal, or when the fee is zero. "KREDYT 123 PROWIZJA ZA ..." says what the
# bank charges for, so it stays a fee.
_FEE_AS_PART = re.compile(
    rf"\b(?:RAT[AY]|SPLAT[AY])\b[\s\S]{{0,160}}{_FEE.pattern}"
    r"|\b(?:KREDYT[A-Z]*|POZYCZK[A-Z]*|LEASING[A-Z]*)\b[\s\S]{0,160}"
    r"\b(?:PROWIZJ[A-Z]*|OPLAT[A-Z]*\s+(?:MANIPULACYJN[A-Z]*|KREDYTOW[A-Z]*|BANKOW[A-Z]*))\b(?!\s+(?:ZA|OD)\b)"
    r"|\b(?:KAPITAL[A-Z]*|PRINCIPAL)\b"
    rf"|{_FEE.pattern}\W*(?:(?:PLN|EUR|GBP|USD|CHF)\W*)?0+(?:[.,]0+)?(?![.,]?[0-9])"
)
_INSURANCE = r"\b(?:U?BEZP(?:IECZENI[A-Z]*)?|INSURANCE)\b"
_LOAN_INSURANCE_TERM = rf"(?:{_INSURANCE}|\bPOLIC(?:Y|IES)\b)"
_LOAN = r"\b(?:KREDYT[A-Z]*|POZYCZK[A-Z]*|LOAN|MORTGAGE)\b"
_BANK_LOAN_INSURANCE = re.compile(
    rf"{_LOAN_INSURANCE_TERM}.{{0,24}}{_LOAN}|{_LOAN}.{{0,24}}{_LOAN_INSURANCE_TERM}"
)
_OTHER_INSURANCE = re.compile(rf"{_INSURANCE}|\b(?:POLIS[A-Z]*|SKLADK[A-Z]*|POLICY)\b")
_LOAN_SCHEDULE = re.compile(rf"{_LOAN}|\bLEASING[A-Z]*\b|{_OTHER_INSURANCE.pattern}|{_REPAYMENT_TERM}")
_LOAN_KEYWORDS = re.compile(r"\b(?:RATA\s+KREDYTU|KREDYT|POZYCZKA|LEASING)\b")
_KEY_DOMAIN = b"hestia/budget/loan-reference/key/v1\0"
_PAYLOAD_PREFIX = b"hestia/budget/loan-reference/v1\n"
_DIGEST = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)


class LoanReferenceKeyError(ValueError):
    """A reference digest cannot be keyed: the owner, secret or legacy digest is missing or malformed."""


def normalized_loan_label(label: str) -> str:
    decomposed = unicodedata.normalize("NFKD", label.upper().replace("Ł", "L"))
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def is_fee_debit(normalized: str) -> bool:
    return (bool(_FEE.search(normalized)) and not _COMBINED_REPAYMENT_FEE.search(normalized)
            and not _FEE_AS_PART.search(normalized))


def schedule_label_kind(normalized: str) -> str | None:
    """What the owner's schedule label names: a fee of its own, a loan (or its insurance), or neither."""
    if is_fee_debit(normalized):
        return "fee"
    return "loan" if _LOAN_SCHEDULE.search(normalized) else None


def bank_loan_debit_kind(normalized: str) -> str | None:
    if is_fee_debit(normalized):
        return None
    if _BANK_LOAN_INSURANCE.search(normalized):
        return "insurance"
    if _BANK_INSTALMENT.search(normalized) or _EN_REPAYMENT.search(normalized):
        return "instalment"
    return None


def loan_debit_kind(normalized: str) -> str | None:
    if is_fee_debit(normalized):
        return "fee"
    bank_kind = bank_loan_debit_kind(normalized)
    if bank_kind is not None:
        return bank_kind
    if _OTHER_INSURANCE.search(normalized):
        return "other_insurance"
    if _LOAN_KEYWORDS.search(normalized):
        return "instalment"
    return None


def _reference_tokens(label):
    for match in _REFERENCES.finditer(label):
        kind = match.lastgroup
        token = match.group(kind)
        normalized = _NON_ALNUM.sub("", normalized_loan_label(token))
        if len(normalized) < 5 or _DATE.fullmatch(token):
            continue
        if kind == "token" and (len(normalized) < 6 or not _TWO_DIGITS.search(normalized)):
            continue
        yield match.span(kind), normalized


def _legacy_hash(normalized):
    return hashlib.sha256(normalized.encode("ascii")).hexdigest()


def keyed_reference_hash(legacy_digest: str, *, owner: str, secret: bytes) -> str:
    """Owner-keyed HMAC over the unsalted SHA-256 reference digest that schedules stored before #373.

    Keying the legacy digest, not the raw reference, lets stored values convert without the
    reference numbers, which were never stored. The result stays 64 lowercase hex characters.
    """
    if not isinstance(owner, str) or not owner:
        raise LoanReferenceKeyError()
    if not isinstance(secret, bytes) or not secret:
        raise LoanReferenceKeyError()
    if not isinstance(legacy_digest, str) or _DIGEST.fullmatch(legacy_digest) is None:
        raise LoanReferenceKeyError()
    key = hashlib.sha256(_KEY_DOMAIN + secret).digest()
    encoded = owner.encode("utf-8")
    payload = len(encoded).to_bytes(4, "big") + encoded + legacy_digest.encode("ascii")
    return hmac.new(key, _PAYLOAD_PREFIX + payload, hashlib.sha256).hexdigest()


def convert_legacy_references(references, *, owner: str, secret: bytes) -> list[dict[str, str]]:
    """Key stored legacy ``{hash, last4}`` references, sorted by the new hash like a save."""
    converted = [{"hash": keyed_reference_hash(item["hash"], owner=owner, secret=secret), "last4": item["last4"]}
                 for item in references]
    return sorted(converted, key=lambda item: item["hash"])


def _hash(normalized, owner, secret):
    return keyed_reference_hash(_legacy_hash(normalized), owner=owner, secret=secret)


def extract_reference_hashes(label: str, *, owner: str, secret: bytes) -> set[str]:
    return {_hash(normalized, owner, secret) for _, normalized in _reference_tokens(label)}


def _mask(label, tokens):
    start = 0
    parts = []
    for (begin, end), normalized in tokens:
        glued = _NUMBER_AND_WORD.fullmatch(label, begin, end)
        shown = f"{glued[1][-4:]} {glued[2]}" if glued else normalized[-4:]
        parts.extend((label[start:begin], "••••", shown))
        start = end
    parts.append(label[start:])
    return "".join(parts)


def mask_loan_references(label: str) -> str:
    return _mask(label, _reference_tokens(label))


def loan_reference_candidates(label: str, *, owner: str, secret: bytes) -> list[dict[str, str]]:
    tokens = list(_reference_tokens(label))
    masked = _mask(label, tokens)
    return [{"hash": _hash(normalized, owner, secret), "last4": normalized[-4:], "label": masked}
            for _, normalized in tokens]
