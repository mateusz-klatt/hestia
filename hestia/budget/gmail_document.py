"""Extract labelled purchase documents from trusted senders' rendered PDFs."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import islice
import re

from .analytics_core import canonical_money
from .gmail_invoice import _normalized_invoice_lines, _parse_nip, _safe_field
from .gmail_respect import settlement_items
from .gmail_payment import (
    _AMOUNT, _REVIEW_AMOUNT, _REVIEW_CURRENCY, _following_values, _parse_amount, _parse_date,
    _RejectedPayment, _strip_emphasis, purchase_payment_scope,
)
from .gmail_worker import PDF_TRUNCATION_MARKER
from .receipt_parser import BUYER_PARTY_LABELS, MAX_TEXT_BYTES, ReceiptError


@dataclass(frozen=True, repr=False)
class ImportedDocument:
    issuer: str
    nip: str | None
    invoice_number: str | None
    amount: str
    currency: str
    issue_date: str | None
    due_date: str | None
    document_kind: str
    paid: bool
    receipt_number: str | None
    items: tuple[dict, ...] = field(default=(), compare=False)
    card_last4: str | None = field(default=None, compare=False)
    payment_method: str | None = field(default=None, compare=False)
    fx_fields: dict | None = field(default=None, compare=False)


_HARD_REJECT = re.compile(r"wyciąg|zestawienie operacji|statement of account|historia rachunku", re.I)
_CORRECTION_REJECT = re.compile(r"korekta|korygując|credit note", re.I)
_FOOTER_REJECT = re.compile(r"skierowanie|recepta|e-zwolnienie|wynik badania|newsletter", re.I)
_FOOTER_HEADING = re.compile(
    r"^\s*(?:skierowanie|e-?recepta|recepta|e-zwolnienie|wynik(?:i)?\s+badan\w*|newsletter)"
    r"(?:\s*(?:[:#-]|\bnr\.?\s*\S+))?\s*$", re.I,
)
_CONDITIONAL_LINE = re.compile(r"^\s*(?:if|jeśli|jesli|jeżeli|jezeli|w przypadku)\b", re.I)
_REJECT = re.compile(
    rf"{_HARD_REJECT.pattern}|{_FOOTER_REJECT.pattern}|{_CORRECTION_REJECT.pattern}", re.I,
)
_OUT_OF_SCOPE = re.compile(r"^\s*(?:bilet(?:y|u|ów)?|tickets?|booking|rezerwacja|rezerwacji)\b", re.I | re.M)
_DOCUMENT = re.compile(r"faktura|invoice|receipt|rachunek|paragon|\bbilling\s+number\b", re.I)
_REVIEW_DOCUMENT = re.compile(r"\bnr\.? faktury\b|" + _DOCUMENT.pattern, re.I)
_GENERIC_SELLER = re.compile(r"^(?:billing|(?:summary|invoice|receipt|statement|faktura|rachunek|paragon)\b)", re.I)
_BUYER_LABELS = rf"(?:{BUYER_PARTY_LABELS}|buyer|customer)(?:\s+nip)?|nip\s+(?:nabywcy|odbiorcy|klienta)"
_LABELS = {
    "invoice": r"faktura(?:\s+vat)?\s+nr\.?|(?:faktura\s+)?numer faktury|invoice number|billing number|invoice(?=\s*#)",
    "receipt": r"receipt number|receipt(?=\s*#)|paragon(?:\s+nr\.?)?",
    "issue": r"data wystawienia(?: faktury)?|data faktury|date of issue|date issued|document date|purchase date|transaction date|date(?=\s*:)|data zakupu",
    "paid_date": r"date paid",
    "due": r"termin płatności|date due|payment due on",
    "seller": r"sprzedawca|merchant(?=\s*:)|seller(?=\s*:)|from(?=\s*:|\s*$)",
    "issuer": r"faktura wystawiona przez",
    "buyer": _BUYER_LABELS,
    "nip": r"nip",
    "total0": r"do zapłaty razem|razem do zapłaty",
    "total1": r"kwota do zapłaty|do zapłaty|amount due|total due",
    "total2": r"suma brutto|suma(?=\s*:|\s+w\s+(?:PLN|EUR|USD|GBP)\b)|wartość brutto|kwota brutto|total amount|grand total|total",
    "total3": r"zapłacono|amount paid",
}


def _label_pattern(labels):
    alternatives = "|".join(f"(?P<{key}>{value})" for key, value in labels.items())
    return re.compile(rf"^\s*(?:{alternatives})(?!\w)\s*[:.]?\s*(?P<value>.*)$", re.I)


_LABEL = _label_pattern(_LABELS)
_COPY_WORD = re.compile(r"\(?(?:oryginał|duplikat|kopia|original|copy|duplicate)\)?", re.I)
_INVOICE_Z_DNIA = re.compile(r"\bz\s+dnia\b\s*:?", re.I)
_INCLUSIVE_VAT = re.compile(r"\b(?:z\s+vat|incl(?:uding)?\.?\s+vat)\b", re.I)
# These aliases apply only to worker-rendered review documents with no supplier template.
_REVIEW_LABELS = {
    **_LABELS,
    "invoice": (
        _LABELS["invoice"]
        + r"|nr\.? faktury|invoice no\.?|rachunek\s+nr\.?|numer\s+dokumentu|nr\.?\s+dokumentu"
        + r"|faktura(?:\s+vat)?(?=\s*(?::\s*|\s+)[A-Z./-]*[0-9][A-Z0-9./-]*"
        + r"(?:\s+\(?(?:oryginał|duplikat|kopia|original|copy|duplicate)\)?)?\s*$)"
    ),
    "issue": (
        r"data\s+wystawienia\s*(?:i|/)\s*sprzedaży|data\s+i\s+miejsce\s+wystawienia"
        + r"|data\s+dokumentu|wystawiono(?:\s+dnia)?|issue date|"
        + _LABELS["issue"]
    ),
    "due": _LABELS["due"] + r"|zapłacić do|due date",
    "seller": _LABELS["seller"] + r"|wystawca",
    "nip": r"nip(?:\s+(?:sprzedawcy|wystawcy))?",
    "total1": _LABELS["total1"] + r"|suma do zapłaty|łącznie do zapłaty|wartość do zapłaty|pozostało do zapłaty",
    "total2": (
        r"kwota\s+brutto\s*\(\s*z\s+vat\s*\)|brutto\s+z\s+vat"
        + r"|razem\s*(?:\(\s*)?(?:brutto|z\s+vat)(?:\s*\))?"
        + r"|total\s*(?:\(\s*incl(?:uding)?\.?\s+vat\s*\)|incl(?:uding)?\.?\s+vat)"
        + r"|łączna kwota|ogółem brutto|należność ogółem|"
        + _LABELS["total2"]
    ),
    "sale": r"data sprzedaży",
    "total_summary": r"razem",
}
_REVIEW_LABEL = _label_pattern(_REVIEW_LABELS)
_PARAGON = re.compile(r"^\s*paragon\b", re.I | re.M)
_RECEIPT_HEADING = re.compile(
    r"^[^\S\n]*+(?:(?:payment|sales)[^\S\n]++)?receipt[^\S\n]*+(?::[^\S\n]*+)?$", re.I | re.M,
)
_PAID = re.compile(r"zapłacono|amount paid|payment history|płatność kartą", re.I)
_EXCLUDED = re.compile(r"netto|\bnet\b|subtotal|excluding tax|podatek|\bvat\b", re.I)
_RECEIPT_NUMBER = re.compile(r"[0-9A-Z-]{4,64}\Z", re.ASCII)
_TABLE_OTHER = re.compile(r"^identyfikator płatności\s*+(?::\s*+)?$", re.I)
_KNOWN_HEADER = re.compile(r"^(?:identyfikator płatności|tax|vat id|nr vat|nip ue|netto|brutto|vat)\b", re.I)
_CURRENCY_LABEL = re.compile(r"^w\s++(PLN|EUR|USD|GBP)\b\s*+(?::\s*+)?(.*)$", re.I)
_SETTLEMENT = re.compile(r"\bfaktura rozliczeniowa\b", re.I)
_SETTLEMENT_NUMBER = re.compile(r"^nr\.\s*+(\S++)\s++z\s++dnia\s*+:\s*+(.*)$", re.I)
_LEADING_DATE = re.compile(r"^(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{1,2}([./-])[0-9]{1,2}\1[0-9]{4})(?![0-9./-])")
_CITY_PREFIX = re.compile(r"^[^\W\d_][^\d,;:]{0,40}$")
_DECIMAL_MONEY_NUMBER = (
    r"(?:[1-9][0-9]{0,2}(?: ++[0-9]{3})++[.,][0-9]{2}"
    r"|[1-9][0-9]{0,2}(?:,[0-9]{3})++\.[0-9]{2}"
    r"|[1-9][0-9]{0,2}(?:\.[0-9]{3})++,[0-9]{2}"
    r"|[0-9]++[.,][0-9]{2})"
)
_INLINE_TRIPLE = re.compile(
    rf"^\s*({_DECIMAL_MONEY_NUMBER})\s+({_DECIMAL_MONEY_NUMBER})\s+({_DECIMAL_MONEY_NUMBER})\s*({_REVIEW_CURRENCY})(?!\w|[.,][0-9])\s*$",
    re.I,
)
_SELLER_BUYER = re.compile(r"^sprzedawca\s*+:\s*+nabywca\s*+(?::\s*+)?$", re.I)
_INLINE_NIP = re.compile(r"\bNIP\s*:\s*((?:PL)?[0-9][0-9 -]{8,16}[0-9])", re.I)
_EU_VAT_LABEL = re.compile(r"^(?:(?:nip\s+ue|vat\s*id|nr\s+vat)\b|ue\s*:)", re.I)
_EU_VAT_VALUE = re.compile(
    r"^(?:AT|BE|BG|HR|CY|CZ|DK|EE|FI|FR|DE|EL|GR|HU|IE|IT|LV|LT|LU|MT|NL|PL|PT|RO|SK|SI|ES|SE|XI|CH|GB)"
    r"[\s-]*(?=[A-Z0-9 .-]*[0-9])[A-Z0-9 .-]+$", re.I | re.ASCII,
)
_SELLER_ADDRESS = re.compile(r"(?<!\s)\s++ul\.|,\s*+[0-9]{2}-[0-9]{3}\b", re.I)
_BUYER_INLINE = re.compile(rf"\b(?:{_BUYER_LABELS})\s*:", re.I)
_BUYER_PARTY_WORD = re.compile(rf"\b(?:{BUYER_PARTY_LABELS}|buyer|customer)\b", re.I)
_VAT_SUMMARY = re.compile(r"^(?:suma\s*+:|wartość brutto(?:\s*+:)?)\s*+$", re.I)
_VAT_COLUMN = re.compile(r"^(?:(?:wartość|kwota)\s++)?(netto|podatek(?:\s++vat)?|vat|brutto)\s*+(?::\s*+)?$", re.I)


def _parse_date_token(value: str, *, review_invoice: bool = False):
    match = _LEADING_DATE.match(value)
    return _parse_date(match.group() if match else value, allow_us=review_invoice)


def _city_date_candidates(value: str) -> Iterable[str]:
    city, sep, rest = value.partition(",")
    if sep and rest.strip() and _CITY_PREFIX.fullmatch(city.strip()):
        yield rest.strip()
    words = value.split()
    for split_at in range(1, min(len(words), 4)):
        prefix = " ".join(words[:split_at])
        if _CITY_PREFIX.fullmatch(prefix):
            yield " ".join(words[split_at:])


def _document_date(value: str, *, review_invoice: bool = False):
    parsed = _parse_date_token(value, review_invoice=review_invoice)
    if parsed is None and review_invoice:
        for candidate in _city_date_candidates(value):
            if (parsed := _parse_date_token(candidate, review_invoice=True)) is not None:
                break
    return parsed


def _review_rejected(lines: list[str], joined: str) -> tuple[bool, tuple[int, ...]]:
    """Return (hard_rejected, footer_line_indices) for review-mode document extraction."""
    if _HARD_REJECT.search(joined):
        return True, ()
    if any(_CORRECTION_REJECT.search(line) and not _CONDITIONAL_LINE.match(line) for line in lines if line):
        return True, ()
    if any(_FOOTER_HEADING.match(line) for line in lines if line):
        return True, ()
    return False, tuple(index for index, line in enumerate(lines) if _FOOTER_REJECT.search(line))


def _is_excluded_total(line: str, value: str, *, review_invoice: bool) -> bool:
    if review_invoice:
        line = _INCLUSIVE_VAT.sub("", line)
        value = _INCLUSIVE_VAT.sub("", value)
    return bool(_EXCLUDED.search(line) or _EXCLUDED.search(value))


def _strip_copy_suffix(value: str) -> str:
    parts = value.rsplit(None, 1)
    if len(parts) == 2 and _COPY_WORD.fullmatch(parts[1]):
        return parts[0]
    return value


def _clean_review_invoice(value: str, fields: dict[str, list[str]]) -> str:
    cleaned = _strip_copy_suffix(value.strip())
    if (z_dnia := _INVOICE_Z_DNIA.search(cleaned)) and z_dnia.start() > 0 and cleaned[z_dnia.start() - 1].isspace():
        date_part = cleaned[z_dnia.end():].strip()
        if _document_date(date_part, review_invoice=True) is not None:
            fields.setdefault("issue", []).append(date_part)
        cleaned = _strip_copy_suffix(cleaned[:z_dnia.start()].strip())
    return cleaned


def _inline_summary_total(value: str) -> str | None:
    """Select the gross column of an inline net + VAT = gross triple after Razem."""
    matches = list(_REVIEW_AMOUNT.finditer(value))
    if len(matches) == 3:
        spans = [(0, matches[0].start()), (matches[0].end(), matches[1].start()),
                 (matches[1].end(), matches[2].start()), (matches[2].end(), len(value))]
        if all(not value[start:end].strip() for start, end in spans):
            try:
                (net, net_cur), (vat, vat_cur), (gross, gross_cur) = (
                    _parse_amount(match.group(0), allow_ascii_zl=True) for match in matches
                )
            except _RejectedPayment:
                return None
            if net_cur == vat_cur == gross_cur and net + vat == gross:
                return matches[2].group(0)
    elif triple := _INLINE_TRIPLE.fullmatch(value):
        net_raw, vat_raw, gross_raw, currency = triple.groups()
        (net, _), (vat, _), (gross, _) = (
            _parse_amount(f"{raw} {currency}", allow_ascii_zl=True) for raw in (net_raw, vat_raw, gross_raw)
        )
        if net + vat == gross:
            return f"{gross_raw} {currency}"
    return None


def _table_fields(lines: list[str], fields: dict[str, list[str]], label: re.Pattern[str] = _LABEL) -> set[int]:
    """Read the invoice/date columns only when a complete header precedes them."""
    nonempty = [(index, line) for index, line in enumerate(lines) if line]
    headers = set()
    for index, (line_index, line) in enumerate(nonempty):
        first = label.fullmatch(line)
        if not first or first.group("invoice") is None or first.group("value"):
            continue
        following = nonempty[index + 1:]
        if not following:
            continue
        second = label.fullmatch(following[0][1])
        if not second or second.group("value"):
            continue
        date_key = "issue" if second.group("issue") else "sale"
        if date_key == "sale" and not second.groupdict().get("sale"):
            continue
        values = following[1:]
        if values and _TABLE_OTHER.fullmatch(values[0][1]):
            values = values[1:]
        if len(values) < 2 or any(value == PDF_TRUNCATION_MARKER or label.match(value) or _KNOWN_HEADER.match(value)
                                  or _VAT_COLUMN.fullmatch(value) for _, value in values[:2]):
            continue
        fields.setdefault("invoice", []).append(values[0][1])
        fields.setdefault(date_key, []).append(values[1][1])
        headers.update((line_index, following[0][0]))
    return headers


def _amount_run(values: Iterable[str], *, amount_only: bool = False, allow_ascii_zl: bool = False) -> list[str]:
    pattern = _REVIEW_AMOUNT if allow_ascii_zl else _AMOUNT
    candidates = []
    for value in values:
        if _EXCLUDED.search(value) or (amount_only and not pattern.fullmatch(_strip_emphasis(value))):
            break
        try:
            parsed = _parse_amount(value, allow_ascii_zl=allow_ascii_zl)
        except _RejectedPayment:
            break
        if parsed is None:
            break
        candidates.append(value)
    return candidates


def _summary_total(values: Iterable[str]) -> str | None:
    """Accept one unambiguous total or a verified net + VAT = gross triple after standalone Razem."""
    items = list(islice(values, 4))
    amounts = _amount_run(items, amount_only=True, allow_ascii_zl=True)
    if len(amounts) < len(items) and items[len(amounts)] == PDF_TRUNCATION_MARKER:
        return None
    if len(amounts) == 1:
        return amounts[0]
    if len(amounts) == 3:
        (net, net_cur), (vat, vat_cur), (gross, gross_cur) = (
            _parse_amount(amount, allow_ascii_zl=True) for amount in amounts
        )
        if net_cur == vat_cur == gross_cur and net + vat == gross:
            return amounts[2]
    return None


def _trim_seller(value: str, buyer_inline: re.Pattern[str],
                 buyer_party: re.Pattern[str]) -> tuple[str, str | None, bool]:
    """Return (seller, inline_nip, saw_buyer), stopping before any buyer boundary."""
    buyer = buyer_inline.search(value)
    if (inline_nip := _INLINE_NIP.search(value)) and (
        party := buyer_party.search(value, 0, inline_nip.start())
    ):
        if buyer is None or party.start() < buyer.start():
            buyer = party
    saw_buyer = buyer is not None
    if buyer:
        value = value[:buyer.start()]
    nip = _INLINE_NIP.search(value)
    value = re.split(r"\bNIP\s*:", value, maxsplit=1, flags=re.I)[0]
    return _SELLER_ADDRESS.split(value, maxsplit=1)[0].strip(), nip[1] if nip else None, saw_buyer


def _vat_totals(lines: list[str], *, allow_ascii_zl: bool = False) -> tuple[dict[int, str], set[int]]:
    """Select the gross column of a vertical VAT summary, never its net column."""
    nonempty = [(index, line) for index, line in enumerate(lines) if line]
    totals, headers = {}, set()
    for offset, (index, line) in enumerate(nonempty):
        if not _VAT_SUMMARY.fullmatch(line):
            continue
        following = nonempty[offset + 1:]
        columns = []
        while following and (column := _VAT_COLUMN.fullmatch(following[0][1])):
            columns.append((following.pop(0)[0], column[1].casefold()))
        if columns:
            headers.update(column_index for column_index, _ in columns)
            gross = [position for position, (_, name) in enumerate(columns) if name == "brutto"]
            if len(gross) != 1 or not any(name == "netto" for _, name in columns) or len(following) < len(columns):
                continue
            candidates = [value for _, value in following[:len(columns)]]
            if PDF_TRUNCATION_MARKER in candidates:
                continue
            selected = gross[0]
        else:
            candidates = _amount_run((value for _, value in following), allow_ascii_zl=allow_ascii_zl)
            if len(candidates) < 2:
                continue
            selected = len(candidates) - 1
        totals[index] = candidates[selected]
    return totals, headers


def extract_document(text: str, *, merchant: str, allow_unnumbered_receipt: bool = False,
                     pdf: bool = False, review_invoice: bool = False,
                     stage_out: list[str] | None = None) -> ImportedDocument | None:
    """Return a document only if the labelled values are safe and unambiguous."""
    def fail(stage: str) -> None:
        if stage_out is not None:
            stage_out.append(stage)
        return None

    if not isinstance(text, str) or len(text) > MAX_TEXT_BYTES:
        return fail("heading")
    try:
        if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
            return fail("heading")
        lines = _normalized_invoice_lines(text)
    except (ReceiptError, UnicodeEncodeError):
        return fail("heading")
    joined = "\n".join(lines)
    if review_invoice:
        hard_rejected, footer_lines = _review_rejected(lines, joined)
        if hard_rejected or _OUT_OF_SCOPE.search(joined):
            return fail("rejected")
        if not _REVIEW_DOCUMENT.search(joined):
            return fail("heading")
    else:
        footer_lines = ()
        if _REJECT.search(joined) or _OUT_OF_SCOPE.search(joined):
            return fail("rejected")
        if not _DOCUMENT.search(joined):
            return fail("heading")
    labels = _REVIEW_LABELS if review_invoice else _LABELS
    label = _REVIEW_LABEL if review_invoice else _LABEL
    fields: dict[str, list[str]] = {}
    table_headers = _table_fields(lines, fields, label)
    last_field_index = max(table_headers, default=-1)
    vat_totals, vat_headers = _vat_totals(lines, allow_ascii_zl=review_invoice)
    seller_block = False
    buyer_seen = False
    following_values = _following_values(lines)
    explicit_seller = any(
        (match := label.match(line)) is not None
        and (match.group("seller") or "").casefold() in ("sprzedawca", "wystawca")
        for line in lines
    )
    previous = ""
    for index, (line, following) in enumerate(zip(lines, following_values)):
        if line == PDF_TRUNCATION_MARKER:
            seller_block = False
            previous = ""
            continue
        prior = previous
        if line:
            previous = line
        if index in table_headers or index in vat_headers:
            continue
        if _SETTLEMENT.search(prior) and (settlement := _SETTLEMENT_NUMBER.fullmatch(line)):
            fields.setdefault("invoice", []).append(settlement[1])
            fields.setdefault("issue", []).append(settlement[2])
            last_field_index = max(last_field_index, index)
            continue
        if _SELLER_BUYER.fullmatch(line):
            seller_block = False
            buyer_seen = True
            if not following or label.match(following):
                return fail("seller")
            fields.setdefault("seller", []).append(following)
            last_field_index = max(last_field_index, index)
            seller_index = next(i for i in range(index + 1, len(lines)) if lines[i])
            for nip_index in range(seller_index + 1, len(lines)):
                nip_line = lines[nip_index]
                if not nip_line or _EU_VAT_LABEL.match(nip_line) or _EU_VAT_VALUE.fullmatch(nip_line):
                    continue
                nip_label = label.match(nip_line)
                if not nip_label or nip_label.group("nip") is None:
                    break
                value = nip_label.group("value") or following_values[nip_index]
                if _parse_nip(value) is None and (_EU_VAT_LABEL.match(value) or _EU_VAT_VALUE.fullmatch(value)):
                    continue
                fields.setdefault("nip", []).append(value)
                break
            continue
        if _EU_VAT_LABEL.match(line):
            continue
        match = label.match(line)
        if match is None:
            continue
        key = next(key for key in labels if match.group(key) is not None)
        if key == "receipt" and match.group("receipt").casefold().startswith("paragon"):
            if match.group("receipt").casefold() == "paragon" and not match.group("value"):
                continue
            if not any(char.isdecimal() for char in match.group("value")):
                continue
            key = "paragon"
        if key == "buyer":
            seller_block = False
            buyer_seen = True
            continue
        if key == "issuer" and (explicit_seller or buyer_seen):
            seller_block = False
            continue
        if key == "seller" and match.group("seller").casefold() == "from" and buyer_seen:
            continue
        if key in ("seller", "issuer"):
            seller_block = True
        if key == "nip" and not seller_block and " " not in match.group("nip"):
            continue
        value = match.group("value")
        if key == "total_summary":
            if not value:
                value = _summary_total(filter(None, islice(lines, index + 1, None)))
                if not value:
                    continue
            elif (inline := _inline_summary_total(value)) is not None:
                value = inline
        if not value and index not in vat_totals and (
            not following or label.match(following) or _KNOWN_HEADER.match(following)
            or _VAT_COLUMN.fullmatch(following)
        ):
            continue
        value = (vat_totals.get(index) or value or following).strip()
        if key == "invoice" and review_invoice:
            value = _clean_review_invoice(value, fields)
        if key == "seller":
            # A buyer label on the same line terminates the seller block.
            value, inline_nip, saw_buyer = _trim_seller(value, _BUYER_INLINE, _BUYER_PARTY_WORD)
            if saw_buyer:
                seller_block = False
                buyer_seen = True
            if inline_nip:
                fields.setdefault("nip", []).append(inline_nip)
        if key.startswith("total") and _is_excluded_total(line, value, review_invoice=review_invoice):
            continue
        if key.startswith("total") and (currency := _CURRENCY_LABEL.fullmatch(value)):
            value = f"{currency[1]} {currency[2] or following}"
        fields.setdefault(key, []).append(value)
        last_field_index = max(last_field_index, index)

    def one_number(key):
        values = [value.removeprefix("#").strip() for value in fields.get(key, [])]
        if not values:
            return None
        if any(not any(char.isdecimal() for char in value) for value in values):
            return None
        if key == "receipt":
            if any(not _RECEIPT_NUMBER.fullmatch(value) for value in values):
                return None
        elif any(not 1 <= len(value) <= 64 or not value.isprintable()
                 or label.match(value) or _safe_field(value) is None for value in values):
            return None
        return values[0] if len(set(values)) == 1 else None

    number = one_number("invoice")
    receipt_number = one_number("receipt")
    paragon_number = one_number("paragon")
    if footer_lines and (number is None or min(footer_lines) <= last_field_index):
        return fail("rejected")
    if ((fields.get("invoice") and number is None) or (fields.get("receipt") and receipt_number is None)
            or (fields.get("paragon") and paragon_number is None)
            or (receipt_number and paragon_number and receipt_number != paragon_number)):
        return fail("number")
    receipt_number = receipt_number or paragon_number
    number = number or receipt_number
    kind = "receipt" if receipt_number or _RECEIPT_HEADING.search(joined) or (
        not fields.get("invoice") and _PARAGON.search(joined)) else "invoice"
    if number is None and (kind != "receipt" or not allow_unnumbered_receipt):
        return fail("number")
    dates = {}
    if "issue" not in fields and "sale" in fields:
        fields["issue"] = fields["sale"]
    for key in ("issue", "due", "paid_date"):
        values = fields.get(key, [])
        parsed = {_document_date(value, review_invoice=review_invoice) for value in values}
        if values and (None in parsed or len(parsed) != 1):
            return fail("date")
        dates[key] = next(iter(parsed)).isoformat() if parsed else None
    if dates["issue"] is None and kind == "receipt":
        dates["issue"] = dates["paid_date"]
    if dates["issue"] is None:
        return fail("date")
    total = None
    zero_due = False
    for key in ("total0", "total1", "total2", "total_summary", "total3"):
        if key == "total1" and "total0" in fields:
            continue
        values = fields.get(key, [])
        if values:
            try:
                parsed = {
                    _parse_amount(
                        value, labelled=True, allow_ascii_zl=review_invoice,
                        allow_parenthesized_trailing=review_invoice,
                    )
                    for value in values
                }
            except _RejectedPayment:
                return fail("total")
            if None in parsed or len(parsed) != 1:
                return fail("total")
            total = parsed.pop()
            if total[0] == 0 and key in ("total0", "total1"):
                zero_due = True
                total = None
                continue
            if not Decimal(0) < total[0] <= Decimal("1000000"):
                return fail("total")
            break
    if total is None:
        return fail("total")
    sellers = fields.get("seller", []) or fields.get("issuer", [])
    if len(set(sellers)) > 1:
        return fail("seller")
    seller = sellers[0] if sellers else merchant
    # Stripe documents often have a seller heading before their labelled fields.
    if not sellers and re.search(r"invoice number|receipt number|billing number", joined, re.I):
        first = next((line for line in lines if line), "")
        if first and not _GENERIC_SELLER.match(first) and not _DOCUMENT.search(first) and not label.match(first):
            safe_first = _safe_field(first) if len(first) <= 128 else None
            if safe_first:
                seller = safe_first
    seller = _safe_field(seller.strip()) if isinstance(seller, str) else None
    if not seller or len(seller) > 128:
        return fail("seller")
    nips = set()
    for value in fields.get("nip", []):
        parsed = _parse_nip(value)
        if parsed is None and (_EU_VAT_LABEL.match(value) or _EU_VAT_VALUE.fullmatch(value)):
            continue
        nips.add(parsed)
    nip = next(iter(nips)) if len(nips) == 1 and None not in nips else None
    paid = bool(receipt_number or zero_due or dates["paid_date"] or _PAID.search(joined))
    amount = canonical_money(str(total[0]))
    items = settlement_items(lines, seller, number, amount) if pdf and kind == "invoice" and total[1] == "PLN" else ()
    last4, payment_method = purchase_payment_scope(text.splitlines())
    return ImportedDocument(seller, nip, number, amount, total[1], dates["issue"], dates["due"],
                            kind, paid, receipt_number, items, last4, payment_method)
