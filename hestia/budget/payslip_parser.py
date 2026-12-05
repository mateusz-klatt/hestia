"""Pure payslip text parser (issue #372).

``parse_payslip_text`` reads the rendered text of one Polish or English
payslip and returns only the headline figures and employee-side component
totals that ``payslip_store`` accepts, already in its exact formats. It has no
I/O, no logging and no regular expressions.

Extraction is label-driven: a line is used only when it starts with a known
label, with the value on the same line or on the next non-empty line. Every
other line is dropped. The employer name is the only free-text output; it is
read only from an employer label's own line and must pass the store's
``_payslip_safe`` guard. Lines after an employee label are never read until another field label
appears, so the employee's name, national ID, address, employee number and
bank account cannot become output.

Known limits (heuristics that fail closed but may drop real values):

- Columns are split on a tab or three spaces; column order in rendered PDF
  text is trusted, and a value-only row under a label-only row is not paired.
- A label is matched only at the start of a line or column, from a fixed PL/EN
  table; unseen wordings are dropped, and a one-word label (``Netto``,
  ``Podatek``, ``Okres``) also matches longer phrases that start with it.
- A bare ``NIP`` is never read; an explicit employer label is required
  (``NIP pracodawcy``, ``NIP płatnika``, ``Employer NIP``/``tax ID``, or
  ``Pracodawca: … NIP …`` on one line), with the value on the same line and
  no employee cue or 11-digit run anywhere on that row. Most real payslips
  print a bare ``NIP`` under the employer name, so ``employer_nip`` is often
  null. A row naming both roles opens no employer block.
- The employer name must be on its label's own line (``Pracodawca: …``); a
  name printed on the line under a bare ``Pracodawca:`` heading is not read.
  It is also refused when any column of its row has an employee cue (PESEL,
  ID, name, address, birth-date words or 11 digits in a row), so a label like
  ``Employer name:`` (the word ``name``) is not supported.
- A row with an employer token in any column (``pracodawc*``, ``employer*``,
  ``płatnik*``) gives no amount: its non-role columns are skipped if the row
  has digits, and otherwise open an employer-only section. That section hides ZUS totals,
  parts and components until a blank line, an employee heading
  (``pracownik*``, ``employee*``, ``ubezpieczon*``) or a gross, net, PIT or
  health label; employee parts after an unbounded employer section are lost.
- A valid ZUS total always wins over the parts, which only feed the
  ``social_parts_mismatch`` flag.
- Two digits split by anything but one space, NBSP or thin space make the
  whole row unreadable; a foreign currency word or symbol anywhere refuses
  the document.
- Integers without a decimal fraction are amounts on the label's own line
  only; a carried-over value needs two decimals.
- Unreadable ZUS parts and components are skipped rather than spoiling the
  total, so a missing part shows up only as ``social_parts_mismatch``.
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
NEGATIVE_AMOUNT = "budget_payslip_negative_amount"
AMOUNT_INVALID = "budget_payslip_amount_invalid"

FLAG_EMPLOYER_NAME_REJECTED = "employer_name_rejected"
FLAG_SOCIAL_PARTS_MISMATCH = "social_parts_mismatch"
FLAG_NET_MISMATCH = "net_mismatch"
FLAG_EMPLOYER_AMBIGUOUS = "employer_ambiguous"


class PayslipParseError(ValueError):
    """A fixed diagnostic code. The message never carries input text."""

    CODES = frozenset({TEXT_INVALID, TEXT_TOO_LARGE, NOT_A_PAYSLIP, UNSUPPORTED_DOCUMENT, AMBIGUOUS,
                       MULTI_PERIOD, UNSUPPORTED_CURRENCY, AMOUNT_OUT_OF_RANGE, NO_TOTALS, NEGATIVE_AMOUNT,
                       AMOUNT_INVALID})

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
    (_Spec(_EMPLOYER), ("pracodawca", "dane pracodawcy", "nazwa pracodawcy", "platnik", "platnik skladek",
                        "firma", "employer", "employer details", "company")),
    (_Spec(_EMPLOYEE), ("pracownik", "dane pracownika", "imie i nazwisko", "nazwisko i imie", "employee",
                        "employee details", "employee name", "name")),
    # A bare NIP is never read: only an employer-labelled NIP on a row free of employee cues is.
    (_Spec(_NIP), ("nip", "tax id", "vat id")),
    (_Spec(_NIP, priority=1), ("nip pracodawcy", "nip platnika", "employer nip", "employer tax id",
                               "employer vat id")),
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
    (_Spec(_IGNORE), ("skladki pracownika", "skladki pracownik", "potracenia pracownika",
                                          "employee contributions", "employee deductions")),
    (_Spec(_IGNORE), ("koszty pracodawcy", "employer costs", "skladki pracodawcy", "skladki zus pracodawcy",
                      "skladka emerytalna pracodawca",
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
_FOREIGN_CURRENCY_WORDS = frozenset(("eur", "euro", "euros", "usd", "gbp", "chf"))
_SEPARATOR_TOKEN = frozenset(":=–—|")
_GROUP_SPACES = frozenset(" \u00a0\u2009\u202f")
_NEGATIVE_SIGNS = ("-", "−")
_THOUSANDS_FOR_DECIMAL = {",": ".", ".": ","}
_NAME_STOP_WORDS = frozenset(("nip", "regon", "krs", "adres", "address"))
_EMPLOYEE_WORDS = frozenset(("pracownik", "pracownika", "employee", "pesel"))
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


def _digits(text):
    """ASCII decimal digits only: superscripts and other scripts' digits are not amounts."""
    return text.isascii() and text.isdigit()


def _broken_number(line):
    """True when anything but one grouping space separates two digits, as in ``3   624,12``."""
    previous_digit, gap = False, ""
    for char in line:
        if char.isspace():
            gap += char
            continue
        digit = _digits(char)
        if digit and previous_digit and gap and (len(gap) > 1 or gap not in _GROUP_SPACES):
            return True
        previous_digit, gap = digit, ""
    return False


def _raw_lines(text):
    if not isinstance(text, str) or not text.strip():
        raise PayslipParseError(TEXT_INVALID)
    if len(text) > MAX_TEXT_BYTES or len(text.encode("utf-8", "surrogatepass")) > MAX_TEXT_BYTES:
        raise PayslipParseError(TEXT_TOO_LARGE)
    raw = text.splitlines()
    if len(raw) > MAX_TEXT_LINES:
        raise PayslipParseError(TEXT_TOO_LARGE)
    return raw


def _rows(raw):
    """``(columns, readable)`` per line; a blank line has no columns and ends an employer-only section.

    An over-long row or one with a split number is unreadable: its values are
    never used, but its labels still move role blocks and spoil their fields.
    """
    rows = ((_columns(line), len(line) <= MAX_LINE_CHARS and not _broken_number(line)) for line in raw)
    return list(rows)


def _check_document(raw):
    """Whole-document gates on every raw line, readable or not."""
    found = False
    for line in raw:
        words = _fold(line)
        if _contains(words, _REJECT_MARKERS):
            raise PayslipParseError(UNSUPPORTED_DOCUMENT)
        if _FOREIGN_CURRENCY_WORDS.intersection(words) or _CURRENCY_SYMBOLS.intersection(line):
            raise PayslipParseError(UNSUPPORTED_CURRENCY)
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


def _tokens(line):
    return line.replace("/", " / ").split()  # "Karta sportowa/Sports card" has two labels.


def _match(tokens):
    """``(specs, value tokens)`` for a labelled line, or ``None``.

    A bilingual ``PL / EN`` label must name the same field twice (aliases of
    different rank, such as ``Netto / Net pay``, agree and the higher rank
    counts); otherwise the value tokens are ``None`` and every named field is
    unreadable.
    """
    match = _prefix_match(tokens)
    if match is None:
        return None
    spec, rest = match
    if not rest or rest[0] != "/":
        return (spec,), rest
    second = _prefix_match(rest[1:])
    if second is None:
        return (spec,), None
    if _slot_key(second[0]) != _slot_key(spec):
        return (spec, second[0]), None
    return (max(spec, second[0], key=lambda alias: alias.priority),), second[1]


def _split_currency(text):
    """``(body, currency)`` with a leading or trailing alphabetic currency word removed and casefolded."""
    end = len(text)
    while end and text[end - 1].isalpha():
        end -= 1
    start = 0
    while start < end and text[start].isalpha():
        start += 1
    return text[start:end].strip(), (text[:start] + text[end:]).casefold()


def _grouped_integer(integer, grouping):
    """The digits of ``1 234`` or ``1.234`` (one separator kind, groups of three), or ``None``."""
    separators = {char for char in integer if not _digits(char)}
    if len(separators) > 1 or not separators <= {" ", grouping}:
        return None
    groups = integer.split(separators.pop()) if separators else [integer]
    if not all(_digits(group) for group in groups):
        return None
    if len(groups) > 1 and (len(groups[0]) > 3 or any(len(group) != 3 for group in groups[1:])):
        return None
    digits = "".join(groups)
    if len(digits) > _MAX_INTEGER_DIGITS:
        return None
    return digits if digits == "0" or not digits.startswith("0") else None


def _number(body, signed=False):
    """A Polish or English formatted amount (``1 234,56``, ``1.234,56``, ``1,234.56``, ``5000``).

    ``signed`` accepts one leading minus and returns the magnitude: component
    deductions are often printed as ``-50,00``. Otherwise a minus is refused.
    """
    if body.startswith(_NEGATIVE_SIGNS):
        if not signed:
            raise PayslipParseError(NEGATIVE_AMOUNT)
        body = body[1:].lstrip()
    mark = body[-3:-2] if len(body) >= 4 and _digits(body[-2:]) else ""
    if mark in _THOUSANDS_FOR_DECIMAL:
        integer, fraction, grouping = body[:-3], body[-2:], _THOUSANDS_FOR_DECIMAL[mark]
    else:
        integer, fraction, grouping = body, "00", ""
    digits = _grouped_integer(integer, grouping)
    if digits is None:
        return None
    try:
        return Decimal(f"{digits}.{fraction}")
    except ArithmeticError:
        raise PayslipParseError(AMOUNT_INVALID) from None


def _explicit_fraction(tokens):
    """True when the value ends in a two-digit fraction, as a carried-over amount must."""
    body = _split_currency(" ".join(tokens))[0]
    return len(body) >= 3 and body[-3] in _THOUSANDS_FOR_DECIMAL and _digits(body[-2:])


def _amount(tokens, signed=False):
    """A non-negative amount in PLN, or ``None``. A foreign currency or an implausible size fails closed."""
    while tokens and tokens[0].endswith("%"):
        tokens = tokens[1:]  # "Składka zdrowotna 9% 388,26": the rate is not the amount.
    body, currency = _split_currency(" ".join(tokens))  # Currency symbols were refused document-wide.
    if not body:
        return None
    if currency and currency not in _PLN:
        if len(currency) == 3 and currency.isascii():
            raise PayslipParseError(UNSUPPORTED_CURRENCY)
        return None
    value = _number(body, signed)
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
    """A checksum-valid NIP at the start of ``tokens``."""
    text = "".join(_strip_separators(tokens))
    if text[:2].upper() == "PL":
        text = text[2:]
    digits = []
    for char in text:
        if _digits(char):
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
        self.row_clean = True
        self.row_employer = False
        self.row_digits = False
        self.pending = None
        self.invalid = {}
        self.carried = False
        self.multi_column = False
        self.mixed_row = False
        self.both_roles = False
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
        """A value, unless an unreadable line of the same or higher priority spoiled its field."""
        slot = self.slots.get(key)
        if slot is None or self.invalid.get(key, -1) >= slot[0]:
            return None
        return slot[1]

    def invalidate(self, spec):
        if spec.kind not in (_IGNORE, _CURRENCY):
            key = _slot_key(spec)
            self.invalid[key] = max(self.invalid.get(key, -1), spec.priority)

    def values(self, kind):
        return [value for (slot_kind, _key, _slot), (_priority, value) in self.slots.items() if slot_kind == kind]

    def feed_row(self, columns, readable=True):
        """A row that has employee-side text in any column never fills employer fields.

        A row naming both roles never opens an employer block: it is read as an
        employee block until the next role label on an unambiguous row.
        """
        self.multi_column = len(columns) > 1
        employee_side = any(_employee_side(column) for column in columns)
        self.mixed_row = self.multi_column and employee_side
        self.both_roles = employee_side and any(_employer_word(_fold(column)) for column in columns)
        self.row_clean = not any(_employee_cue(column) for column in columns)
        self.row_employer = any(_employer_word(_fold(column)) for column in columns)
        self.row_digits = any(_has_digit(column) for column in columns)
        if not columns and self.section == _EMPLOYER_COSTS:
            self.section = None
        for column in columns:
            self.feed(column, readable)
        if self.both_roles:
            self._close_employer()

    def _close_employer(self):
        self.section, self.pending = _EMPLOYEE, None

    def feed(self, line, readable=True):
        tokens = _tokens(line)
        match = _match(tokens)
        pending, self.pending = self.pending, None
        if _employee_cue(line) and (match is None or match[0][0].kind not in (_EMPLOYER, _NIP)):
            self._close_employer()  # Employee identity closes the employer block before anything is read.
            pending = None
        words = _fold(line)
        if self.section == _EMPLOYER_COSTS and _employee_heading(words, line):
            self.section = None
        if self.row_employer and not _role_label(match):
            self._employer_side_line()  # No amount is read from a row that mentions the employer anywhere.
        elif match is None:
            self._unlabelled(pending, tokens, readable)
        elif match[1] is None or not readable:
            self._discard(match[0])
        else:
            self._labelled(match[0][0], match[1])

    def _employer_side_line(self):
        """Employer costs are skipped; a heading opens an employer-only section for its detail rows."""
        if self.row_digits:
            self._enter(_IGNORE_SPEC)
        else:
            self.section = _EMPLOYER_COSTS

    def _discard(self, specs):
        """Unreadable labels still open and close role blocks, and spoil the fields they name."""
        for spec in specs:
            if self._enter(spec):
                self.invalidate(spec)
        if any(spec.kind == _EMPLOYEE for spec in specs):
            self.section = _EMPLOYEE

    def _unlabelled(self, pending, tokens, readable):
        if self.section == _EMPLOYEE:
            return  # The employee block is never read.
        if pending is not None and not readable:
            self.invalidate(pending)
        elif pending is not None:
            self.carried = True
            self._take(pending, tokens)
            self.carried = False

    def _enter(self, spec):
        """Apply a label's role change; ``False`` when its value must not be read."""
        if spec.kind == _EMPLOYEE:
            self.section = _EMPLOYEE
            return False
        if spec.kind == _NIP:
            # Only the employer's NIP is read: employer-qualified, or on the row after the employer name.
            return spec.priority > 0
        if spec.kind == _EMPLOYER and self.both_roles:
            self.section = _EMPLOYEE
            self.flags.add(FLAG_EMPLOYER_AMBIGUOUS)
            return False
        if spec.kind != _EMPLOYER and self.section == _EMPLOYER_COSTS and not _ends_employer_costs(spec):
            return spec.kind not in _EMPLOYEE_DETAIL_KINDS  # Detail rows under an employer heading.
        self.section = spec.kind if spec.kind == _EMPLOYER else None
        return True

    def _labelled(self, spec, rest):
        if not self._enter(spec):
            return
        if rest:
            self._take(spec, rest)
        elif spec.kind != _EMPLOYER:
            self.pending = spec  # The employer name is read only from its label's own line.

    def _take(self, spec, tokens):
        _HANDLERS[spec.kind](self, spec, tokens)

    def _employer_role_unclear(self, tokens):
        """Employer fields come only from rows with no employee cue and lines without employee-side text."""
        unclear = (not self.row_clean or self.mixed_row
                   or any(_EMPLOYEE_WORDS.intersection(_fold(token)) for token in tokens))
        if unclear:
            self.flags.add(FLAG_EMPLOYER_AMBIGUOUS)
        return unclear

    def _employer_name(self, _spec, tokens):
        if self._employer_role_unclear(tokens):
            return
        cut = len(tokens)
        for index, token in enumerate(tokens):
            words = _fold(token)
            if words and words[0] in _NAME_STOP_WORDS:
                cut = index
                if words[0] == _NIP:
                    self._employer_nip(None, tokens[index + 1:])
                break
        name = " ".join(tokens[:cut]).strip(" ,;")
        if not name or _explicit_fraction(tokens[:cut]):
            return  # "Employer ... 1 000,00" is an employer-side cost, not a name.
        try:
            store._payslip_safe(name)
        except store.PayslipError:
            self.flags.add(FLAG_EMPLOYER_NAME_REJECTED)
            return
        self.offer((_EMPLOYER, "", ""), name)

    def _employer_nip(self, _spec, tokens):
        """Only a NIP labelled as the employer's, on its label's own row, with no employee cue on that row."""
        if not self.carried and not self._employer_role_unclear(tokens):
            self.offer((_NIP, "", ""), _nip(tokens))

    def _money(self, spec, tokens):
        # A label's next line must be an amount, not an employee number.
        readable = not self.carried or _explicit_fraction(tokens)
        amount = _amount(tokens, signed=spec.kind == _COMPONENT) if readable else None
        if amount is None and spec.kind in _RANKED_KINDS:
            self.invalidate(spec)  # An unreadable total never lets a lower-ranked label fill its field.
        self.offer(_slot_key(spec), amount, spec.priority)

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
        total = self.value(_SOCIAL_TOTAL_KEY)
        parts = self.values(_SOCIAL_PART)
        if total is None:
            if _SOCIAL_TOTAL_KEY in self.invalid or any(key[0] == _SOCIAL_PART for key in self.invalid):
                return None  # A spoiled total or part never falls back to a partial sum.
            return _sum(parts) if parts else None
        if parts and _sum(parts) != total:
            self.flags.add(FLAG_SOCIAL_PARTS_MISMATCH)
        return total

    def _components(self):
        totals = {}
        spoiled = {code for kind, code, _slot in self.invalid if kind == _COMPONENT}
        for (kind, code, _slot), (_priority, amount) in self.slots.items():
            if kind == _COMPONENT and code not in spoiled:
                totals[code] = _sum((totals.get(code, Decimal("0.00")), amount))
        return {code: _money_text(totals[code]) for code in store.PAYSLIP_COMPONENT_CODES if code in totals}

    def _check_net(self, money, components):
        if any(value is None for value in money.values()):
            return
        deductions = _sum((money["social_employee"], money["health"], money["pit_advance"],
                           *(Decimal(amount) for amount in components.values())))
        if money["gross_amount"] - deductions != money["net_amount"]:
            self.flags.add(FLAG_NET_MISMATCH)

    def _invalid_flags(self, fields, components):
        """``<field>_invalid`` for every field an unreadable line left empty."""
        for kind, key, _slot in self.invalid:
            name = _FIELD_FOR_KIND.get(kind, key)
            if fields.get(name) is None and name not in components:
                self.flags.add(f"{name}_invalid")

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
        self._invalid_flags(fields, components)
        missing = tuple(name for name in store._CONFIRMED_REQUIRED if fields[name] is None)
        return ParsedPayslip(MappingProxyType(fields), MappingProxyType(components), missing,
                             tuple(sorted(self.flags)))


def _slot_key(spec):
    return spec.kind, spec.key, spec.slot


_SOCIAL_TOTAL_KEY = (_SOCIAL_TOTAL, "", "")
# Headline totals outrank other labels (a total beats ``Netto`` or the ZUS parts); parts and components
# do not, so an unreadable "Składka emerytalna pracodawcy" line spoils nothing.
_RANKED_KINDS = frozenset((_MONEY, _SOCIAL_TOTAL))
_FIELD_FOR_KIND = {_EMPLOYER: store.EMPLOYER_NAME, _NIP: store.EMPLOYER_NIP, _PERIOD: store.PAY_PERIOD,
                   _PAY_DATE: store.PAYMENT_DATE, _SOCIAL_TOTAL: "social_employee", _SOCIAL_PART: "social_employee"}


_IGNORE_SPEC = _Spec(_IGNORE)
_EMPLOYER_COSTS = "employer_costs"
_EMPLOYEE_DETAIL_KINDS = frozenset((_SOCIAL_TOTAL, _SOCIAL_PART, _COMPONENT))
_EMPLOYEE_CUE_WORDS = frozenset(("pesel", "imie", "nazwisko", "adres", "address", "name"))
_EMPLOYEE_CUE_PHRASES = (("nr", "ewidencyjny"), ("numer", "pracownika"), ("employee", "id"),
                         ("employee", "number"), ("data", "urodzenia"), ("date", "of", "birth"))
_NATIONAL_ID_DIGITS = 11


def _employee_cue(line):
    """Text that identifies the employee: a PESEL, ID, name, address or birth date cue, or 11 digits in a row."""
    words = _fold(line)
    return (bool(_EMPLOYEE_CUE_WORDS.intersection(words)) or _contains(words, _EMPLOYEE_CUE_PHRASES)
            or store._longest_digit_run(line) >= _NATIONAL_ID_DIGITS)


def _ends_employer_costs(spec):
    """A headline total that is not employer-qualified ends an employer-only section; a ZUS subtotal does not."""
    return spec.kind == _MONEY


def _has_digit(line):
    return any(_digits(char) for char in line)


def _employee_heading(words, line):
    """An employee-qualified heading without an amount (``Składki pracownika``, ``Employee contributions``)."""
    return (not _has_digit(line) and not _employer_word(words)
            and any(word.startswith(_EMPLOYEE_PREFIXES) for word in words))
_ROLE_KINDS = frozenset((_EMPLOYER, _EMPLOYEE, _NIP))
_EMPLOYER_PREFIXES = ("pracodawc", "employer", "platnik")
_EMPLOYEE_PREFIXES = ("pracownik", "employee", "ubezpieczon")


def _employer_word(words):
    """``pracodawca``/``pracodawcy``, ``employer``/``employers'`` or ``płatnik`` in any form."""
    return any(word.startswith(_EMPLOYER_PREFIXES) for word in words)


def _role_label(match):
    return match is not None and any(spec.kind in _ROLE_KINDS for spec in match[0])


def _employee_side(column):
    match = _match(_tokens(column))
    return ((match is not None and any(spec.kind == _EMPLOYEE for spec in match[0]))
            or bool(_EMPLOYEE_WORDS.intersection(_fold(column))))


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
    lists review hints: ``employer_ambiguous``, ``employer_name_rejected``,
    ``social_parts_mismatch``, ``net_mismatch`` and ``<field>_invalid`` for a
    field whose only label sat on an unreadable line.
    """
    raw = _raw_lines(text)
    _check_document(raw)
    collector = _Collector()
    for columns, readable in _rows(raw):
        collector.feed_row(columns, readable)
    return collector.result()
