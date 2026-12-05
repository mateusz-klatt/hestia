"""Pure payslip text parser (issue #372).

``parse_payslip_text`` reads the rendered text of one Polish or English
payslip and returns only the headline figures and employee-side component
totals that ``payslip_store`` accepts, already in its exact formats. It has no
I/O, no logging and no regular expressions.

Extraction is label-driven: a line is used only when it starts with a known
label, with the value on the same line or on the next non-empty line. Every
other line is dropped. The employer name is the only free-text output; it is
read only after an employer label and must pass the store's ``_payslip_safe``
guard. Lines after an employee label are never read until another field label
appears, so the employee's name, national ID, address, employee number and
bank account cannot become output.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from types import MappingProxyType
import unicodedata

from . import payslip_store as store
from .receipt_parser import valid_nip

MAX_TEXT_BYTES = 64 * 1024
MAX_TEXT_LINES = 2000
MAX_LINE_CHARS = 512
MAX_AMOUNT = Decimal("1000000.00")
_MAX_INTEGER_DIGITS = 9
_EMPLOYER_BLOCK_LINES = 4
_COLUMN_GAP = "   "

TEXT_INVALID = "budget_payslip_text_invalid"
TEXT_TOO_LARGE = "budget_payslip_text_too_large"
NOT_A_PAYSLIP = "budget_payslip_not_a_payslip"
UNSUPPORTED_DOCUMENT = "budget_payslip_unsupported_document"
AMBIGUOUS = "budget_payslip_ambiguous"
MULTI_PERIOD = "budget_payslip_multi_period"
UNSUPPORTED_CURRENCY = "budget_payslip_unsupported_currency"
AMOUNT_OUT_OF_RANGE = "budget_payslip_amount_out_of_range"
NO_TOTALS = "budget_payslip_no_totals"

FLAG_EMPLOYER_NAME_REJECTED = "employer_name_rejected"
FLAG_SOCIAL_PARTS_MISMATCH = "social_parts_mismatch"
FLAG_NET_MISMATCH = "net_mismatch"


class PayslipParseError(ValueError):
    """A fixed diagnostic code. The message never carries input text."""

    CODES = frozenset({TEXT_INVALID, TEXT_TOO_LARGE, NOT_A_PAYSLIP, UNSUPPORTED_DOCUMENT, AMBIGUOUS,
                       MULTI_PERIOD, UNSUPPORTED_CURRENCY, AMOUNT_OUT_OF_RANGE, NO_TOTALS})

    def __init__(self, code=TEXT_INVALID):
        self.code = code if code in self.CODES else TEXT_INVALID
        super().__init__(self.code)


@dataclass(frozen=True)
class ParsedPayslip:
    """Store-ready values. ``fields`` has every store field (``None`` when not found)."""

    fields: MappingProxyType
    components: MappingProxyType
    missing: tuple
    flags: tuple


# Label kinds.
_EMPLOYER = "employer"
_EMPLOYEE = "employee"
_NIP = "nip"
_MONEY = "money"
_SOCIAL_TOTAL = "social_total"
_SOCIAL_PART = "social_part"
_COMPONENT = "component"
_PERIOD = "period"
_PAY_DATE = "pay_date"
_CURRENCY = "currency"
_IGNORE = "ignore"


@dataclass(frozen=True)
class _Spec:
    kind: str
    key: str = ""
    priority: int = 0
    slot: str = ""


_LABEL_GROUPS = (
    (_Spec(_EMPLOYER), ("pracodawca", "dane pracodawcy", "platnik", "platnik skladek", "employer",
                        "employer details", "company")),
    (_Spec(_EMPLOYEE), ("pracownik", "dane pracownika", "imie i nazwisko", "nazwisko i imie", "employee",
                        "employee details", "employee name", "name")),
    (_Spec(_NIP), ("nip", "nip pracodawcy", "employer nip", "tax id", "vat id")),
    (_Spec(_MONEY, "gross_amount", 2), ("razem brutto", "brutto razem", "wynagrodzenie brutto razem",
                                        "total gross", "gross total", "total gross pay")),
    (_Spec(_MONEY, "gross_amount", 1), ("wynagrodzenie brutto", "brutto", "gross pay", "gross salary", "gross")),
    (_Spec(_MONEY, "net_amount", 2), ("do wyplaty", "kwota do wyplaty", "netto do wyplaty", "razem do wyplaty",
                                      "net pay", "amount payable", "take home pay", "net to pay")),
    (_Spec(_MONEY, "net_amount", 1), ("netto", "wynagrodzenie netto", "net", "net salary")),
    (_Spec(_MONEY, "pit_advance", 1), ("zaliczka na podatek", "zaliczka na podatek dochodowy", "zaliczka pit",
                                       "podatek", "podatek dochodowy", "income tax advance", "income tax",
                                       "tax advance", "pit advance")),
    (_Spec(_MONEY, "health", 1), ("skladka zdrowotna", "ubezpieczenie zdrowotne", "skladka na ubezpieczenie zdrowotne",
                                  "health insurance", "health contribution")),
    (_Spec(_SOCIAL_TOTAL), ("skladki zus", "skladki zus pracownika", "skladki zus pracownik", "razem skladki zus",
                            "skladki na ubezpieczenia spoleczne", "employee social security", "social security",
                            "social security contributions", "employee social contributions")),
    (_Spec(_SOCIAL_PART, "pension"), ("skladka emerytalna", "skladka emerytalna pracownik", "ubezpieczenie emerytalne",
                                      "pension contribution", "pension insurance")),
    (_Spec(_SOCIAL_PART, "disability"), ("skladka rentowa", "skladka rentowa pracownik", "ubezpieczenie rentowe",
                                         "disability contribution", "disability insurance")),
    (_Spec(_SOCIAL_PART, "sickness"), ("skladka chorobowa", "skladka chorobowa pracownik", "ubezpieczenie chorobowe",
                                       "sickness contribution", "sickness insurance")),
    (_Spec(_COMPONENT, "ppk_employee", slot="ppk"), ("ppk", "ppk pracownik", "wplata ppk pracownika",
                                                     "ppk employee", "employee ppk")),
    (_Spec(_COMPONENT, "benefit_package", slot="sport"), ("karta sportowa", "multisport", "sports card")),
    (_Spec(_COMPONENT, "benefit_package", slot="medical"), ("pakiet medyczny", "opieka medyczna", "medical package",
                                                            "medical care")),
    (_Spec(_COMPONENT, "union_fee", slot="union"), ("skladka zwiazkowa", "union fee", "union dues")),
    (_Spec(_COMPONENT, "employee_loan", slot="loan"), ("pozyczka", "splata pozyczki", "employee loan",
                                                       "loan repayment")),
    (_Spec(_COMPONENT, "non_cash_benefit", slot="non_cash"), ("swiadczenie niepieniezne", "swiadczenia niepieniezne",
                                                              "non cash benefit", "benefit in kind")),
    (_Spec(_COMPONENT, "other_deduction", slot="other"), ("inne potracenia", "potracenie", "other deductions",
                                                          "other deduction")),
    (_Spec(_PERIOD), ("okres rozliczeniowy", "okres", "za okres", "za miesiac", "miesiac", "pay period", "period",
                      "month", "for the month")),
    (_Spec(_PAY_DATE), ("data wyplaty", "data wyplaty wynagrodzenia", "payment date", "pay date", "paid on")),
    (_Spec(_CURRENCY), ("waluta", "currency")),
    # Employer-side costs and tax bases are never deductions from the employee's pay.
    (_Spec(_IGNORE), ("skladki pracodawcy", "skladki zus pracodawcy", "skladka emerytalna pracodawca",
                      "skladka rentowa pracodawca", "skladka wypadkowa", "ppk pracodawca", "wplata ppk pracodawcy",
                      "employer ppk", "employer contributions", "employer social security", "fundusz pracy",
                      "fgsp", "podstawa opodatkowania", "koszty uzyskania przychodu", "ulga podatkowa",
                      "kwota zmniejszajaca podatek", "podstawa wymiaru skladek", "taxable income",
                      "tax deductible costs")),
)
_MARKERS = (("lista", "plac"), ("pasek", "wynagrodzen"), ("pasek", "placowy"), ("pasek", "wyplaty"),
            ("odcinek", "placowy"), ("odcinek", "wyplaty"), ("payslip",), ("pay", "slip"), ("pay", "statement"),
            ("salary", "slip"), ("pay", "stub"))
_REJECT_MARKERS = (("pit", "11"), ("pit", "11a"), ("pit", "37"), ("pit", "40"), ("pit", "40a"), ("rmua",),
                   ("zaswiadczenie",), ("wyciag",), ("korekta",), ("correction",), ("bank", "statement"),
                   ("account", "statement"))
_MONTHS = {
    **dict.fromkeys(("styczen", "stycznia", "january", "jan"), 1),
    **dict.fromkeys(("luty", "lutego", "february", "feb"), 2),
    **dict.fromkeys(("marzec", "marca", "march", "mar"), 3),
    **dict.fromkeys(("kwiecien", "kwietnia", "april", "apr"), 4),
    **dict.fromkeys(("maj", "maja", "may"), 5),
    **dict.fromkeys(("czerwiec", "czerwca", "june", "jun"), 6),
    **dict.fromkeys(("lipiec", "lipca", "july", "jul"), 7),
    **dict.fromkeys(("sierpien", "sierpnia", "august", "aug"), 8),
    **dict.fromkeys(("wrzesien", "wrzesnia", "september", "sep", "sept"), 9),
    **dict.fromkeys(("pazdziernik", "pazdziernika", "october", "oct"), 10),
    **dict.fromkeys(("listopad", "listopada", "november", "nov"), 11),
    **dict.fromkeys(("grudzien", "grudnia", "december", "dec"), 12),
}
_PLN = frozenset(("pln", "zł", "zl"))
_CURRENCY_SYMBOLS = frozenset("€$£¥")
_SEPARATOR_TOKEN = frozenset(":=-–—|")
_NEGATIVE_SIGNS = ("-", "−")
_THOUSANDS_FOR_DECIMAL = {",": ".", ".": ","}
_NAME_STOP_WORDS = frozenset(("nip", "regon", "krs", "pesel", "pracownik", "employee", "adres", "address"))
_LETTER_FOLD = str.maketrans({"ł": "l", "Ł": "L"})


def _fold(text):
    """Casefolded alphanumeric words without diacritics, so ``Wypłaty:`` reads as ``wyplaty``."""
    decomposed = unicodedata.normalize("NFKD", text.translate(_LETTER_FOLD))
    return store._word_tokens("".join(char for char in decomposed if not unicodedata.combining(char)))


def _build_labels():
    labels = {}
    for spec, names in _LABEL_GROUPS:
        for name in names:
            labels[" ".join(_fold(name))] = spec
    return labels


_LABELS = _build_labels()
_MAX_LABEL_TOKENS = max(len(label.split()) for label in _LABELS)


def _contains(words, phrases):
    return any(tuple(words[start:start + len(phrase)]) == phrase
               for phrase in phrases for start in range(len(words) - len(phrase) + 1))


def _columns(line):
    """A tab or a run of three spaces separates layout columns, so a two-column row is two lines."""
    return [part.strip() for part in line.replace("\t", _COLUMN_GAP).split(_COLUMN_GAP) if part.strip()]


def _lines(text):
    if not isinstance(text, str) or not text.strip():
        raise PayslipParseError(TEXT_INVALID)
    if len(text) > MAX_TEXT_BYTES or len(text.encode("utf-8", "surrogatepass")) > MAX_TEXT_BYTES:
        raise PayslipParseError(TEXT_TOO_LARGE)
    raw = text.splitlines()
    if len(raw) > MAX_TEXT_LINES:
        raise PayslipParseError(TEXT_TOO_LARGE)
    return [column for line in raw if len(line) <= MAX_LINE_CHARS for column in _columns(line)]


def _check_document(lines):
    found = False
    for line in lines:
        words = _fold(line)
        if _contains(words, _REJECT_MARKERS):
            raise PayslipParseError(UNSUPPORTED_DOCUMENT)
        found = found or _contains(words, _MARKERS)
    if not found:
        raise PayslipParseError(NOT_A_PAYSLIP)


def _strip_separators(tokens):
    start = 0
    while start < len(tokens) and set(tokens[start]) <= _SEPARATOR_TOKEN:
        start += 1
    return tokens[start:]


def _prefix_match(tokens):
    """The longest known label at the start of ``tokens``: ``(spec, value tokens)`` or ``None``."""
    folded = [_fold(token) for token in tokens[:_MAX_LABEL_TOKENS]]
    for count in range(len(folded), 0, -1):
        if not folded[count - 1]:
            continue  # A bare ":" or "/" never ends a label, so "Netto / Net" keeps its "/".
        spec = _LABELS.get(" ".join(word for words in folded[:count] for word in words))
        if spec is not None:
            return spec, _strip_separators(tokens[count:])
    return None


def _match(tokens):
    """Match a label; a bilingual ``PL / EN`` label must name the same field twice."""
    match = _prefix_match(tokens)
    if match is None or not match[1] or match[1][0] != "/":
        return match
    spec, rest = match
    second = _prefix_match(rest[1:])
    if second is None or second[0] != spec:
        return None
    return spec, second[1]


def _split_currency(text):
    """``(body, currency)`` with a leading or trailing alphabetic currency word removed and casefolded."""
    end = len(text)
    while end and text[end - 1].isalpha():
        end -= 1
    start = 0
    while start < end and text[start].isalpha():
        start += 1
    return text[start:end].strip(), (text[:start] + text[end:]).casefold()


def _number(body):
    """A Polish or English formatted amount (``1 234,56``, ``1.234,56``, ``1,234.56``, ``5000``)."""
    if body.startswith(_NEGATIVE_SIGNS):
        body = body[1:].lstrip()
    mark = body[-3:-2] if len(body) >= 4 and body[-2:].isdigit() else ""
    if mark in _THOUSANDS_FOR_DECIMAL:
        integer, fraction = body[:-3], body[-2:]
        integer = integer.replace(_THOUSANDS_FOR_DECIMAL[mark], " ")
    else:
        integer, fraction = body, "00"
    groups = integer.split(" ")
    if not all(group.isascii() and group.isdigit() for group in groups):
        return None
    if len(groups) > 1 and (len(groups[0]) > 3 or any(len(group) != 3 for group in groups[1:])):
        return None
    digits = "".join(groups)
    if len(digits) > _MAX_INTEGER_DIGITS:
        return None
    return Decimal(f"{digits}.{fraction}")


def _amount(tokens):
    """A non-negative amount in PLN, or ``None``. A foreign currency or an implausible size fails closed."""
    while tokens and tokens[0].endswith("%"):
        tokens = tokens[1:]  # "Składka zdrowotna 9% 388,26": the rate is not the amount.
    text = " ".join(tokens)
    if any(char in _CURRENCY_SYMBOLS for char in text):
        raise PayslipParseError(UNSUPPORTED_CURRENCY)
    body, currency = _split_currency(text)
    if not body:
        return None
    if currency and currency not in _PLN:
        if len(currency) == 3 and currency.isascii():
            raise PayslipParseError(UNSUPPORTED_CURRENCY)
        return None
    value = _number(body)
    if value is not None and value > MAX_AMOUNT:
        raise PayslipParseError(AMOUNT_OUT_OF_RANGE)
    return value


def _month_number(word):
    if word.isascii() and word.isdigit() and len(word) <= 2 and 1 <= int(word) <= 12:
        return int(word)
    return _MONTHS.get(word)


def _is_year(word):
    return len(word) == 4 and word.isascii() and word.isdigit()


def _month_year(first, second):
    for month_word, year_word in ((first, second), (second, first)):
        month = _month_number(month_word)
        if month is not None and _is_year(year_word):
            return f"{year_word}-{month:02d}"
    return None


def _iso_date(words):
    """``DD MM YYYY`` or ``YYYY MM DD`` as an ISO date, or ``None``."""
    if not all(word.isascii() and word.isdigit() for word in words):
        return None
    first, month, last = words
    year, day = (first, last) if len(first) == 4 else (last, first)
    if not _is_year(year) or len(day) > 2 or len(month) > 2:
        return None
    try:
        return date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return None


def _date_words(tokens):
    words = _fold(" ".join(tokens))
    return words[:-1] if words and words[-1] == "r" else words  # "listopad 2026 r."


def _period(tokens):
    """One pay month as ``YYYY-MM``; a date range across two months is a multi-period list."""
    words = _date_words(tokens)
    if len(words) == 2:
        return _month_year(*words)
    if len(words) == 3:
        day = _iso_date(words)
        return None if day is None else day[:7]
    if len(words) == 6:
        first, last = _iso_date(words[:3]), _iso_date(words[3:])
        if first is None or last is None:
            return None
        if first[:7] != last[:7]:
            raise PayslipParseError(MULTI_PERIOD)
        return first[:7]
    return None


def _payment_date(tokens):
    words = _date_words(tokens)
    return _iso_date(words) if len(words) == 3 else None


def _nip(tokens):
    text = "".join(_strip_separators(tokens))
    if text[:2].upper() == "PL":
        text = text[2:]
    digits = []
    for char in text:
        if char.isascii() and char.isdigit():
            digits.append(char)
        elif char != "-":
            break
    value = "".join(digits)
    return value if valid_nip(value) else None


def _sum(values):
    total = sum(values, Decimal("0.00"))
    if total > MAX_AMOUNT:
        raise PayslipParseError(AMOUNT_OUT_OF_RANGE)
    return total


def _money_text(value):
    return None if value is None else f"{value:.2f}"


class _Collector:
    """Label-driven extraction state for one document."""

    def __init__(self):
        self.slots = {}
        self.section = None
        self.employer_lines = 0
        self.pending = None
        self.flags = set()

    def offer(self, key, value, priority=0, code=AMBIGUOUS):
        """Keep the highest-priority value; two different values at the same priority are ambiguous."""
        if value is None:
            return
        current = self.slots.get(key)
        if current is None or priority > current[0]:
            self.slots[key] = (priority, value)
        elif priority == current[0] and value != current[1]:
            raise PayslipParseError(code)

    def value(self, key):
        slot = self.slots.get(key)
        return None if slot is None else slot[1]

    def values(self, kind):
        return [value for (slot_kind, _key, _slot), (_priority, value) in self.slots.items() if slot_kind == kind]

    def feed(self, line):
        tokens = line.replace("/", " / ").split()  # "Karta sportowa/Sports card" has two labels.
        match = _match(tokens)
        pending, self.pending = self.pending, None
        if match is None:
            self._unlabelled(pending, tokens)
        else:
            self._labelled(*match)

    def _unlabelled(self, pending, tokens):
        if self.section == _EMPLOYEE:
            return  # The employee block is never read.
        if pending is not None:
            self._take(pending, tokens)
        if self.section == _EMPLOYER:
            self.employer_lines -= 1
            if not self.employer_lines:
                self.section = None

    def _labelled(self, spec, rest):
        if spec.kind == _EMPLOYEE:
            self.section = _EMPLOYEE
            return
        if spec.kind == _NIP:
            if self.section != _EMPLOYER:
                return  # Only the employer's NIP is read; an employee NIP is never stored.
        elif spec.kind == _EMPLOYER:
            self.section, self.employer_lines = _EMPLOYER, _EMPLOYER_BLOCK_LINES
        else:
            self.section = None
        if rest:
            self._take(spec, rest)
        else:
            self.pending = spec

    def _take(self, spec, tokens):
        _HANDLERS[spec.kind](self, spec, tokens)

    def _employer_name(self, _spec, tokens):
        cut = len(tokens)
        for index, token in enumerate(tokens):
            words = _fold(token)
            if words and words[0] in _NAME_STOP_WORDS:
                cut = index
                if words[0] == _NIP:
                    self._employer_nip(None, tokens[index + 1:])
                break
        name = " ".join(tokens[:cut]).strip(" ,;")
        if not name:
            return
        last = tokens[cut - 1]
        if ("," in last or "." in last) and _amount([last]) is not None:
            return  # "Employer ... 1 000,00" is an employer-side cost, not a name.
        try:
            store._payslip_safe(name)
        except store.PayslipError:
            self.flags.add(FLAG_EMPLOYER_NAME_REJECTED)
            return
        self.offer((_EMPLOYER, "", ""), name)

    def _employer_nip(self, _spec, tokens):
        self.offer((_NIP, "", ""), _nip(tokens))

    def _money(self, spec, tokens):
        amount = _amount(tokens)
        self.offer((spec.kind, spec.key, spec.slot), amount, spec.priority)

    def _period(self, spec, tokens):
        self.offer((spec.kind, "", ""), _period(tokens), code=MULTI_PERIOD)

    def _payment_date(self, spec, tokens):
        self.offer((spec.kind, "", ""), _payment_date(tokens))

    def _currency(self, _spec, tokens):
        if not set(_fold(" ".join(tokens))) <= {"pln", "zl", "zloty", "zlotych"}:
            raise PayslipParseError(UNSUPPORTED_CURRENCY)

    def _ignore(self, _spec, _tokens):
        """A known non-deduction line: it only ends the previous block."""

    def _social(self):
        total = self.value((_SOCIAL_TOTAL, "", ""))
        parts = self.values(_SOCIAL_PART)
        if total is None:
            return _sum(parts) if parts else None
        if parts and _sum(parts) != total:
            self.flags.add(FLAG_SOCIAL_PARTS_MISMATCH)
        return total

    def _components(self):
        totals = {}
        for (kind, code, _slot), (_priority, amount) in self.slots.items():
            if kind == _COMPONENT:
                totals[code] = _sum((totals.get(code, Decimal("0.00")), amount))
        return {code: _money_text(totals[code]) for code in store.PAYSLIP_COMPONENT_CODES if code in totals}

    def _check_net(self, money, components):
        if any(value is None for value in money.values()):
            return
        deductions = _sum((money["social_employee"], money["health"], money["pit_advance"],
                           *(Decimal(amount) for amount in components.values())))
        if money["gross_amount"] - deductions != money["net_amount"]:
            self.flags.add(FLAG_NET_MISMATCH)

    def result(self):
        money = {name: self.value((_MONEY, name, "")) for name in store.MONEY_FIELDS}
        money["social_employee"] = self._social()
        if money["gross_amount"] is None and money["net_amount"] is None:
            raise PayslipParseError(NO_TOTALS)
        components = self._components()
        self._check_net(money, components)
        fields = {
            store.EMPLOYER_NAME: self.value((_EMPLOYER, "", "")),
            store.EMPLOYER_NIP: self.value((_NIP, "", "")),
            store.PAY_PERIOD: self.value((_PERIOD, "", "")),
            store.PAYMENT_DATE: self.value((_PAY_DATE, "", "")),
            **{name: _money_text(value) for name, value in money.items()},
        }
        fields = {name: _validated(name, value) for name, value in fields.items()}
        missing = tuple(name for name in store._CONFIRMED_REQUIRED if fields[name] is None)
        return ParsedPayslip(MappingProxyType(fields), MappingProxyType(components), missing,
                             tuple(sorted(self.flags)))


def _validated(name, value):
    """The store's own validator decides; a value it refuses (a year out of range) is dropped."""
    if value is None:
        return None
    try:
        return store._VALIDATORS[name](value)
    except store.PayslipError:
        return None


_HANDLERS = {
    _EMPLOYER: _Collector._employer_name,
    _NIP: _Collector._employer_nip,
    _MONEY: _Collector._money,
    _SOCIAL_TOTAL: _Collector._money,
    _SOCIAL_PART: _Collector._money,
    _COMPONENT: _Collector._money,
    _PERIOD: _Collector._period,
    _PAY_DATE: _Collector._payment_date,
    _CURRENCY: _Collector._currency,
    _IGNORE: _Collector._ignore,
}


def parse_payslip_text(text):
    """Parse one payslip's text into a :class:`ParsedPayslip`, or raise :class:`PayslipParseError`.

    A partial parse is returned when the gross or the net total is present;
    ``missing`` names the fields a confirmed payslip still needs. ``flags``
    lists review hints: ``employer_name_rejected``, ``social_parts_mismatch``
    and ``net_mismatch``.
    """
    lines = _lines(text)
    _check_document(lines)
    collector = _Collector()
    for line in lines:
        collector.feed(line)
    return collector.result()
