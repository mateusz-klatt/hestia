"""Corroborate a parsed purchase document with a single owner-scoped, booked card debit."""
import json
import re
from dataclasses import dataclass
from datetime import date
from enum import Enum, auto

from sqlalchemy import case, func, or_, select, union_all

from ..db import BudgetProjectionRevision, BudgetReceipt, BudgetReceiptLinkGroup, BudgetTransaction
from .analytics_core import AnalyticsError, canonical_money, financial_fingerprint
from .bank_metadata import exchange_evidence
from .config import BudgetConfigError
from .gmail_config import load_card_accounts
from .gmail_payment import _card_suffixes
from .receipt_fx import read_receipt_conversion, remittance_original_amounts
from .receipt_match_rules import withdraws_cash
from .receipt_parser import (
    _distinctive_shop_words,
    contains_gateway_marker,
    fold_text,
    merchant_score_groups,
    merchant_word_tokens,
)
from .receipt_reconcile import _bound_date, _json, link_evidence, resolved_party_names_from_metadata
from .receipt_store import (
    _ACTIVE_LINK, BudgetReceiptStore, _enabled_account_ids, _indexed_date_probe, _nip_match, _receipt_in_group,
    _shift_clamped,
)

_CARD_PURCHASE = re.compile(
    r"^(?:(?:platnosc|transakcja|zakup|operacja)(?: bezgotowkowa)? karta\b|zakup przy uzyciu karty\b"
    r"|(?:debit |credit )?card (?:purchase|payment|transaction)\b|(?:pos|ecommerce) card (?:purchase|payment)\b)"
)
_NON_PURCHASE_PHRASES = (
    r"przelew|polecenie zaplaty|splata karty|wyplata (?:z bankomatu|gotowki)|odsetki|prowizja"
    r"|oplata za karte|bank transfer|credit transfer|direct debit|card repayment|credit card repayment"
    r"|cash withdrawal|cash advance|chargeback"
)
_NON_PURCHASE = re.compile(rf"^(?:{_NON_PURCHASE_PHRASES})\b")
_NON_CARD_PAYMENT_PHRASE = re.compile(rf"\b(?:{_NON_PURCHASE_PHRASES}|blik|zlecenie stale|wplata)\b")
_BLIK_DEBIT = re.compile(r"^(?:(?:platnosc|transakcja|payment|zakup) )?blik\b")
_DATE_KEYS = ("transaction_date", "booking_date", "value_date")
_MAX_DUE_DATE_DAYS = 45

# A Google debit can create ambiguity even if its descriptor cannot prove a purchase.
_GOOGLE_DEBIT = re.compile(r"^google\b")
_GOOGLE_BILLING = re.compile(
    r"google(?:\s*\*\s*|\s+)(?:google\s*)?(?P<product>storage|one|"
    r"workspace|play(?: store)?|youtube(?: premium| music| videos| tv)?|cloud(?:_[a-z0-9-]+)?)"
    r"(?:\s+g\.co/helppay#?)?(?:\s+[a-z]{2})?"
)
_GOOGLE_ISSUERS = {("google",), ("google", "commerce"), ("google", "ireland"), ("google", "llc"),
                   ("google", "payment"), ("google", "payments"), ("google", "poland")}
_BILLING_DESCRIPTORS = {
    ("apple", "distribution", "international"): re.compile(r"apple\.com/bill(?:\s+cork)?(?:\s+[a-z]{2})?"),
}


@dataclass(frozen=True, repr=False)
class CardPurchase:
    account_id: str
    entry_reference: str
    fingerprint: str
    evidence: dict
    receipt_date: str


class _CardCandidateBlock(Enum):
    OCCUPIED = auto()
    UNCORROBORATED_GOOGLE_DEBIT = auto()


@dataclass(frozen=True, repr=False)
class CardCandidate:
    transaction_key: tuple[str, str]
    result: CardPurchase | _CardCandidateBlock

    @property
    def available_purchase(self) -> CardPurchase | None:
        return self.result if isinstance(self.result, CardPurchase) else None

    @property
    def is_corroborated(self) -> bool:
        return self.result is not _CardCandidateBlock.UNCORROBORATED_GOOGLE_DEBIT

    @property
    def is_occupied(self) -> bool:
        return self.result is _CardCandidateBlock.OCCUPIED


def _card_amount_matches(payload, currency, amount, lines, metadata, receipt_fx=None):
    if payload["currency"] == currency:
        return canonical_money(payload["amount"]) == amount
    if "exchange_rate" in metadata and metadata["exchange_rate"] is None:
        return False
    original = exchange_evidence(metadata.get("exchange_rate")).get("instructed_amount")
    amounts = {(original["currency"], canonical_money(original["amount"]))} if original else set()
    amounts.update((item["currency"], canonical_money(item["amount"])) for item in remittance_original_amounts(lines))
    charged = {(item["currency"], canonical_money(item["amount"])) for item in (receipt_fx or {}).get("charged", [])}
    return amounts == {(currency, amount)} and (
        not charged or charged == {(payload["currency"], canonical_money(payload["amount"]))}
    )


def _bank_descriptor(line):
    return _CARD_PURCHASE.sub("", fold_text(line).strip()).lstrip(" :-")


def _google_billing_matches(issuer, descriptor):
    billing = _GOOGLE_BILLING.fullmatch(descriptor)
    # Only known billing entities corroborate a product they do not name.
    return billing is not None and (
        issuer in _GOOGLE_ISSUERS or issuer == ("google", *billing["product"].split())
    )


def _merchant_matches(invoice, lines, creditor):
    name = invoice.issuer
    if contains_gateway_marker(name):
        return False
    text = " ".join(filter(None, (creditor, *lines)))
    if _nip_match(invoice.nip, text.casefold())[1]:
        return True
    descriptor = _BILLING_DESCRIPTORS.get(merchant_word_tokens(name))
    if descriptor and any(descriptor.fullmatch(_bank_descriptor(line)) for line in filter(None, (creditor, *lines))):
        return True
    groups, _ = merchant_score_groups(name, invoice.nip)
    words = frozenset(merchant_word_tokens(text))
    return bool(groups) and all(any(alias <= words for alias in group) for group in groups)


def has_non_card_payment_phrase(lines):
    description = " ".join(merchant_word_tokens(" ".join(lines)))
    return bool(_NON_CARD_PAYMENT_PHRASE.search(description))


def _payment_matches(invoice, transaction, account_kind, lines, mapped_accounts):
    descriptions = [" ".join(merchant_word_tokens(line)) for line in lines]
    if any(_NON_PURCHASE.match(line) for line in descriptions) or withdraws_cash(lines):
        return False
    is_blik = any(_BLIK_DEBIT.match(line) for line in descriptions)
    is_card = any(_CARD_PURCHASE.match(line) for line in descriptions)
    if getattr(invoice, "payment_method", None) == "blik":
        return is_blik and not is_card and account_kind != "credit_card" and not _card_suffixes(lines)
    if is_blik or (account_kind != "credit_card" and not is_card):
        return False
    last4 = getattr(invoice, "card_last4", None)
    if last4 is None:
        return True
    if mapped_accounts is not None and transaction.account_id not in mapped_accounts:
        return False
    suffixes = _card_suffixes(lines)
    if suffixes:
        return suffixes == {last4}
    return mapped_accounts is not None


def _card_row(owner, invoice, transaction, account_kind, metadata, amount, receipt_date, start, end,
              mapped_accounts, google_issuer):
    payload = _json(transaction.payload_json)
    fingerprint = financial_fingerprint(payload)
    if canonical_money(payload["amount"]) == "0" or not any(
        start <= day <= end for key in _DATE_KEYS if (day := _bound_date(payload.get(key)))
    ):
        return None
    lines = payload.get("remittance_information", [])
    if not isinstance(lines, list) or any(not isinstance(value, str) for value in lines):
        return None
    data = {}
    if metadata is not None and metadata.ledger_fingerprint == fingerprint:
        data = _json(metadata.payload_json)
    amount_matches = isinstance(data, dict) and _card_amount_matches(
        payload, invoice.currency, amount, lines, data, getattr(invoice, "fx_fields", None),
    )
    if google_issuer is None and not amount_matches:
        return None
    if not _payment_matches(invoice, transaction, account_kind, lines, mapped_accounts):
        return None
    creditor, debtor = resolved_party_names_from_metadata(owner, payload, fingerprint, metadata)
    if google_issuer is not None:
        descriptors = [_bank_descriptor(line) for line in filter(None, (creditor, *lines))]
        if not any(_GOOGLE_DEBIT.match(line) for line in descriptors):
            return None
        if not amount_matches or not any(_google_billing_matches(google_issuer, line) for line in descriptors):
            # An uncorroborated Google debit still prevents a unique match in this window.
            return _CardCandidateBlock.UNCORROBORATED_GOOGLE_DEBIT
    elif not _merchant_matches(invoice, lines, creditor):
        return None
    evidence = link_evidence(owner, transaction.account_id, transaction.entry_reference, payload,
                             invoice.issuer, invoice.nip, creditor, fingerprint, debtor=debtor)
    evidence["gmail_card"] = True
    return CardPurchase(transaction.account_id, transaction.entry_reference, fingerprint, evidence, receipt_date)


def _canonical_amount(amount):
    """canonical_money in SQL for positive amounts, without the leading zeros."""
    return func.ltrim(case((func.instr(amount, ".") > 0, func.rtrim(func.rtrim(amount, "0"), ".")), else_=amount), "0")


def _plausible_debits(session, owner, invoice, receipt_date):
    """Compare one document with the booked debits around its date. The result depends on bank data only."""
    try:
        amount = canonical_money(invoice.amount)
    except AnalyticsError:
        return []
    if amount == "0" or amount.startswith("-"):
        return []
    last4 = getattr(invoice, "card_last4", None)
    try:
        mapped_accounts = load_card_accounts().get(last4) if last4 is not None else None
    except BudgetConfigError:
        return []
    issuer = merchant_word_tokens(invoice.issuer)
    google_issuer = issuer if issuer in _GOOGLE_ISSUERS or _distinctive_shop_words(invoice.issuer) == {"google"} else None
    target = date.fromisoformat(receipt_date)
    due = _bound_date(invoice.due_date)
    last = date.fromisoformat(due) if due else target
    if not 0 <= (last - target).days <= _MAX_DUE_DATE_DAYS:
        last = target
    start, end = _shift_clamped(target, -4), _shift_clamped(last, 4)
    raw = BudgetTransaction.payload_json
    valid_json = case((func.json_valid(raw), raw), else_="{}")
    filters = [func.json_extract(valid_json, "$.status") == "BOOK",
               func.json_extract(valid_json, "$.credit_debit_indicator") == "DBIT"]
    if google_issuer is None:
        # Another amount in the same currency can never match, so SQLite drops it before Python parses anything.
        filters.append(or_(func.json_extract(valid_json, "$.currency").is_distinct_from(invoice.currency),
                           _canonical_amount(func.json_extract(valid_json, "$.amount")) == amount.lstrip("0")))
    account_ids = _enabled_account_ids(session, owner, require_enabled_connection=False)
    found = []
    for transaction, account_kind, _occupied, metadata in BudgetReceiptStore._candidate_rows(
        session, owner, filters=filters, include_occupied=True, with_metadata=True,
        date_probe=_indexed_date_probe(account_ids, [(start, end)]),
    ):
        try:
            result = _card_row(owner, invoice, transaction, account_kind, metadata, amount, receipt_date,
                               start.isoformat(), end.isoformat(), mapped_accounts, google_issuer)
        except (AnalyticsError, KeyError, ValueError, TypeError, RecursionError):
            continue
        if result is not None:
            found.append(((transaction.account_id, transaction.entry_reference), result))
    return found


class CardMatches:
    """The debits that fit each document, remembered for one state of the bank ledger.

    A result stays valid in a later transaction as long as ``refresh`` returns true there.
    """

    def __init__(self, session, owner):
        self.owner = owner
        self._found = {}
        self._revision = self._read(session)

    def refresh(self, session):
        """Read again which debits are taken. False if the bank ledger itself is no longer the same."""
        return self._read(session) == self._revision

    def _read(self, session):
        linked = select(BudgetReceipt.linked_account_id, BudgetReceipt.linked_entry_ref, BudgetReceipt.id).where(
            BudgetReceipt.owner == self.owner, _ACTIVE_LINK, BudgetReceipt.linked_account_id.is_not(None))
        grouped = select(
            BudgetReceiptLinkGroup.account_id, BudgetReceiptLinkGroup.entry_reference, BudgetReceiptLinkGroup.id,
        ).where(BudgetReceiptLinkGroup.owner == self.owner)
        self._holders = {(account_id, entry_reference): holder for account_id, entry_reference, holder
                         in session.execute(union_all(linked, grouped))}
        # Triggers bump the revision with every change to accounts, transactions, metadata and transfers (0059).
        return tuple(session.execute(select(
            BudgetProjectionRevision.generation, BudgetProjectionRevision.revision,
        ).where(BudgetProjectionRevision.owner == self.owner)).one())

    def is_taken(self, transaction_key, receipt_id):
        """True when a group or another receipt holds this debit."""
        holder = self._holders.get(transaction_key)
        return holder is not None and holder != receipt_id

    def plausible_debits(self, session, invoice, receipt_date):
        # The whole document, so that a field used for matching can never be missing here.
        key = receipt_date, json.dumps(vars(invoice), sort_keys=True)
        if key not in self._found:
            self._found[key] = _plausible_debits(session, self.owner, invoice, receipt_date)
        return self._found[key]


def card_purchase_candidates(session, owner, invoice, *, received_date=None, include_receipt_id=None, matches=None):
    """Enumerate plausible debits, including reservations and uncorroborated Google debits."""
    if isinstance(received_date, date):
        received_date = received_date.isoformat()
    receipt_date = _bound_date(invoice.issue_date or received_date)
    if (not receipt_date or getattr(invoice, "document_kind", "invoice") not in ("invoice", "receipt")
            or getattr(invoice, "payment_method", None) in ("cash", "mixed")):
        return []
    matches = matches or CardMatches(session, owner)
    found = matches.plausible_debits(session, invoice, receipt_date)
    if not found or (include_receipt_id is not None and _receipt_in_group(session, owner, include_receipt_id)):
        return []
    return [CardCandidate(key, _CardCandidateBlock.OCCUPIED if isinstance(result, CardPurchase)
                          and matches.is_taken(key, include_receipt_id) else result) for key, result in found]


def match_card_purchase(session, owner, invoice, *, received_date=None, include_receipt_id=None, matches=None):
    """Return a purchase only when its sole plausible debit is available."""
    candidates = card_purchase_candidates(
        session, owner, invoice, received_date=received_date, include_receipt_id=include_receipt_id, matches=matches,
    )
    return candidates[0].available_purchase if len(candidates) == 1 else None


def still_matches_card(session, row, matches=None):
    """Only a receipt auto-confirmed by this matcher needs uniqueness/FX revalidation."""
    from .gmail_card_import import receipt_document

    document = receipt_document(row, fx_fields=read_receipt_conversion(session, row.owner, row.id))
    match = match_card_purchase(session, row.owner, document, include_receipt_id=row.id, matches=matches)
    return match is not None and (match.account_id, match.entry_reference) == (row.linked_account_id, row.linked_entry_ref)
