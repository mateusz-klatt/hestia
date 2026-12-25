"""Owner-private receipt persistence, exact bank matching and retention sweeps."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
import hashlib
import hmac
from itertools import chain
import json
import logging
import math
import os
import re
from types import SimpleNamespace
import uuid
from zoneinfo import ZoneInfo

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import and_, case, delete, exists, func, literal, literal_column, or_, select, text, tuple_, union_all
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import aliased

from .. import authz
from ..alarm import _begin_immediate_or_fail
from ..db import (AppMeta, BudgetAccount as Account, BudgetAccountDisplay as AccountDisplay,
                  BudgetAnalyticsAudit as Audit, BudgetConnection as Connection, BudgetReceipt as Receipt,
                  BudgetReceiptDeviceToken as DeviceToken, BudgetReceiptLine as Line,
                  BudgetReceiptLinkGroup as ReceiptLinkGroup, BudgetReceiptLinkMember as ReceiptLinkMember,
                  BudgetShop as Shop,
                  BudgetTransaction as Transaction, BudgetTransactionMetadata as TransactionMetadata,
                  BudgetTransferLeg as Leg, McpReceiptSubmission as Submission, _is_sqlite_contention)
from .account_label import label_candidates
from .analytics_core import _parts, AnalyticsError, canonical_money, compare_money, financial_fingerprint, negate_money, parse_row_keys, sum_money
from .delegated_audit import MATCH_READ, record_delegated_read
from .device_token import (DeviceTokenError, _issued_mask, _legacy_bearer_allowed, _live_device_mask,
                           update_issued_permissions, write_device_audit)
from .gmail_address import canonical_domain
from .ingress_credential import bound_credential, verify_bound_credential, verify_request_binding
from .gmail_config import normalize_card_accounts
from .gmail_payment import _payee_key, bank_payee_texts, bank_ref_tokens, canonical_gateway
from .gmail_store import (GATEWAY_REF_DOMAIN, PAYMENT_PAYEE_DOMAIN, _payment_order_key, _payment_payee_key,
                          _payment_strong_order_key,
                          digest, receipt_ref_hmacs,
                          retain_imports, tombstone_receipt)
from .receipt_bank_text import suggestion_texts
from .receipt_fx import (accepted_fx_details, fx_candidate, fx_link_evidence, is_pln_debit, receipt_conversion_fields,
                         write_receipt_conversion)
from .receipt_group_solver import MAX_GROUP_POOL, MAX_GROUP_PROPOSALS, find_receipt_groups
from .receipt_match_rules import (MIN_DOCUMENT_ID_LENGTH, debit_in_round_up_window, has_exact_debit_peer, invoice_number_pattern,
                                  remittance_has_invoice_number, round_up_card_debit, rounded_up_candidates, rounding_delta,
                                  stored_rounding_delta, withdraws_cash)
from .receipt_parser import (GATEWAY_PHRASE_TOKENS, GATEWAY_TOKENS, _IBAN_COUNTRY_SPECS, _IBAN_MAX, _IBAN_MIN,
                             _REMOVED, _STOP_TOKENS,
                             CONFIRMED_TEXT_TTL_SECONDS, MAX_RECEIPT_LINES, PAYMENT_METHODS, RECEIPT_DRAFT_TTL_SECONDS,
                             ReceiptError, SubmissionRefusedError, _iban_checksum, chain_for,
                             contains_gateway_marker, merchant_score_groups,
                             merchant_tokens, merchant_word_tokens, normalize_shop_name, parse_receipt,
                             redact_digit_field, strip_legal_forms, valid_nip, validate_confirm,
                             validate_confirm_line_totals, validate_draft)
from .receipt_reconcile import (_fingerprint, _payload_party_name, audit_payload, bank_category_code,
                                entry_reference_digest, evidence_json,
                                erase_receipt_audit, group_audit_payload, group_link_evidence, link_evidence,
                                resolved_party_names, resolved_party_names_from_metadata, transaction_party_names,
                                write_audit, write_group_audit)
from .receipt_similar_amount import SIMILAR_AMOUNT_RULE, similar_amount_candidates
from .views import BudgetHTTPStore

# Live drafts within RECEIPT_DRAFT_TTL_SECONDS.
MAX_DRAFTS = 100
MAX_ACTOR_DRAFTS = 20
SUBMISSION_TTL_SECONDS = 7 * 86400
_FINGERPRINT_KEY = "mcp_receipt_fingerprint_key"
MAX_SUBMISSIONS = 500  # per client, actor and ledger within SUBMISSION_TTL_SECONDS
OWNER_DRAFT_RESERVE = 5
MAX_CANDIDATES = 100
_SUGGESTION_WINDOW_DAYS = 2
_WARSAW = ZoneInfo("Europe/Warsaw")
_EVIDENCE_PAYEE_HOST_WINDOW_DAYS = 3
_INVOICE_EARLY_DAYS = 1
_INVOICE_DUE_GRACE_DAYS = 14
_MAX_INVOICE_PEER_WINDOW_DAYS = 120
_BANK_DATE_FIELDS = ("transaction_date", "booking_date", "value_date")
MAX_GROUP_TX_CANDIDATES = 10
MAX_GROUP_SPAN_DAYS = 14
_GROUP_STRENGTH_ORDER = {"id": 0, "nip": 1, "distinctive": 2, "generic": 3, "none": 4}
_CUR3 = re.compile(r"[A-Z]{3}\Z", re.ASCII)
_OCR_SOURCES = ("local_ocr", "photo", "cloud_ai")
_SHOP_NAME_CONFIRMED = "shop_name_confirmed"
_RECEIPT_STATUSES = ("draft", "confirmed", "needs_review", "imported")


class ReceiptGroupError(ReceiptError):
    """Group-specific receipt error preserving ReceiptError handling across HTTP routes."""

    CODES = ReceiptError.CODES | {"budget_receipt_group_sum_mismatch"}

    def __init__(self, code="budget_receipt_group_sum_mismatch", status=400):
        if code not in self.CODES:
            super().__init__(code, status)
            return
        self.code = code
        self.status = status if type(status) is int and status in (400, 404, 409, 413, 503) else 400
        ValueError.__init__(self, self.code)
CURSOR_TTL_SECONDS = 900
MAX_CURSOR_CHARS = 8192
_CURSOR_DOMAIN = b"hestia/budget/receipts/cursor/v1"
_CANDIDATE_DOMAIN = b"hestia/budget/receipts/candidate/v1"
_TOKEN_INFO = b"hestia/budget/receipts/candidate-token/v1"
_EVIDENCE_INFO = b"hestia/budget/receipts/evidence-mac/v1"
_TOKEN_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
_TOKEN_LIMIT = 4096
_MAX_ROW_ID = 2**63 - 1
_ROW_ID = literal_column("budget_transactions.rowid")
_ACTIVE_LINK = text("budget_receipts.status IN ('confirmed', 'needs_review')")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z", re.ASCII)
_MONTH = re.compile(r"[0-9]{4}-[0-9]{2}\Z", re.ASCII)
_SUMMARY_FIELDS = (
    "receipt_id", "shop_id", "chain_key", "raw_shop_name", "raw_nip", "receipt_kind", "receipt_date",
    "receipt_time", "total_amount", "currency", "payment_method", "status", "source_kind", "linked",
    "linked_account_id", "linked_entry_ref", "version", "created_at", "updated_at", "image_available",
    "image_expires_at", "raw_text_expires_at", "math_delta", "document_kind", "invoice_number", "due_date",
    "import_expires_at", "forwarded_manually", "forwarded_sender_domain",
    "gateway", "gateway_status", "fee_amount", "payee_host", "evidence_for_receipt_id", "has_document",
    "card_last4",
)


def _json(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError
            result[key] = value
        return result

    def constant(_value):
        raise ValueError

    return json.loads(raw, object_pairs_hook=unique, parse_constant=constant)


def _valid_date(value):
    try:
        return isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _shift_clamped(day, days):
    if days >= 0:
        return date.max if (date.max - day).days < days else day + timedelta(days=days)
    return date.min if (day - date.min).days < -days else day + timedelta(days=days)


def _match_date_bounds(target, *, document_kind=None, due_date=None, invoice_id=False):
    if document_kind == "invoice":
        due = date.fromisoformat(due_date) if _valid_date(due_date) else target
        start = _shift_clamped(target, -3 if invoice_id else -_INVOICE_EARLY_DAYS)
        end = _shift_clamped(due, 120) if invoice_id else _shift_clamped(max(due, target), _INVOICE_DUE_GRACE_DAYS)
    else:
        start = _shift_clamped(target, -4)
        end = _shift_clamped(target, 4)
    return start, end


def _indexed_payload_date(key):
    """Match migration 0038. The table qualifier is required in the query and omitted in the index."""
    return literal_column(
        "(CASE WHEN json_valid(budget_transactions.payload_json) "
        f"THEN json_extract(budget_transactions.payload_json, '$.{key}') END)"
    )


def _indexed_date_probe(account_ids, ranges=(), *, per_key=None):
    """Collect row IDs with one 0038 expression-index probe per date field and range.

    The caller's rowid IN lookup deduplicates hits across dates and ranges.
    """
    if per_key is None:
        per_key = {key: ranges for key in _BANK_DATE_FIELDS}
    ids = list(account_ids)
    arms = []
    for key, key_ranges in per_key.items():
        expr = _indexed_payload_date(key)
        for start, end in key_ranges:
            arms.append(select(_ROW_ID).select_from(Transaction).where(
                Transaction.account_id.in_(ids),
                expr.between(start.isoformat(), end.isoformat()),
            ))
    return union_all(*arms)


def _indexed_date_exists(session, account_ids, start, end):
    """True when any indexed date for these accounts falls inside the inclusive range."""
    table = Transaction.__table__
    ids = list(account_ids)
    arms = []
    for key in _BANK_DATE_FIELDS:
        day = _indexed_payload_date(key)
        arms.append(select(literal(1)).where(
            table.c.account_id.in_(ids),
            day.between(start, end),
            # The modifier forces SQLite to normalize impossible calendar dates.
            func.date(day, "+0 days") == day,
        ))
    return session.scalar(select(union_all(*arms).exists()))


def _with_transaction_metadata(query, owner):
    return query.outerjoin(TransactionMetadata, and_(
        TransactionMetadata.account_id == Transaction.account_id,
        TransactionMetadata.entry_reference == Transaction.entry_reference,
        TransactionMetadata.owner == owner,
    )).add_columns(TransactionMetadata)


def _date_distance(payload, receipt_date, *, document_kind=None, due_date=None, invoice_id=False):
    if not _valid_date(receipt_date):
        return None
    target = date.fromisoformat(receipt_date)
    start, end = _match_date_bounds(target, document_kind=document_kind, due_date=due_date, invoice_id=invoice_id)
    distances = [abs((tx_date - target).days)
                 for value in map(payload.get, _BANK_DATE_FIELDS)
                 if _valid_date(value) and start <= (tx_date := date.fromisoformat(value)) <= end]
    return min(distances) if distances else None


def _receipt_bank_distance(payload, row):
    return _date_distance(payload, row.receipt_date, document_kind=getattr(row, "document_kind", None),
                          due_date=getattr(row, "due_date", None))


def _in_exact_suggestion_window(row, bank_distance):
    return bank_distance is not None and (
        bank_distance <= _SUGGESTION_WINDOW_DAYS or getattr(row, "document_kind", None) == "invoice"
    )


def _exact_claimable(payload, row, amount, total, *, id_fee_total=None, invoice_pattern=None, late_id_hit=False):
    """Return the regular distance, effective distance and invoice-ID flag for an eligible match."""
    if amount != total and amount != id_fee_total:
        return None
    distance = _receipt_bank_distance(payload, row)
    if amount == total and (
        (invoice_pattern is not None and remittance_has_invoice_number(invoice_pattern, payload))
        or (distance is None and late_id_hit)
    ):
        wide_distance = _date_distance(
            payload, row.receipt_date, document_kind=getattr(row, "document_kind", None),
            due_date=getattr(row, "due_date", None), invoice_id=True,
        )
        if wide_distance is not None:
            return distance, wide_distance, True
    return (distance, distance, False) if distance is not None else None


_TX_DIGIT_RUN_RE = re.compile(r"[0-9]+(?:[\s/.\-\u2010-\u2015]+[0-9]+)*")
_TOKEN_SPAN_RE = re.compile(r"[A-Za-z0-9]+")
_IBAN_PREFIX_RE = re.compile(r"[A-Za-z]{2}[0-9]{2}")
_EXCLUDED_NIP_PREFIX_RE = re.compile(
    r"(?<![a-z0-9])(?:nr|faktura|fv|invoice|no)(?![a-z0-9])[\s:/.\-#\u2010-\u2015]*\Z",
    re.IGNORECASE | re.ASCII,
)
_STRICT_NIP_LABEL_RE = re.compile(
    r"(?:(?<![a-z0-9])/nip/"
    r"|(?<![a-z0-9])(?:nip(?:[\s:/.\-]+pl)?|vat(?:[\s:/.\-]+pl|[\s-]+id)|tax\s+id)(?![a-z0-9]))"
    r"[\s:/.\-\u2010-\u2015]*\Z",
    re.IGNORECASE | re.ASCII,
)
_GATEWAY_DOMAINS = frozenset({
    "przelewy24.pl", "p24.pl", "paypro.pl", "autopay.pl", "bluemedia.pl", "tpay.com",
    "paynow.pl", "dotpay.pl", "stripe.com", "paypal.com", "paypal.pl", "adyen.com", "klarna.com",
    "eservice.com.pl", "polcard.pl", "ecard.pl", "cashbill.pl", "hotpay.pl", "imoje.pl",
})


def _is_gateway_domain(domain):
    if not isinstance(domain, str):
        return False
    cleaned = domain.strip().lower().rstrip(".")
    if "." not in cleaned:
        return False
    if any(cleaned == root or cleaned.endswith("." + root) for root in _GATEWAY_DOMAINS):
        return True
    labels = cleaned.split(".")
    return any(label in ("payu", "bluemedia") for label in labels[:-1])


def _is_gateway_receipt(session, row):
    if getattr(row, "gateway", None) is not None:
        return True
    row_id = getattr(row, "id", None)
    if row_id is not None and session.get(AppMeta, _payment_payee_key(row_id)) is not None:
        return True
    if contains_gateway_marker(getattr(row, "raw_shop_name", None)):
        return True
    return any(
        _is_gateway_domain(getattr(row, field, None))
        for field in ("forwarded_sender_domain", "sender_domain")
    )


def _payload_party_texts(payload):
    texts = []
    for key in ("creditor_name", "debtor_name"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            texts.append(value)
    for key in ("creditor", "debtor"):
        party = payload.get(key)
        if isinstance(party, dict) and isinstance(party.get("name"), str) and party["name"]:
            texts.append(party["name"])
    return texts


def _is_iban_candidate(compact):
    country_length, _ = _IBAN_COUNTRY_SPECS.get(compact[:2], (None, ""))
    return _IBAN_MIN <= len(compact) <= _IBAN_MAX and (
        len(compact) == country_length or _iban_checksum(compact)
    )


def _mask_iban_sequences(haystack):
    """Replace real IBAN sequences (15..34 chars matching country length or mod-97) with spaces.

    ``PL`` followed by exactly 10 digits is a Polish VAT ID, never an IBAN.
    """
    spans = list(_TOKEN_SPAN_RE.finditer(haystack))
    if not spans:
        return haystack
    chars = list(haystack)
    index = 0
    total = len(spans)
    while index < total:
        token = spans[index].group(0)
        start_pos = spans[index].start()
        if (start_pos > 0 and haystack[start_pos - 1] == "_") or _IBAN_PREFIX_RE.match(token) is None:
            index += 1
            continue
        if len(token) == 12 and token[:2].lower() == "pl" and token[2:].isdigit():
            index += 1
            continue
        compact = token.upper()
        saw_digits = any(ch.isdigit() for ch in compact[4:])
        matched_last = index if saw_digits and _is_iban_candidate(compact) else None
        last = index
        cursor = index + 1
        while cursor < total:
            gap = haystack[spans[last].end():spans[cursor].start()]
            if not gap or not all(ch in " -" for ch in gap):
                break
            nxt = spans[cursor].group(0)
            if len(compact) + len(nxt) > _IBAN_MAX:
                break
            if nxt.isalpha():
                if saw_digits or len(nxt) > 4:
                    break
            else:
                saw_digits = True
            compact += nxt.upper()
            last = cursor
            cursor += 1
            if saw_digits and _is_iban_candidate(compact):
                matched_last = last
        if matched_last is not None:
            for pos in range(spans[index].start(), spans[matched_last].end()):
                chars[pos] = " "
            index = matched_last + 1
            continue
        index += 1
    return "".join(chars)


def _matched_nip_prefix(text, match, nip):
    """Return ``(before_pl, start)`` if ``match`` is a boundary-valid non-doc hit for ``nip``."""
    start, end = match.span()
    before_pl = (
        start >= 2 and text[start - 2:start].lower() == "pl"
        and (start == 2 or not (text[start - 3].isalnum() or text[start - 3] == "_"))
    )
    if start > 0 and not before_pl and (text[start - 1].isalnum() or text[start - 1] == "_"):
        return None
    if end < len(text) and (text[end].isalnum() or text[end] == "_"):
        return None
    if re.sub(r"\D", "", match.group(0)) != nip:
        return None
    doc_prefix = text[:start - 2] if before_pl else text[:start]
    if _EXCLUDED_NIP_PREFIX_RE.search(doc_prefix) is not None:
        return None
    return before_pl, start


def _nip_match(nip, haystack):
    """Return ``(hit, labeled)`` extracting labeled NIPs before IBAN masking, then unlabeled after."""
    if not valid_nip(nip):
        return False, False
    for match in _TX_DIGIT_RUN_RE.finditer(haystack):
        matched = _matched_nip_prefix(haystack, match, nip)
        if matched is None:
            continue
        before_pl, start = matched
        if before_pl or _STRICT_NIP_LABEL_RE.search(haystack[:start]) is not None:
            return True, True
    masked = _mask_iban_sequences(haystack)
    for match in _TX_DIGIT_RUN_RE.finditer(masked):
        if _matched_nip_prefix(masked, match, nip) is not None:
            return True, False
    return False, False


def _nip_in_text(nip, haystack):
    return _nip_match(nip, haystack)[0]


def _subkey(material, info):
    """One HKDF-SHA256 key. A fresh instance, because derive() accepts one call."""
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(material)


def _line_dict(row):
    return {
        "line_no": row.line_no, "line_kind": row.line_kind, "raw_name": redact_digit_field(row.raw_name),
        "raw_name_key": redact_digit_field(row.raw_name_key), "ptu_code": row.ptu_code,
        "quantity": row.quantity, "raw_unit": redact_digit_field(row.raw_unit),
        "unit_price_raw": row.unit_price_raw,
        "gross_line_total": row.gross_line_total, "discount_amount": row.discount_amount,
        "net_line_total": row.net_line_total,
    }


_DIGEST_HEX = re.compile(r"[0-9a-f]{64}")


def _group_reservation(owner, account_id, entry_reference):
    # Both confirmed and needs_review groups reserve the transaction.
    return exists().where(
        ReceiptLinkGroup.owner == owner, ReceiptLinkGroup.account_id == account_id,
        ReceiptLinkGroup.entry_reference == entry_reference,
    )


def _group_evidence(owner, receipt_id):
    return exists().where(ReceiptLinkGroup.owner == owner, ReceiptLinkGroup.evidence_receipt_id == receipt_id)


def _receipt_grouped(owner, receipt_id):
    member = exists().where(ReceiptLinkMember.owner == owner, ReceiptLinkMember.receipt_id == receipt_id)
    return or_(member, _group_evidence(owner, receipt_id))


def _receipt_in_group(session, owner, receipt_id):
    return session.scalar(select(_receipt_grouped(owner, receipt_id)))


def _receipts_of_entries(owner, keys):
    """Ids of the receipts linked to any of these ``(account_id, entry_reference)``, alone or in a group."""
    group_entry = tuple_(ReceiptLinkGroup.account_id, ReceiptLinkGroup.entry_reference).in_(keys)
    return union_all(
        select(Receipt.id).where(
            Receipt.owner == owner, tuple_(Receipt.linked_account_id, Receipt.linked_entry_ref).in_(keys)),
        select(ReceiptLinkMember.receipt_id).join(ReceiptLinkGroup, and_(
            ReceiptLinkGroup.id == ReceiptLinkMember.group_id, ReceiptLinkGroup.owner == ReceiptLinkMember.owner,
        )).where(ReceiptLinkMember.owner == owner, group_entry),
        select(ReceiptLinkGroup.evidence_receipt_id).where(
            ReceiptLinkGroup.owner == owner, ReceiptLinkGroup.evidence_receipt_id.is_not(None), group_entry),
    )


def _group_links_for_receipts(session, owner, receipt_ids):
    if not receipt_ids:
        return {}
    participants = select(ReceiptLinkMember.receipt_id, ReceiptLinkMember.group_id).where(
        ReceiptLinkMember.owner == owner, ReceiptLinkMember.receipt_id.in_(receipt_ids),
    ).union_all(select(ReceiptLinkGroup.evidence_receipt_id, ReceiptLinkGroup.id).where(
        ReceiptLinkGroup.owner == owner, ReceiptLinkGroup.evidence_receipt_id.in_(receipt_ids),
    )).subquery()
    member_count = select(func.count()).where(
        ReceiptLinkMember.group_id == ReceiptLinkGroup.id, ReceiptLinkMember.owner == owner,
    ).correlate(ReceiptLinkGroup).scalar_subquery()
    rows = session.execute(select(participants.c.receipt_id, ReceiptLinkGroup, member_count).join(
        ReceiptLinkGroup, ReceiptLinkGroup.id == participants.c.group_id,
    ).where(ReceiptLinkGroup.owner == owner))
    return {receipt_id: (group, count) for receipt_id, group, count in rows}


def _seller_names_query(owner, nips):
    """Return at most one confirmed name and one registered name per NIP."""
    # Old confirmations lack the boolean. Use their audit time as a fallback.
    # A known link-only save has a false flag and does not change the ranking.
    valid_after = case((func.json_valid(Audit.after_json), Audit.after_json))
    latest_confirm_id = select(Audit.id).where(
        Audit.owner == Receipt.owner, Audit.subject_id == Receipt.id,
        Audit.subject_type == "receipt", Audit.action == "confirm",
        valid_after.is_not(None),
        func.json_extract(valid_after, "$." + _SHOP_NAME_CONFIRMED).is_not(False),
    ).order_by(Audit.changed_at.desc(), Audit.id.desc()).limit(1).correlate(Receipt).scalar_subquery()
    confirmation = aliased(Audit)
    confirmed_name = func.trim(Receipt.raw_shop_name)
    shop_name = func.trim(Shop.name)
    confirmed = select(
        Receipt.raw_nip.label("nip"), confirmed_name.label("name"), literal(0).label("source"),
        func.coalesce(confirmation.changed_at, Receipt.created_at).label("named_at"),
        confirmation.id.label("audit_id"), Receipt.id.label("id"),
    ).outerjoin(confirmation, confirmation.id == latest_confirm_id).where(
        Receipt.owner == owner, Receipt.status == "confirmed",
        Receipt.document_kind == "receipt", Receipt.source_kind.in_(_OCR_SOURCES), Receipt.raw_nip.in_(nips),
        confirmed_name.not_in(("", _REMOVED)),
    )
    registered = select(Shop.nip, shop_name, literal(1), Shop.updated_at, literal(None), Shop.id).where(
        Shop.owner == owner, Shop.nip.in_(nips), shop_name.not_in(("", _REMOVED)),
    )
    names = confirmed.union_all(registered).subquery()
    ranked = select(names.c.nip, names.c.name, names.c.source, func.row_number().over(
        partition_by=(names.c.nip, names.c.source),
        order_by=(names.c.audit_id.is_not(None).desc(), names.c.named_at.desc(), names.c.audit_id.desc(),
                  case((names.c.source == 0, names.c.id)).desc(), names.c.id),
    ).label("rank")).subquery()
    return select(
        ranked.c.nip,
        func.max(case((ranked.c.source == 0, ranked.c.name))).label("confirmed"),
        func.max(case((ranked.c.source == 1, ranked.c.name))).label("registered"),
    ).where(ranked.c.rank == 1).group_by(ranked.c.nip)


def _fingerprint_key(session):
    """The random key of the submission fingerprints: no session secret, which may be rotated."""
    row = session.get(AppMeta, _FINGERPRINT_KEY)
    if row is None:
        row = AppMeta(key=_FINGERPRINT_KEY, value=os.urandom(32).hex())
        session.add(row)
    return bytes.fromhex(row.value)


def _is_ocr_receipt(row):
    return row.document_kind == "receipt" and row.source_kind in _OCR_SOURCES


def _ocr_receipt_nip(row):
    if _is_ocr_receipt(row) and valid_nip(row.raw_nip):
        return row.raw_nip
    return None


def _display_shop_name(row, confirmed=None, registered=None):
    nip = _ocr_receipt_nip(row)
    if nip is None:
        return None
    for name in (confirmed, registered):
        safe_name = redact_digit_field(normalize_shop_name(name))
        if safe_name and safe_name != _REMOVED:
            return safe_name
    # With no raw name, chain_for uses only the existing exact NIP mapping.
    chain = chain_for(None, nip)
    return chain.title() if chain is not None else None


def _page_shop_names(session, owner, rows):
    nips = sorted({nip for row in rows if (nip := _ocr_receipt_nip(row)) is not None})
    if not nips:
        return {}
    return {nip: (confirmed, registered) for nip, confirmed, registered in session.execute(
        _seller_names_query(owner, nips),
    )}


def _detail_result(session, row, receipt, include_display_shop_name):
    if include_display_shop_name:
        names = _page_shop_names(session, row.owner, (row,))
        name = _display_shop_name(row, *names.get(row.raw_nip, (None, None)))
        if name is not None:
            receipt["display_shop_name"] = name
    return {"receipt": receipt}


def _positive_money(value):
    if not isinstance(value, str) or len(value) > 80:
        return None
    try:
        coeff, _scale = _parts(value)
        if coeff <= 0:
            return None
        return canonical_money(value)
    except AnalyticsError:
        return None


def _parse_fee(value):
    if value is None:
        return True, None
    if not isinstance(value, str) or len(value) > 80 or value.startswith("-"):
        return False, None
    try:
        canonical = canonical_money(value)
        return True, (None if canonical == "0" else canonical)
    except AnalyticsError:
        return False, None


def _receipt_preview(row):
    return SimpleNamespace(
        total_amount=row.total_amount, currency=row.currency, receipt_date=row.receipt_date,
        payment_method=row.payment_method, receipt_kind=row.receipt_kind,
        raw_shop_name=row.raw_shop_name, raw_nip=row.raw_nip,
        document_kind=row.document_kind, due_date=row.due_date, id=row.id,
        source_kind=row.source_kind, status=row.status,
        invoice_number=row.invoice_number,
        forwarded_sender_domain=row.forwarded_sender_domain,
        gateway=row.gateway, gateway_ref_hmac=row.gateway_ref_hmac, payee_host=row.payee_host,
        blik_ref_hmac=row.blik_ref_hmac, card_last4=row.card_last4,
        fee_amount=row.fee_amount, evidence_for_receipt_id=row.evidence_for_receipt_id,
        linked_account_id=row.linked_account_id, linked_entry_ref=row.linked_entry_ref,
    )


def _group_common_eligible(row, *, allow_imported):
    allowed_statuses = ("confirmed", "imported") if allow_imported else ("confirmed",)
    return (
        row.status in allowed_statuses
        and getattr(row, "evidence_for_receipt_id", None) is None
        and row.linked_account_id is None
        and row.payment_method not in ("cash", "mixed")
        and row.receipt_kind in ("purchase", "refund")
        and isinstance(row.currency, str) and bool(_CUR3.fullmatch(row.currency))
        and _valid_date(row.receipt_date)
        and _positive_money(row.total_amount) is not None
    )


def _group_member_eligible(row, *, allow_imported):
    return row.gateway is None and _group_common_eligible(row, allow_imported=allow_imported)


def _group_evidence_eligible(row, *, allow_imported):
    return row.gateway is not None and _group_common_eligible(row, allow_imported=allow_imported)


def _date_span_ok(rows):
    dates = [date.fromisoformat(item.receipt_date) for item in rows]
    return (max(dates) - min(dates)).days <= MAX_GROUP_SPAN_DAYS


def _merchant_tx_match(payload, creditor, debtor, *, direction, raw_nip, chain, groups,
                       generic_tokens, is_gateway, id_hit):
    remittance = payload.get("remittance_information")
    if not isinstance(remittance, list):
        remittance = []
    description = " ".join(value for value in remittance if isinstance(value, str))
    party_texts = _payload_party_texts(payload)
    counterparty = debtor if direction == "CRDT" else creditor
    haystack = fold_for_match(" ".join(part for part in (description, counterparty) if part))
    haystack_words = frozenset(merchant_word_tokens(haystack))
    nip_hit, nip_labeled = _nip_match(raw_nip, haystack)
    distinctive_score = sum(
        1 for group in groups if any(alias.issubset(haystack_words) for alias in group)
    )
    generic_score = sum(1 for token in generic_tokens if token in haystack_words)
    sole_generic_hit = not groups and len(generic_tokens) == 1 and generic_score > 0
    hit = nip_hit or distinctive_score > 0 or sole_generic_hit
    chain_group_hit = (
        chain is not None
        and any(alias.issubset(haystack_words) for alias in groups[0])
    )
    all_distinctive_hit = bool(groups) and distinctive_score == len(groups)
    bank_has_gateway = any(
        contains_gateway_marker(text)
        for text in (description, creditor, debtor, *party_texts)
    )
    if id_hit:
        strength = "id"
    elif is_gateway or bank_has_gateway:
        strength = "none"
    elif nip_labeled:
        strength = "nip"
    elif chain_group_hit or all_distinctive_hit:
        strength = "distinctive"
    elif generic_score > 0:
        strength = "generic"
    else:
        strength = "none"
    return {
        "hit": hit, "strength": strength, "nip_hit": nip_hit,
        "distinctive_score": distinctive_score, "generic_score": generic_score,
        "bank_has_gateway": bank_has_gateway, "haystack_words": haystack_words,
    }


_UNSET = object()
log = logging.getLogger("hestia.budget.receipt_store")
# Receipt view is enough to read the group. The masked payment is bank data, so a response that
# includes it re-checks match and ledger view as well (#415, #413).
_GROUP_PAYMENT_PERMISSIONS = frozenset({
    "budget.receipts.view", "budget.receipts.match", "budget.view",
})


def _short_account_label(bank_name, product, masked_suffix):
    base = (
        f"{bank_name} · {product}"
        if product and bank_name.casefold() not in product.casefold()
        else (product or bank_name)
    )
    return f"{base} ••{masked_suffix}" if masked_suffix else base


def _linked_transaction_summary(bank_name, product, masked_suffix, payload_json, group_amount, group_currency):
    if bank_name is None:
        return None
    try:
        payload = _json(payload_json)
        if not isinstance(payload, dict):
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        log.warning("budget_receipt_linked_tx_json_invalid")
        return None
    booking_date = next(
        (value for key in ("booking_date", "value_date", "transaction_date")
         if _valid_date(value := payload.get(key))),
        None,
    )
    raw_amount = payload.get("amount")
    amount = raw_amount if isinstance(raw_amount, str) and raw_amount else group_amount
    raw_currency = payload.get("currency")
    currency = raw_currency if isinstance(raw_currency, str) and _CUR3.fullmatch(raw_currency) else group_currency
    return {
        "account_label": _short_account_label(bank_name, product, masked_suffix),
        "booking_date": booking_date,
        "amount": amount,
        "currency": currency,
    }


def _linked_transactions_for_receipts(session, owner, receipt_ids):
    if not receipt_ids:
        return {}
    member = aliased(ReceiptLinkMember, name="m")
    group_member = aliased(ReceiptLinkGroup, name="gm")
    group_evidence = aliased(ReceiptLinkGroup, name="ge")
    tx = aliased(Transaction, name="tx")
    acct = aliased(Account, name="acct")
    conn = aliased(Connection, name="conn")
    display = aliased(AccountDisplay, name="disp")
    tx_account_id = func.coalesce(Receipt.linked_account_id, group_member.account_id, group_evidence.account_id)
    tx_entry_ref = func.coalesce(Receipt.linked_entry_ref, group_member.entry_reference, group_evidence.entry_reference)
    stmt = (
        select(
            Receipt.id,
            conn.bank_name,
            display.product,
            display.masked_suffix,
            tx.payload_json,
            func.coalesce(group_member.tx_amount, group_evidence.tx_amount),
            func.coalesce(group_member.currency, group_evidence.currency),
        )
        .outerjoin(member, and_(member.receipt_id == Receipt.id, member.owner == Receipt.owner))
        .outerjoin(group_member, and_(group_member.id == member.group_id, group_member.owner == Receipt.owner))
        .outerjoin(
            group_evidence,
            and_(
                group_evidence.evidence_receipt_id == Receipt.id,
                group_evidence.owner == Receipt.owner,
                group_evidence.evidence_receipt_id.is_not(None),
            ),
        )
        .outerjoin(tx, and_(tx.account_id == tx_account_id, tx.entry_reference == tx_entry_ref))
        .outerjoin(acct, and_(acct.id == tx.account_id, acct.owner == Receipt.owner))
        .outerjoin(conn, and_(conn.id == acct.connection_id, conn.owner == Receipt.owner))
        .outerjoin(display, display.account_id == acct.id)
        .where(Receipt.owner == owner, Receipt.id.in_(receipt_ids))
    )
    return {
        receipt_id: _linked_transaction_summary(
            bank_name, product, masked_suffix, payload_json, group_amount, group_currency,
        )
        for receipt_id, bank_name, product, masked_suffix, payload_json, group_amount, group_currency
        in session.execute(stmt)
    }


def _group_ref(group, member_count):
    return {
        "group_id": group.id, "group_status": group.status, "group_version": group.version,
        "member_count": member_count, "fee_amount": group.fee_amount,
        "evidence_receipt_id": group.evidence_receipt_id,
    }


def _device_group_member(row, names):
    return {
        "receipt_id": row.id,
        "raw_shop_name": redact_digit_field(row.raw_shop_name),
        "display_shop_name": _display_shop_name(row, *names.get(row.raw_nip, (None, None))),
        "receipt_date": row.receipt_date,
        "due_date": row.due_date,
        "total_amount": row.total_amount,
        "currency": row.currency,
        "receipt_kind": row.receipt_kind,
        "document_kind": row.document_kind,
    }


def _device_group_transaction(session, owner, group):
    transfer_leg = exists().where(
        Leg.account_id == Transaction.account_id, Leg.entry_reference == Transaction.entry_reference,
    )
    row = session.execute(
        select(Transaction, Connection.bank_name, AccountDisplay.product, AccountDisplay.masked_suffix)
        .join(Account, Account.id == Transaction.account_id)
        .join(Connection, Connection.id == Account.connection_id)
        .outerjoin(AccountDisplay, AccountDisplay.account_id == Account.id)
        .where(
            Transaction.account_id == group.account_id, Transaction.entry_reference == group.entry_reference,
            *_enabled_account_filters(owner, require_enabled_connection=True),
            ~transfer_leg,
        ),
    ).one_or_none()
    if row is None:
        return None
    transaction, bank_name, product, suffix = row
    if _fingerprint(transaction) != group.linked_fingerprint:
        return None
    return _linked_transaction_summary(
        bank_name, product, suffix, transaction.payload_json, group.tx_amount, group.currency,
    )


def _opt_payee_key(name):
    return _payee_key(name) if isinstance(name, str) and name else None


def _validate_group_candidates_values(values):
    if not isinstance(values, dict) or set(values) != {"receipt_id"} or not isinstance(values["receipt_id"], str):
        raise ReceiptError()
    return values["receipt_id"]


def _validate_group_link_values(values):
    if not isinstance(values, dict) or not {"link", "members"} <= set(values):
        raise ReceiptError()
    if set(values) - {"link", "members", "evidence_receipt_id", "evidence_expected_version", "fee_amount"}:
        raise ReceiptError()
    link = values["link"]
    if (not isinstance(link, dict)
            or set(link) != {"account_id", "entry_reference", "candidate_token"}
            or not all(isinstance(link[k], str) and link[k] for k in link)):
        raise ReceiptError()
    members = values["members"]
    if not isinstance(members, list) or not 2 <= len(members) <= 8:
        raise ReceiptError()
    seen = set()
    for item in members:
        if (not isinstance(item, dict) or set(item) != {"receipt_id", "expected_version"}
                or not isinstance(item["receipt_id"], str) or item["receipt_id"] in seen
                or type(item["expected_version"]) is not int or item["expected_version"] < 1):
            raise ReceiptError()
        seen.add(item["receipt_id"])
    ev_id = values.get("evidence_receipt_id")
    ev_ver = values.get("evidence_expected_version")
    if (ev_id is None) != (ev_ver is None):
        raise ReceiptError()
    if ev_id is not None and (not isinstance(ev_id, str) or ev_id in seen
                              or type(ev_ver) is not int or ev_ver < 1):
        raise ReceiptError()
    fee_ok, canonical_fee = _parse_fee(values.get("fee_amount"))
    if not fee_ok:
        raise ReceiptError()
    return link, members, ev_id, ev_ver, canonical_fee


def _validate_group_unlink_values(values):
    if (not isinstance(values, dict) or set(values) != {"group_id", "expected_version"}
            or type(values["expected_version"]) is not int or values["expected_version"] < 1):
        raise ReceiptError()
    group_id = values["group_id"]
    if not isinstance(group_id, str) or not _UUID.fullmatch(group_id):
        raise ReceiptError("budget_receipt_not_found", 404)
    return group_id, values["expected_version"]


def _parse_delete_values(values):
    if (not isinstance(values, dict)
            or not {"receipt_id", "expected_version"} <= set(values)
            or set(values) - {"receipt_id", "expected_version", "dissolve_group", "expected_group_version"}
            or type(values["expected_version"]) is not int or values["expected_version"] < 1):
        raise ReceiptError()
    dissolve_group = values.get("dissolve_group", False)
    expected_group_version = values.get("expected_group_version")
    if type(dissolve_group) is not bool:
        raise ReceiptError()
    if dissolve_group:
        if type(expected_group_version) is not int or expected_group_version < 1:
            raise ReceiptError()
    elif expected_group_version is not None:
        raise ReceiptError()
    return values["receipt_id"], values["expected_version"], dissolve_group, expected_group_version


def _fee_adjusted_total(total_amount, fee_amount):
    if fee_amount is None:
        return None
    total = Decimal(canonical_money(total_amount))
    fee = Decimal(canonical_money(fee_amount))
    if fee <= 0 or total <= fee:
        return None
    return canonical_money(format(total - fee, "f"))


def _evidence_amount_matches(source, target, amount, bank_amount):
    if amount == bank_amount:
        return True
    if source.gateway is not None:
        return False
    target_total = _positive_money(target.total_amount)
    if amount == target_total:
        return True
    if target.gateway is None or target.document_kind != "payment_confirmation" or target_total != bank_amount:
        return False
    fee = _positive_money(target.fee_amount)
    return fee is not None and sum_money((amount, fee)) == bank_amount


_BANK_GATEWAY_PHRASE_WORDS = frozenset(word for phrase in GATEWAY_PHRASE_TOKENS for word in phrase)
_EVIDENCE_PLATFORMS = (
    ("allegro",), ("bolt", "food"), ("deliveroo",), ("doordash",), ("glovo",),
    ("just", "eat"), ("pyszne",), ("uber", "eats"), ("ubereats",), ("wolt",),
)
_EVIDENCE_PROVIDER_WORDS = _BANK_GATEWAY_PHRASE_WORDS | {word for name in _EVIDENCE_PLATFORMS for word in name}
_EVIDENCE_ORDER_PLATFORM_LABELS = frozenset({"pyszne"})
_EVIDENCE_PAYEE_DENYLIST = GATEWAY_TOKENS | _EVIDENCE_PROVIDER_WORDS | {
    "".join(name) for name in (*GATEWAY_PHRASE_TOKENS, *_EVIDENCE_PLATFORMS)
} | {
    "google", "googlepay", "apple", "applepay", "amazon", "amazonpay", "microsoft",
    "meta", "facebook", "shopify", "ebay", "etsy", "aliexpress", "temu", "checkout",
}
_COUNTRY_DOMAIN_CATEGORIES = frozenset({"ac", "co", "com", "edu", "gov", "net", "org"})
_ATTACH_EVIDENCE = "attach_evidence"
_SECONDARY_BANK_FILLER_TOKENS = frozenset({
    "numer", "tytul", "tytulem", "data", "dnia", "kwota", "odbiorca", "nadawca",
    "identyfikator", "szczegoly", "rzecz", "reference", "transaction", "transakcji",
    "opt", "iu",
})
_SECONDARY_SHORT_FILLER = frozenset({
    "w", "z", "i", "u", "o", "do", "od", "na", "za", "po", "ze", "dla",
    "nr", "id", "pl", "sa", "eu", "bv", "ag", "ab", "oy", "as", "kft",
})


def _receipt_ref_targets(session, row) -> list[tuple[str, str, bool]]:
    targets: list[tuple[str, str, bool]] = []
    seen: set[tuple[str, str]] = set()
    gw_key = canonical_gateway(getattr(row, "gateway", None))
    if gw_key is not None:
        primary_hmac = getattr(row, "gateway_ref_hmac", None)
        for ref_hmac in sorted(receipt_ref_hmacs(session, row)):
            seen.add((gw_key, ref_hmac))
            targets.append((gw_key, ref_hmac, ref_hmac != primary_hmac))
    blik_hmac = getattr(row, "blik_ref_hmac", None)
    if isinstance(blik_hmac, str) and ("blik", blik_hmac) not in seen:
        targets.append(("blik", blik_hmac, False))
    return targets


def _secondary_payee_guard(row, counterparty, remit_texts, matched_ref_tokens) -> bool:
    chain = chain_for(row.raw_shop_name, row.raw_nip)
    groups, _ = merchant_score_groups(row.raw_shop_name, row.raw_nip)
    if not groups:
        return False
    description = " ".join(value for value in remit_texts if isinstance(value, str))
    bank_text = "\n".join(part for part in (description, counterparty) if part)
    evidence, remaining = bank_payee_texts(bank_text, matched_ref_tokens)
    bank_words = frozenset(merchant_word_tokens(evidence))
    distinctive_score = sum(1 for group in groups if any(alias.issubset(bank_words) for alias in group))
    chain_group_hit = chain is not None and any(alias.issubset(bank_words) for alias in groups[0])
    if not (chain_group_hit or distinctive_score == len(groups)):
        return False
    receipt_words = [
        tok for tok in merchant_word_tokens(row.raw_shop_name)
        if tok not in _STOP_TOKENS and not tok.isdigit()
    ]
    if chain is None and any(tok not in bank_words for tok in receipt_words):
        return False
    allowed = (
        set(merchant_tokens(row.raw_shop_name, row.raw_nip))
        | set(receipt_words)
        | _STOP_TOKENS
        | _BANK_GATEWAY_PHRASE_WORDS
        | _SECONDARY_BANK_FILLER_TOKENS
    )
    for tok in merchant_word_tokens(remaining):
        if tok.isdigit() or tok in allowed:
            continue
        if (len(tok) >= 4 and sum(1 for ch in tok if ch.isalpha()) >= 3) or (
            len(tok) < 4 and any(ch.isalpha() for ch in tok) and tok not in _SECONDARY_SHORT_FILLER
        ):
            return False
    return True


def _enabled_account_filters(owner, *, require_enabled_connection):
    filters = [Account.owner == owner, Connection.owner == owner, Account.enabled.is_(True)]
    if require_enabled_connection:
        filters.append(Connection.enabled.is_(True))
    return filters


def _enabled_account_ids(session, owner, *, require_enabled_connection):
    return set(session.scalars(select(Account.id).join(Connection).where(
        *_enabled_account_filters(owner, require_enabled_connection=require_enabled_connection),
    )))


def _eligible_transaction_account(owner, *, require_enabled_connection):
    # Keep account joins inside the correlated query so SQLite can drive the
    # ledger lookup from the date-probed row IDs.
    return select(Account.kind).join(Connection).where(
        Account.id == Transaction.account_id,
        *_enabled_account_filters(owner, require_enabled_connection=require_enabled_connection),
    ).correlate(Transaction)


def _payment_descriptors(value):
    words = merchant_word_tokens(value)
    names = set(GATEWAY_TOKENS.intersection(words))
    for phrase in (*GATEWAY_PHRASE_TOKENS, *_EVIDENCE_PLATFORMS):
        if any(words[index:index + len(phrase)] == phrase for index in range(len(words) - len(phrase) + 1)):
            names.add(" ".join(phrase))
    return {canonical_gateway(name) or name.replace(" ", "") for name in names}


def _merchant_domain_label(value):
    domain = canonical_domain((value or "").strip().rstrip("."))
    if domain is None:
        return None
    labels = domain.split(".")
    # Skip common second-level namespaces under country TLDs (e.g. com.pl, co.uk).
    if len(labels[-1]) == 2 and labels[-2] in _COUNTRY_DOMAIN_CATEGORIES:
        return labels[-3] if len(labels) >= 3 else None
    return labels[-2]


def _receipt_matches_merchant_label(row, label):
    if label == _merchant_domain_label(row.forwarded_sender_domain):
        return True
    if shop_label := _merchant_domain_label(strip_legal_forms(row.raw_shop_name)):
        return label == shop_label
    label_words = tuple(re.findall(r"[a-z0-9]+", label))
    shop_words = merchant_word_tokens(row.raw_shop_name)
    size = len(label_words)
    return any(shop_words[index:index + size] == label_words for index in range(len(shop_words) - size + 1))


def _gateway_merchant_label(source, target):
    if (source.gateway is None) == (target.gateway is None):
        return None
    gateway, merchant = (source, target) if source.gateway is not None else (target, source)
    label = _merchant_domain_label(gateway.payee_host)
    if label is None:
        return None
    if label not in _EVIDENCE_ORDER_PLATFORM_LABELS and (
        label.replace("-", "") in _EVIDENCE_PAYEE_DENYLIST
        or not merchant_tokens(label, None) - _EVIDENCE_PAYEE_DENYLIST
    ):
        return None
    return label if _receipt_matches_merchant_label(merchant, label) else None


def _shared_platform_payment_reference(session, source, target, source_order, target_order):
    # BLIK provenance is written only for labelled payment references of at least six digits.
    if source.blik_ref_hmac and source.blik_ref_hmac == target.blik_ref_hmac:
        return True
    if not source_order or source_order != target_order:
        return False
    # Legacy hashes can contain prose or come from duplicate inference. Each
    # receipt must have independently recorded a qualifying order reference.
    return session.scalar(select(func.count()).select_from(AppMeta).where(
        AppMeta.key.in_((_payment_strong_order_key(source.id), _payment_strong_order_key(target.id))),
        AppMeta.value == source_order,
    )) == 2


def _conflicting_strong_order_reference(session, source, target, source_order, target_order):
    if not source_order or not target_order or source_order == target_order:
        return False
    return session.scalar(select(func.count()).select_from(AppMeta).where(
        or_(
            and_(AppMeta.key == _payment_strong_order_key(source.id), AppMeta.value == source_order),
            and_(AppMeta.key == _payment_strong_order_key(target.id), AppMeta.value == target_order),
        ),
    )) == 2


def _matches_host_peer(peer, label):
    """Return whether an unlinked peer belongs to the given payee host label."""
    if peer.gateway is None:
        return _receipt_matches_merchant_label(peer, label)
    return _merchant_domain_label(peer.payee_host) == label


def _host_evidence_matches(session, owner, source, target, label, source_order, target_order, *, platform, now):
    if not _valid_date(target.receipt_date):
        return False
    if _conflicting_strong_order_reference(session, source, target, source_order, target_order):
        return False
    source_day, target_day = map(date.fromisoformat, (source.receipt_date, target.receipt_date))
    amount = canonical_money(source.total_amount)
    if platform:
        close_exact = abs((source_day - target_day).days) <= 1 and amount == _positive_money(target.total_amount)
        if not close_exact and not _shared_platform_payment_reference(session, source, target, source_order, target_order):
            return False

    # Reserve the host match against competing unlinked orders or confirmations near either document.
    first = _shift_clamped(min(source_day, target_day), -_EVIDENCE_PAYEE_HOST_WINDOW_DAYS).isoformat()
    last = _shift_clamped(max(source_day, target_day), _EVIDENCE_PAYEE_HOST_WINDOW_DAYS).isoformat()
    filters = [
        Receipt.owner == owner, Receipt.id.not_in((source.id, target.id)), Receipt.currency == source.currency,
        Receipt.receipt_kind == "purchase", Receipt.linked_account_id.is_(None),
        Receipt.evidence_for_receipt_id.is_(None), ~_receipt_grouped(owner, Receipt.id),
        Receipt.receipt_date.between(first, last),
        BudgetReceiptStore._not_expired_draft_clause(now),
    ]
    if source.gateway is None:
        filters.append(Receipt.gateway.is_(None))
    peers = session.scalars(select(Receipt).where(*filters))
    return not any(_positive_money(peer.total_amount) == amount and _matches_host_peer(peer, label)
                   for peer in peers)


def _evidence_seller_name(receipt):
    # Keep category words so that sibling sellers sharing one distinctive word stay distinct.
    words = frozenset(word.casefold() for word in merchant_word_tokens(receipt.raw_shop_name))
    return words - _EVIDENCE_PROVIDER_WORDS


def _trailing_hostless_evidence_matches(session, owner, source, target, amount, source_order, target_order, *, now):
    """Corroborate a merchant receipt outside the legacy date window for a gateway confirmation without a host."""
    if not _valid_date(target.receipt_date) or _conflicting_strong_order_reference(
        session, source, target, source_order, target_order,
    ):
        return False
    # Payment and order references carry no seller namespace, so the seller itself must match.
    seller = _evidence_seller_name(source)
    if (not merchant_tokens(source.raw_shop_name, source.raw_nip) - _EVIDENCE_PROVIDER_WORDS
            or seller != _evidence_seller_name(target)
            or (source.raw_nip and target.raw_nip and source.raw_nip != target.raw_nip)):
        return False
    source_day, target_day = map(date.fromisoformat, (source.receipt_date, target.receipt_date))
    first = _shift_clamped(min(source_day, target_day), -_EVIDENCE_PAYEE_HOST_WINDOW_DAYS).isoformat()
    last = _shift_clamped(max(source_day, target_day), _EVIDENCE_PAYEE_HOST_WINDOW_DAYS).isoformat()
    peers = session.scalars(select(Receipt).where(
        Receipt.owner == owner, Receipt.id.not_in((source.id, target.id)), Receipt.currency == source.currency,
        Receipt.receipt_kind == "purchase", Receipt.linked_account_id.is_(None),
        Receipt.evidence_for_receipt_id.is_(None), ~_receipt_grouped(owner, Receipt.id),
        Receipt.receipt_date.between(first, last),
        BudgetReceiptStore._not_expired_draft_clause(now),
    ))
    return not any(_positive_money(peer.total_amount) == amount and _evidence_seller_name(peer) == seller
                   for peer in peers)


def _related_evidence(source, target, payload, source_order, target_order, source_payee, target_payee, secret, *,
                      target_is_linked=True):
    source_invoice = (source.invoice_number or "").casefold()
    if (source_order and source_order == target_order) or (
        len(source_invoice) >= MIN_DOCUMENT_ID_LENGTH and source_invoice == (target.invoice_number or "").casefold()
        and re.search(r"\d", source_invoice)
    ):
        return True
    # A shared provider name is not evidence of a shared underlying merchant.
    source_tokens = merchant_tokens(source.raw_shop_name, source.raw_nip) - _EVIDENCE_PROVIDER_WORDS
    target_tokens = merchant_tokens(target.raw_shop_name, target.raw_nip) - _EVIDENCE_PROVIDER_WORDS
    if source_tokens & target_tokens:
        return True

    remittance = payload.get("remittance_information")
    bank_text = "\n".join(part for part in (
        *(remittance if isinstance(remittance, list) else ()),
        _payload_party_name(payload, "creditor"),
    ) if isinstance(part, str))
    bank_words = frozenset(merchant_word_tokens(bank_payee_texts(bank_text, set())[0]))
    for descriptor, merchant, merchant_words, payee, payment_is_linked in (
        (source, target, target_tokens, source_payee, False),
        (target, source, source_tokens, target_payee, target_is_linked),
    ):
        providers = _payment_descriptors(descriptor.raw_shop_name) | _payment_descriptors(descriptor.gateway)
        if not providers or not merchant_words:
            continue
        if payee and secret is not None and payee == digest(
            secret, PAYMENT_PAYEE_DOMAIN, _payee_key(merchant.raw_shop_name or ""),
        ):
            return True
        if (payment_is_linked or providers & _payment_descriptors(bank_text)) and merchant_words <= bank_words:
            return True
    return False


def _exact_debit_payload(owner, transaction, metadata, currency, total):
    try:
        payload = _json(transaction.payload_json)
        if (not isinstance(payload, dict) or payload.get("status") != "BOOK"
                or payload.get("currency") != currency
                or payload.get("credit_debit_indicator") != "DBIT"
                or canonical_money(payload.get("amount")) != total):
            return None
        fingerprint = financial_fingerprint(payload)
    except (AnalyticsError, ValueError, TypeError, RecursionError):
        return None
    if withdraws_cash(payload.get("remittance_information"), bank_category_code(metadata, owner, fingerprint)):
        return None
    return payload


DELEGATED_DELETE = "receipt_delegated_delete"


class BudgetReceiptStore(BudgetHTTPStore):
    # What ``receipt_mcp`` changes for assistants.
    _purges_on_read = True
    _hidden_sources = ()

    def __init__(self, sessions, *, clock, cursor_secret, device_id=None, actor=None,
                 ref_hmac_secret=None, card_accounts=None, extended_matching=True, similar_amount_matching=False,
                 candidate_texts=False, include_date_assumed=False):
        super().__init__(sessions, clock=clock, cursor_secret=cursor_secret)
        self._device_id = device_id
        self._session_actor = actor
        self._authenticated = device_id is not None or actor is not None  # an HTTP caller, not an internal job
        self.bound_owner = None  # the ledger ``_owner`` resolved, for later snapshots of the same request
        self._actor = None  # set by ``_owner``: the human caller for audit, or None for the owner's own browser
        self._match_allowed = False
        self._tx_summary_allowed = False
        self._extended_matching = extended_matching
        self._similar_amount_matching = similar_amount_matching
        self._candidate_texts = candidate_texts
        self._include_date_assumed = include_date_assumed
        self._ref_hmac_secret = ref_hmac_secret
        self._card_accounts = (
            normalize_card_accounts(card_accounts, allow_tuples=True) if card_accounts is not None else {}
        )
        self._receipt_cursor_key = hashlib.sha256(_CURSOR_DOMAIN + b"\0" + cursor_secret).digest()
        material = hashlib.sha256(_CANDIDATE_DOMAIN + b"\0" + cursor_secret).digest()
        self._token_key = _subkey(material, _TOKEN_INFO)
        self._evidence_key = _subkey(material, _EVIDENCE_INFO)

    def _owner(self, session, owner, permission=None, *, require_same_target=False, write=True):
        verify_bound_credential(session)  # a revoked session is 401 before the 403 target gates
        token = None
        actor = self._session_actor or owner
        if self._device_id is not None:
            token = session.get(DeviceToken, self._device_id)
            if token is None or token.owner != owner:
                raise DeviceTokenError(401, "device_token_invalid")
            if token.revoked_at is not None:
                raise DeviceTokenError(401, "device_token_revoked")
            if self._now() >= min(token.expires_at, token.hard_expires_at):
                raise DeviceTokenError(401, "device_token_expired")
            actor = token.actor or token.owner
            target = owner
        elif authz.policy_phase(session) == authz.POLICY_PHASE_LEGACY:
            target = owner
        else:
            target = authz.resolve_budget_target(session, actor)
            if target is None or (require_same_target and target != owner):
                raise DeviceTokenError(403, "budget_forbidden")
        super()._owner(session, target)
        self._session_actor = actor
        phase = authz.policy_phase(session)
        if phase == authz.POLICY_PHASE_LEGACY:
            permissions = authz.LEGACY_RECEIPT_PERMISSIONS
        elif token is not None and token.issued_permissions is None:
            if not _legacy_bearer_allowed(session, token):
                raise DeviceTokenError(403, "budget_forbidden")
            permissions = authz.LEGACY_RECEIPT_PERMISSIONS
        else:
            live = authz.effective_permissions(session, actor, owner=target)
            permissions = live
            if token is not None:
                issued = _issued_mask(token)
                allowed = _live_device_mask(issued, live, authz.effective_permissions(session, actor))
                permissions = allowed & live
                if not permissions:
                    raise DeviceTokenError(403, "budget_forbidden")
                if allowed != issued and write:
                    update_issued_permissions(session, token, allowed)
        credential = bound_credential()
        if credential is not None and credential.mcp_ceiling is not None:
            permissions = permissions & credential.mcp_ceiling
        if permission is not None and permission not in permissions:
            raise DeviceTokenError(403, "budget_forbidden")
        self._permissions = permissions
        self._match_allowed = "budget.receipts.match" in permissions
        self._tx_summary_allowed = (
            self._device_id is None
            and self._match_allowed
            and (phase == authz.POLICY_PHASE_LEGACY or "budget.view" in permissions)
        )
        # The #413 choke point: bound credential (device HMAC), exact ingress owner (a ledger changed
        # since ingress is a fixed 403, never the other ledger), and permission.
        verify_request_binding(session, target, permission)
        # Audit names the authenticated human caller on every write, plus the token id on device calls (#413).
        self._actor = actor if self._authenticated else None
        self.bound_owner = target
        return target

    def note_bank_text_read(self, operation):
        """Tell the owner that a device or another person has read what the bank calls their payments (#645)."""
        if self._device_id is not None or self._session_actor != self.bound_owner:
            record_delegated_read(self.sessions, owner=self.bound_owner, actor=self._session_actor,
                                  operation=operation, now=self._now(), device_id=self._device_id,
                                  subject_type=MATCH_READ, permission="budget.receipts.match")

    def _now(self):
        now = self.clock()
        if type(now) not in (int, float) or not math.isfinite(now) or now < 0:
            raise ReceiptError("budget_receipt_unavailable", 503)
        return now

    @classmethod
    def _owned(cls, session, owner, receipt_id, *, now=None):
        if not isinstance(receipt_id, str) or not _UUID.fullmatch(receipt_id):
            raise ReceiptError("budget_receipt_not_found", 404)
        row = session.get(Receipt, receipt_id)
        if (row is None or row.owner != owner or row.source_kind in cls._hidden_sources
                or (now is not None and cls._is_expired_draft(row, now))):
            raise ReceiptError("budget_receipt_not_found", 404)
        return row

    @staticmethod
    def _shop_id(session, owner, parsed):
        nip, chain = parsed.get("raw_nip"), parsed.get("chain_key")
        if nip is not None:
            row = session.scalar(select(Shop).where(Shop.owner == owner, Shop.nip == nip).order_by(Shop.id).limit(1))
            if row is not None:
                return row.id
        if chain is not None:
            row = session.scalar(select(Shop).where(Shop.owner == owner, Shop.chain_key == chain)
                                 .order_by(Shop.id).limit(1))
            if row is not None:
                return row.id
        return None

    @staticmethod
    def _math_delta(session, row):
        if row.total_amount is None or row.status == "imported":
            return None
        net = sum_money(session.scalars(select(Line.net_line_total).where(
            Line.receipt_id == row.id, Line.owner == row.owner)))
        return sum_money((net, negate_money(row.total_amount)))

    def _summary(self, session, row, *, group_link=None, linked_transaction=_UNSET, display_shop_name=None, now=None):
        shop = None if row.shop_id is None else session.get(Shop, row.shop_id)
        group = None if group_link is None else group_link[0]
        linked_account_id = row.linked_account_id if group is None else group.account_id
        linked_entry_reference = row.linked_entry_ref if group is None else group.entry_reference
        hide_expired_text = now is not None and self._is_expired_text(row, now)
        values = {
            "receipt_id": row.id, "shop_id": row.shop_id, "chain_key": None if shop is None else shop.chain_key,
            "raw_shop_name": redact_digit_field(row.raw_shop_name), "raw_nip": row.raw_nip,
            "receipt_kind": row.receipt_kind,
            "receipt_date": row.receipt_date, "receipt_time": row.receipt_time, "total_amount": row.total_amount,
            "currency": row.currency, "payment_method": row.payment_method, "status": row.status,
            "source_kind": row.source_kind, "linked": linked_account_id is not None,
            "linked_account_id": linked_account_id if self._match_allowed else None,
            "linked_entry_ref": entry_reference_digest(linked_entry_reference) if self._match_allowed else None,
            "version": row.version, "created_at": row.created_at, "updated_at": row.updated_at,
            "image_available": False if hide_expired_text else row.image_relpath is not None,
            "image_expires_at": None if hide_expired_text else row.image_expires_at,
            "raw_text_expires_at": None if hide_expired_text else row.raw_text_expires_at,
            "math_delta": self._math_delta(session, row),
            "document_kind": row.document_kind, "invoice_number": redact_digit_field(row.invoice_number),
            "due_date": row.due_date, "import_expires_at": row.import_expires_at,
            "forwarded_manually": bool(row.forwarded_manually),
            "forwarded_sender_domain": row.forwarded_sender_domain,
            "gateway": row.gateway, "gateway_status": row.gateway_status, "fee_amount": row.fee_amount,
            "payee_host": row.payee_host, "evidence_for_receipt_id": row.evidence_for_receipt_id,
            "has_document": row.gateway is None or row.evidence_for_receipt_id is not None or group is not None,
            "card_last4": row.card_last4,
        }
        summary = {key: values[key] for key in _SUMMARY_FIELDS}
        if group_link is not None:
            summary["link_group"] = _group_ref(*group_link)
        if linked_transaction is not _UNSET:
            summary["linked_transaction"] = linked_transaction
        if display_shop_name is not None:
            summary["display_shop_name"] = display_shop_name
        return summary

    def _detail(self, session, row, *, include_fx=False, now=None):
        lines = session.scalars(select(Line).where(Line.receipt_id == row.id, Line.owner == row.owner)
                                .order_by(Line.line_no))
        evidence = session.scalars(select(Receipt).where(
            Receipt.owner == row.owner, Receipt.evidence_for_receipt_id == row.id,
        ).order_by(Receipt.receipt_date, Receipt.id))
        payment_evidence = [{
            "receipt_id": item.id, "gateway": item.gateway, "gateway_status": item.gateway_status,
            "total_amount": item.total_amount, "fee_amount": item.fee_amount, "receipt_date": item.receipt_date,
        } for item in evidence]
        group_link = _group_links_for_receipts(session, row.owner, [row.id]).get(row.id)
        detail = {**self._summary(session, row, group_link=group_link, now=now),
                  "lines": [_line_dict(line) for line in lines],
                  "payment_evidence": payment_evidence}
        if self._include_date_assumed:
            detail["date_assumed"] = bool(row.date_assumed)
        if row.gmail_review_reason is not None and row.status == "needs_review":
            detail["review_reason"] = row.gmail_review_reason
        if self._extended_matching and self._match_allowed and row.status == "confirmed":
            delta = stored_rounding_delta(row.linked_evidence)
            if delta is not None:
                detail["rounding_delta"] = delta
        if include_fx and self._match_allowed and row.linked_evidence is not None:
            linked_fx = _json(row.linked_evidence).get("fx")
            if linked_fx is not None:
                detail["fx_link"] = accepted_fx_details(linked_fx)
        return detail

    @staticmethod
    def _expired_draft_clause(now):
        return and_(
            Receipt.status == "draft",
            or_(Receipt.raw_text_expires_at <= now, Receipt.created_at <= now - RECEIPT_DRAFT_TTL_SECONDS),
        )

    @staticmethod
    def _not_expired_draft_clause(now):
        return or_(
            Receipt.status != "draft",
            and_(
                Receipt.created_at > now - RECEIPT_DRAFT_TTL_SECONDS,
                or_(Receipt.raw_text_expires_at.is_(None), Receipt.raw_text_expires_at > now),
            ),
        )

    @staticmethod
    def _expired_text_clause(now):
        return and_(
            Receipt.status.in_(("confirmed", "needs_review")),
            Receipt.raw_ocr_text.is_not(None),
            Receipt.raw_text_expires_at.is_not(None),
            Receipt.raw_text_expires_at <= now,
        )

    @staticmethod
    def _is_expired_draft(row, now) -> bool:
        return row.status == "draft" and (
            row.created_at <= now - RECEIPT_DRAFT_TTL_SECONDS
            or (row.raw_text_expires_at is not None and row.raw_text_expires_at <= now)
        )

    @staticmethod
    def _is_expired_text(row, now) -> bool:
        return (
            row.status in ("confirmed", "needs_review")
            and row.raw_ocr_text is not None
            and row.raw_text_expires_at is not None
            and row.raw_text_expires_at <= now
        )

    @classmethod
    def _has_expired_rows(cls, session, owner, now) -> bool:
        return bool(session.scalar(select(exists().where(
            Receipt.owner == owner,
            or_(cls._expired_draft_clause(now), cls._expired_text_clause(now)),
        ))))

    @contextmanager
    def _read(self, owner, permission=None):
        with self.sessions() as session:
            session.execute(text("BEGIN"))
            authz.require_supported_policy_phase(session)
            self._owner(session, owner, permission, write=False)
            yield session

    @contextmanager
    def _read_with_opportunistic_purge(self, owner, permission):
        """Serve reads from a WAL ``BEGIN`` snapshot; opportunistically purge expired rows only when present."""
        with self.sessions() as session:
            session.execute(text("BEGIN"))
            resolved_owner = self._owner(session, owner, permission, write=False)
            now = self._now()
            if not self._purges_on_read or not self._has_expired_rows(session, resolved_owner, now):
                yield session, resolved_owner, now
                return
        with self.sessions() as prune_session:
            try:
                _begin_immediate_or_fail(prune_session)
                purged_owner = self._owner(
                    prune_session, resolved_owner, permission, require_same_target=True,
                )
                self._purge(prune_session, purged_owner, now)
                prune_session.commit()
            except OperationalError as err:
                prune_session.rollback()
                if not _is_sqlite_contention(err):
                    raise
        with self.sessions() as read_session:
            read_session.execute(text("BEGIN"))
            verified_owner = self._owner(
                read_session, resolved_owner, permission, require_same_target=True, write=False,
            )
            yield read_session, verified_owner, self._now()

    def _purge(self, session, owner, now):
        query = select(Receipt).where(self._expired_draft_clause(now))
        if owner is not None:
            query = query.where(Receipt.owner == owner)
        drafts = list(session.scalars(query))
        draft_count = 0
        for row in drafts:
            session.execute(delete(Line).where(Line.receipt_id == row.id, Line.owner == row.owner))
            erase_receipt_audit(session, row.owner, row.id)
            session.delete(row)
            draft_count += 1
        query = select(Receipt).where(self._expired_text_clause(now))
        if owner is not None:
            query = query.where(Receipt.owner == owner)
        text_count = 0
        for row in session.scalars(query):
            before = audit_payload(row, "text_purge")
            row.raw_ocr_text, row.raw_text_expires_at = None, None
            row.image_relpath, row.image_expires_at = None, None
            write_audit(session, row.owner, row, "text_purge", before, audit_payload(row, "text_purge"), now)
            text_count += 1
        return {"drafts_purged": draft_count, "raw_texts_purged": text_count}

    def purge_submissions(self):
        """Delete the MCP submission records that no longer protect against a retry."""
        with self.transaction() as session:
            session.execute(delete(Submission).where(Submission.created_at <= self._now() - SUBMISSION_TTL_SECONDS))

    def purge_expired(self, owner=None):
        with self.transaction() as session:
            if owner is not None:
                owner = self._owner(session, owner)
            now = self._now()
            retain_imports(session, owner, now)
            return self._purge(session, owner, now)

    @staticmethod
    def _live_drafts(owner, now):
        """Drafts the next :meth:`_purge` would keep."""
        return (Receipt.owner == owner, Receipt.status == "draft", Receipt.created_at > now - RECEIPT_DRAFT_TTL_SECONDS,
                or_(Receipt.raw_text_expires_at.is_(None), Receipt.raw_text_expires_at > now))

    def _check_draft_quota(self, session, owner, now):
        live = self._live_drafts(owner, now)
        drafts = session.scalar(select(func.count()).select_from(Receipt).where(*live))
        actor_drafts = session.scalar(select(func.count()).select_from(Receipt).where(
            *live, Receipt.submitted_by == self._session_actor))
        if (
            drafts >= MAX_DRAFTS
            or (self._session_actor != owner and actor_drafts >= MAX_ACTOR_DRAFTS)
            or (self._session_actor != owner and drafts >= MAX_DRAFTS - OWNER_DRAFT_RESERVE)
        ):
            raise ReceiptError("budget_receipt_quota_exceeded", 413)

    def _new_draft(self, session, owner, identifier, values, source_kind, now, *, date_assumed=False):
        row = Receipt(
            id=identifier, owner=owner, submitted_by=self._session_actor,
            shop_id=self._shop_id(session, owner, values),
            raw_shop_name=values["raw_shop_name"], raw_nip=values["raw_nip"],
            receipt_kind=values["receipt_kind"], receipt_date=values["receipt_date"],
            date_assumed=bool(date_assumed),
            receipt_time=values["receipt_time"], total_amount=values["total_amount"],
            currency=values["currency"], payment_method=values["payment_method"], status="draft",
            source_kind=source_kind, image_relpath=None, image_expires_at=None,
            raw_ocr_text=None, raw_text_expires_at=None,
            linked_account_id=None, linked_entry_ref=None, linked_fingerprint=None, version=1,
            created_at=now, updated_at=now,
        )
        session.add(row)
        session.flush()
        return row

    @staticmethod
    def _add_lines(session, owner, identifier, lines):
        for line in lines:
            session.add(Line(receipt_id=identifier, owner=owner, **line))
        session.flush()

    def add_draft(self, owner, values, *, client_id, idempotency_key=None, allow_duplicate=False):
        """Save a receipt an AI assistant read as a draft (the remote MCP ``receipt_add`` tool).

        Returns the request's own cleaned ``values``, the ``receipt_id``, whether this call ``created``
        it and whether it is still a ``draft``. A repeated ``idempotency_key`` returns the first result
        and writes nothing; one used on another ledger (the actor was reassigned) is refused. Retries are
        recognized only among the same client's and actor's own submissions
        (:class:`McpReceiptSubmission`), so the answer discloses nothing about any other receipt. Expired drafts are left to the retention sweep."""
        values = validate_draft(values)
        with self.transaction() as session:
            owner = self._owner(session, owner, "budget.receipts.add", require_same_target=True)
            now = self._now()
            caller = (Submission.client_id == client_id, Submission.actor == self._session_actor)
            recent = (*caller, Submission.created_at > now - SUBMISSION_TTL_SECONDS)
            here = (*recent, Submission.owner == owner)
            raw = json.dumps(values, sort_keys=True, ensure_ascii=True).encode("ascii")
            fingerprint = hmac.new(_fingerprint_key(session), raw, hashlib.sha256).hexdigest()
            key_hash = None if idempotency_key is None else hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
            if key_hash is not None:
                prior = session.scalar(select(Submission).where(*recent, Submission.key_hash == key_hash))
                if prior is not None:
                    if prior.owner != owner or prior.fingerprint != fingerprint:
                        raise SubmissionRefusedError("idempotency_key_reused")
                    draft = session.scalar(select(Receipt.id).where(Receipt.id == prior.receipt_id,
                                                                    *self._live_drafts(owner, now)))
                    return {"receipt_id": prior.receipt_id, "values": values, "created": False,
                            "draft": draft is not None}
            if not allow_duplicate and session.scalar(
                    select(Submission.id).where(*here, Submission.fingerprint == fingerprint).limit(1)) is not None:
                raise SubmissionRefusedError("possible_duplicate")
            if session.scalar(select(func.count()).select_from(Submission).where(*here)) >= MAX_SUBMISSIONS:
                raise SubmissionRefusedError("too_many_receipts")
            self._check_draft_quota(session, owner, now)
            identifier = str(uuid.uuid4())
            row = self._new_draft(session, owner, identifier, values, "cloud_ai", now)
            self._add_lines(session, owner, identifier, values["lines"])
            session.execute(delete(Submission).where(*caller, Submission.created_at <= now - SUBMISSION_TTL_SECONDS))
            session.add(Submission(client_id=client_id, actor=self._session_actor, owner=owner, key_hash=key_hash,
                                   fingerprint=fingerprint, receipt_id=identifier, created_at=now))
            write_audit(session, owner, row, "create", None,
                        {**audit_payload(row, "create", self._actor), "mcp_client": client_id}, now)
            return {"receipt_id": identifier, "values": values, "created": True, "draft": True}

    def parse_text(self, owner, text, *, source_kind="paste", include_fx=False, include_account_label=False):
        stored_kind = {"paste": "live_text", "local_ocr": "local_ocr"}.get(source_kind)
        if stored_kind is None:
            raise ReceiptError()
        parsed = parse_receipt(text)
        date_assumed = parsed["receipt_date"] is None
        if date_assumed:
            # Matching and saving both need a date. The reader sees this one in the draft and can correct it.
            parsed["receipt_date"] = datetime.fromtimestamp(self._now(), _WARSAW).date().isoformat()
        with self.sessions() as session:
            owner = self._owner(session, owner, "budget.receipts.add")
        identifier = str(uuid.uuid4())
        fx_fields = receipt_conversion_fields(text)
        if include_fx:
            candidates, no_bank_data = self._read_candidates(
                owner, parsed, receipt_id=identifier, fx_fields=fx_fields, include_fx=True,
            )
        else:
            candidates, no_bank_data = self._read_candidates(owner, parsed)
        with self.transaction() as session:
            self._owner(session, owner, "budget.receipts.add", require_same_target=True)
            now = self._now()
            self._purge(session, owner, now)
            self._check_draft_quota(session, owner, now)
            row = self._new_draft(session, owner, identifier, parsed, stored_kind, now, date_assumed=date_assumed)
            if self._match_allowed and candidates and candidates[0].get("match_rule") == "rounded_up":
                # A concurrent parse may have inserted a competing receipt since the read snapshot.
                candidates = self._candidates(
                    session, owner, row, parsed, include_fx=include_fx, fx_fields=fx_fields,
                )
                no_bank_data = False if candidates else self._no_bank_data(session, owner, row)
            self._add_lines(session, owner, identifier, parsed["lines"])
            write_receipt_conversion(session, owner, identifier, fx_fields)
            write_audit(session, owner, row, "create", None, audit_payload(row, "create", self._actor, token_id=self._device_id), now)
            detail = self._detail(session, row)
            if include_account_label:
                # Inside the draft transaction, so a failed lookup commits no draft.
                label_candidates(session, candidates)
        return {
            "receipt_id": identifier, "draft": detail,
            "candidates": candidates if self._match_allowed else [], "version": 1,
            **({"no_bank_data": no_bank_data} if self._match_allowed else {}),
        }

    def _read_candidates(self, owner, parsed, *, receipt_id=None, fx_fields=None, include_fx=False):
        """Match in a deferred read snapshot so the scan does not hold the writer lock.

        ``confirm`` re-checks the chosen link inside ``BEGIN IMMEDIATE``.
        """
        if not self._match_allowed:
            return [], False
        preview = SimpleNamespace(
            total_amount=parsed["total_amount"], currency=parsed["currency"],
            receipt_date=parsed["receipt_date"], payment_method=parsed["payment_method"],
            receipt_kind=parsed["receipt_kind"], raw_shop_name=parsed["raw_shop_name"],
            raw_nip=parsed["raw_nip"], document_kind=parsed.get("document_kind", "receipt"),
            due_date=parsed.get("due_date"), invoice_number=parsed.get("invoice_number"), id=receipt_id,
        )
        with self._read(owner, permission=None) as session:
            self._owner(session, owner, "budget.receipts.add", require_same_target=True)
            if not self._match_allowed:
                return [], False
            if include_fx:
                candidates = self._candidates(session, owner, preview, parsed, include_fx=True, fx_fields=fx_fields)
            else:
                candidates = self._candidates(session, owner, preview, parsed)
            no_bank_data = False if candidates else self._no_bank_data(session, owner, preview)
            return candidates, no_bank_data

    def _scope_accounts_for_rows(self, session, owner, rows, *, require_enabled_connection) -> tuple[set[str], bool]:
        enabled = _enabled_account_ids(session, owner, require_enabled_connection=require_enabled_connection)
        return self._card_account_scope(enabled, rows)

    def _card_account_scope(self, account_ids, rows) -> tuple[set[str], bool]:
        scoped = account_ids
        card_filtered = False
        for item in rows:
            card_last4 = getattr(item, "card_last4", None)
            if isinstance(card_last4, str) and card_last4 in self._card_accounts:
                scoped = scoped & set(self._card_accounts[card_last4])
                card_filtered = True
        return scoped, card_filtered

    def _scope_accounts(
        self, session, owner, row, *, for_group=False, require_enabled_connection=False,
    ) -> tuple[set[str], bool]:
        # A suffix alone cannot restrict 1:1 matching when the payment method is missing.
        rows = (row,) if row is not None and (for_group or row.payment_method is not None) else ()
        return self._scope_accounts_for_rows(
            session, owner, rows, require_enabled_connection=for_group or require_enabled_connection,
        )

    @staticmethod
    def _is_matchable(row) -> bool:
        return not (
            row.total_amount is None or row.currency is None or not _valid_date(row.receipt_date)
            or row.payment_method in ("cash", "mixed")
            or getattr(row, "evidence_for_receipt_id", None) is not None
        )

    def _no_bank_data(self, session, owner, row, *, for_group=False) -> bool:
        if not self._is_matchable(row):
            return False
        scope_accounts, card_filtered = self._scope_accounts(session, owner, row, for_group=for_group)
        if not scope_accounts:
            return False
        # On or before the receipt: bank data already covers this date.
        if _indexed_date_exists(session, scope_accounts, date.min.isoformat(), row.receipt_date):
            return False
        # Every dated row is later, which is the same answer as receipt_date < earliest.
        later = _shift_clamped(date.fromisoformat(row.receipt_date), 1).isoformat()
        if _indexed_date_exists(session, scope_accounts, later, date.max.isoformat()):
            return True
        return card_filtered

    def _unique_id_matches(self, session, owner, row, *, require_enabled_connection=False,
                           invoice_window=False) -> set[tuple[str, str]]:
        targets = _receipt_ref_targets(session, row)
        if self._ref_hmac_secret is None or not targets or not _valid_date(getattr(row, "receipt_date", None)):
            return set()
        transfer_leg = exists().where(
            Leg.account_id == Transaction.account_id, Leg.entry_reference == Transaction.entry_reference,
        )
        doc_kind = getattr(row, "document_kind", None)
        due = getattr(row, "due_date", None)
        date_bounds = _match_date_bounds(
            date.fromisoformat(row.receipt_date), document_kind=doc_kind, due_date=due, invoice_id=invoice_window,
        )
        account_ids = _enabled_account_ids(session, owner, require_enabled_connection=require_enabled_connection)
        # Receipt-linked and grouped transactions still count when testing ID uniqueness.
        query = select(Transaction).where(
            _ROW_ID.in_(_indexed_date_probe(account_ids, (date_bounds,))),
            _eligible_transaction_account(owner, require_enabled_connection=require_enabled_connection).exists(),
            Transaction.uncertain.is_(False), ~transfer_leg,
        )
        matches_by_target: dict[tuple[str, str, bool], set[tuple[str, str]]] = {target: set() for target in targets}
        tx_context: dict[tuple[str, str], tuple[str, list[str]]] = {}
        matched_sec_tokens: dict[tuple[str, str], set[str]] = {}
        counterparty_is_debtor = getattr(row, "receipt_kind", None) == "refund"
        for tx, metadata in session.execute(_with_transaction_metadata(query, owner)):
            try:
                payload = _json(tx.payload_json)
                if not isinstance(payload, dict) or payload.get("status") != "BOOK":
                    continue
                if _date_distance(
                    payload, row.receipt_date, document_kind=doc_kind, due_date=due, invoice_id=invoice_window,
                ) is None:
                    continue
                fingerprint = financial_fingerprint(payload)
                creditor, debtor = resolved_party_names_from_metadata(owner, payload, fingerprint, metadata)
            except (AnalyticsError, ValueError, TypeError, KeyError, RecursionError):
                continue
            remittance = payload.get("remittance_information")
            remit_texts = [value for value in remittance if isinstance(value, str)] if isinstance(remittance, list) else []
            texts = [t for t in (creditor, debtor, *remit_texts, *_payload_party_texts(payload)) if isinstance(t, str) and t]
            combined_text = "\n".join(texts)
            tx_key = (tx.account_id, tx.entry_reference)
            counterparty = debtor if counterparty_is_debtor else creditor
            for channel, target_hmac, is_secondary in targets:
                for tok in bank_ref_tokens(combined_text, channel):
                    if invoice_window and sum(char.isalnum() for char in tok) < MIN_DOCUMENT_ID_LENGTH:
                        continue
                    if hmac.compare_digest(digest(self._ref_hmac_secret, GATEWAY_REF_DOMAIN, tok), target_hmac):
                        matches_by_target[(channel, target_hmac, is_secondary)].add(tx_key)
                        if is_secondary:
                            tx_context[tx_key] = (counterparty, remit_texts)
                            matched_sec_tokens.setdefault(tx_key, set()).add(tok)
                        break
        unique_primary: set[tuple[str, str]] = set()
        unique_secondary: set[tuple[str, str]] = set()
        for (_ch, _hmac, is_secondary), tx_keys in matches_by_target.items():
            if len(tx_keys) == 1:
                (unique_secondary if is_secondary else unique_primary).update(tx_keys)
        for tx_key in unique_secondary - unique_primary:
            counterparty, remit_texts = tx_context[tx_key]
            if _secondary_payee_guard(row, counterparty, remit_texts, matched_sec_tokens[tx_key]):
                unique_primary.add(tx_key)
        return unique_primary

    @staticmethod
    def _candidate_rows(session, owner, *, include_receipt_id=None, require_enabled_connection=False,
                        filters=(), include_occupied=False, with_metadata=False, with_row_id=False, date_probe=None):
        # Confirmed and needs_review rows reserve a transaction. Re-issuing for one
        # needs_review receipt must still see that receipt's own reservation.
        held = [
            Receipt.owner == owner,
            Receipt.linked_account_id == Transaction.account_id,
            Receipt.linked_entry_ref == Transaction.entry_reference,
            # Match the partial index predicate so SQLite can look up a reservation by transaction.
            _ACTIVE_LINK,
            Receipt.linked_account_id.is_not(None),
            Receipt.linked_entry_ref.is_not(None),
        ]
        if include_receipt_id is not None:
            held.append(Receipt.id != include_receipt_id)
        active_link = exists().where(*held)
        transfer_leg = exists().where(
            Leg.account_id == Transaction.account_id, Leg.entry_reference == Transaction.entry_reference,
        )
        occupied = active_link | _group_reservation(owner, Transaction.account_id, Transaction.entry_reference)
        query = select(Transaction).where(Transaction.uncertain.is_(False), ~transfer_leg, *filters)
        if date_probe is None:
            account_kind = Account.kind
            query = query.join_from(Transaction, Account).join(Connection).where(
                *_enabled_account_filters(owner, require_enabled_connection=require_enabled_connection),
            )
        else:
            account = _eligible_transaction_account(owner, require_enabled_connection=require_enabled_connection)
            account_kind = account.scalar_subquery()
            query = query.where(_ROW_ID.in_(date_probe), account.exists())
        # Automatic card matching checks whether the only plausible transaction is free.
        # An already occupied debit must still count when two purchases look identical.
        if include_occupied:
            query = query.add_columns(account_kind, occupied)
            if with_row_id:
                query = query.add_columns(_ROW_ID)
        else:
            query = query.add_columns(_ROW_ID).where(~occupied)
        if with_metadata:
            query = _with_transaction_metadata(query, owner)
        return session.execute(query).all()

    def _other_exact_debits(self, session, owner, row, total, debit_key, ranges, include_receipt_id):
        account_ids = _enabled_account_ids(session, owner, require_enabled_connection=False)
        linked_key = (getattr(row, "linked_account_id", None), getattr(row, "linked_entry_ref", None))
        exact_debits = {}
        for tx, _, metadata in self._candidate_rows(
            session, owner, include_receipt_id=include_receipt_id, with_metadata=True,
            date_probe=_indexed_date_probe(account_ids, ranges),
        ):
            tx_key = (tx.account_id, tx.entry_reference)
            if tx_key in (debit_key, linked_key):
                continue
            payload = _exact_debit_payload(owner, tx, metadata, row.currency, total)
            if payload is not None:
                exact_debits[tx_key] = payload
        return exact_debits

    def _has_unlinked_exact_debit(self, session, owner, scoped, currency, total, start, end):
        for tx, _, metadata in self._candidate_rows(
            session, owner, with_metadata=True, date_probe=_indexed_date_probe(scoped, [(start, end)]),
        ):
            payload = _exact_debit_payload(owner, tx, metadata, currency, total)
            if payload is not None and any(
                _valid_date(val) and start <= date.fromisoformat(val) <= end
                for val in map(payload.get, _BANK_DATE_FIELDS)
            ):
                return True
        return False

    def _related_payment_evidence(self, session, owner, source, target, payload, source_order, target_order,
                                  source_payee, target_payee, *, within_legacy_window=True, target_is_linked=True,
                                  now=None):
        cutoff = self._now() if now is None else now
        label = _gateway_merchant_label(source, target)
        platform = label in _EVIDENCE_ORDER_PLATFORM_LABELS
        if platform or (label is not None and source.gateway is not None):
            return _host_evidence_matches(
                session, owner, source, target, label, source_order, target_order, platform=platform, now=cutoff,
            )
        return label is not None or (within_legacy_window and _related_evidence(
            source, target, payload, source_order, target_order, source_payee, target_payee, self._ref_hmac_secret,
            target_is_linked=target_is_linked,
        ))

    def _prefers_payment_confirmation(self, session, owner, row, peer, payload, bank_distance, *, now=None):
        if (row.document_kind != "payment_confirmation" or getattr(row, "source_kind", None) != "email"
                or row.status != "imported" or peer.source_kind != "email" or peer.status != "imported"
                or peer.document_kind == "invoice"):
            return False
        if peer.document_kind == "payment_confirmation" and (row.gateway is None or peer.gateway is not None):
            return False
        receipt_distance = abs((date.fromisoformat(row.receipt_date) - date.fromisoformat(peer.receipt_date)).days)
        if max(receipt_distance, bank_distance) > _SUGGESTION_WINDOW_DAYS:
            return False
        peer_order, row_order = _payment_order_key(peer.id), _payment_order_key(row.id)
        peer_payee, row_payee = _payment_payee_key(peer.id), _payment_payee_key(row.id)
        refs = dict(session.execute(select(AppMeta.key, AppMeta.value).where(
            AppMeta.key.in_((peer_order, row_order, peer_payee, row_payee)),
        )).all())
        return self._related_payment_evidence(
            session, owner, peer, row, payload, refs.get(peer_order), refs.get(row_order),
            refs.get(peer_payee), refs.get(row_payee), target_is_linked=False, now=now,
        )

    def _sole_debit_for_another_receipt(self, session, owner, row, total, debit_key, payload, include_receipt_id, *,
                                        now=None):
        cutoff = self._now() if now is None else now
        bank_dates = [date.fromisoformat(day) for day in map(payload.get, _BANK_DATE_FIELDS) if _valid_date(day)]
        receipt_ranges = [
            Receipt.receipt_date.between(
                _shift_clamped(day, -_SUGGESTION_WINDOW_DAYS).isoformat(),
                _shift_clamped(day, _SUGGESTION_WINDOW_DAYS).isoformat(),
            )
            for day in bank_dates
        ]
        invoice_start = _shift_clamped(min(bank_dates), -_INVOICE_DUE_GRACE_DAYS).isoformat()
        last_bank_day = max(bank_dates)
        invoice_end = _shift_clamped(last_bank_day, _INVOICE_EARLY_DAYS).isoformat()
        latest_due = _shift_clamped(last_bank_day, _MAX_INVOICE_PEER_WINDOW_DAYS).isoformat()
        invoice_dates = and_(Receipt.document_kind == "invoice", Receipt.receipt_date <= invoice_end)
        bounded_dates = or_(
            and_(Receipt.document_kind != "invoice", or_(*receipt_ranges)),
            and_(invoice_dates,
                 or_(Receipt.receipt_date >= invoice_start, Receipt.due_date >= invoice_start),
                 or_(Receipt.due_date.is_(None), Receipt.due_date <= latest_due)),
        )
        # Outlying due dates can still compete. Check them before probing the ledger for other peers.
        outlier_dates = and_(invoice_dates, Receipt.due_date > latest_due)
        peer_query = select(Receipt).where(
            Receipt.owner == owner, Receipt.id != getattr(row, "id", None), Receipt.currency == row.currency,
            Receipt.receipt_kind == "purchase", Receipt.linked_account_id.is_(None),
            Receipt.evidence_for_receipt_id.is_(None), ~_receipt_grouped(owner, Receipt.id),
            or_(Receipt.payment_method.is_(None), Receipt.payment_method.not_in(("cash", "mixed"))),
            self._not_expired_draft_clause(cutoff),
        )
        peers = chain.from_iterable(session.scalars(peer_query.where(dates)) for dates in (outlier_dates, bounded_dates))
        account_id, _ = debit_key
        purchase_debits = None
        skipped_peers = 0
        for peer in peers:
            if _positive_money(peer.total_amount) != total:
                continue
            distance = _receipt_bank_distance(payload, peer)
            if not _in_exact_suggestion_window(peer, distance):
                continue
            scope, _ = self._scope_accounts(session, owner, peer)
            if account_id not in scope:
                continue
            # Only one related imported document can safely yield to the payment confirmation.
            if self._prefers_payment_confirmation(session, owner, row, peer, payload, distance, now=cutoff):
                skipped_peers += 1
                if skipped_peers > 1:
                    return True
                continue
            # Another debit may be in this receipt's window or account scope only.
            if peer.document_kind == "invoice":
                bounds = _match_date_bounds(
                    date.fromisoformat(peer.receipt_date), document_kind="invoice", due_date=peer.due_date,
                )
                if (bounds[1] - bounds[0]).days > _MAX_INVOICE_PEER_WINDOW_DAYS:
                    return True
                exact_debits = self._other_exact_debits(session, owner, row, total, debit_key, [bounds], include_receipt_id)
            else:
                if purchase_debits is None:
                    # A peer and its other debit can each be two days apart.
                    days = 2 * _SUGGESTION_WINDOW_DAYS
                    ranges = [(_shift_clamped(day, -days), _shift_clamped(day, days)) for day in bank_dates]
                    purchase_debits = self._other_exact_debits(
                        session, owner, row, total, debit_key, ranges, include_receipt_id,
                    )
                exact_debits = purchase_debits
            for other_key, other_payload in exact_debits.items():
                if other_key[0] not in scope:
                    continue
                other_distance = _receipt_bank_distance(other_payload, peer)
                if _in_exact_suggestion_window(peer, other_distance):
                    break
            else:
                return True
        return False

    def _invoice_match_pattern(self, row):
        if self._extended_matching and getattr(row, "document_kind", None) == "invoice":
            return invoice_number_pattern(getattr(row, "invoice_number", None))
        return None

    def _candidates(self, session, owner, row, parsed, *, include_receipt_id=None, include_fx=False, fx_fields=None,
                    uncapped=False, now=None):
        cutoff = self._now() if now is None else now
        if (row.total_amount is None or row.currency is None or not _valid_date(row.receipt_date)
                or row.payment_method in ("cash", "mixed")
                or getattr(row, "evidence_for_receipt_id", None) is not None):
            return []
        receipt_id = getattr(row, "id", None)
        if receipt_id is not None and _receipt_in_group(session, owner, receipt_id):
            return []
        try:
            total = canonical_money(row.total_amount)
            fee_adjusted = _fee_adjusted_total(row.total_amount, getattr(row, "fee_amount", None))
        except AnalyticsError:
            return []
        scope_accounts, _ = self._scope_accounts(session, owner, row)
        if not scope_accounts:
            return []
        unique_id_txs = self._unique_id_matches(session, owner, row)
        fx_accounts = self._scope_accounts(
            session, owner, row, require_enabled_connection=True,
        )[0] if include_fx else ()
        doc_kind = getattr(row, "document_kind", None)
        due = getattr(row, "due_date", None)
        invoice_pattern = self._invoice_match_pattern(row)
        late_id_txs = set()
        target = date.fromisoformat(row.receipt_date)
        regular_bounds = _match_date_bounds(target, document_kind=doc_kind, due_date=due)
        bounds = [regular_bounds]
        if invoice_pattern is not None:
            late_id_txs = self._unique_id_matches(session, owner, row, invoice_window=True)
            bounds.append(_match_date_bounds(target, document_kind=doc_kind, due_date=due, invoice_id=True))
        direction = "CRDT" if row.receipt_kind == "refund" else "DBIT"
        shop_name = normalize_shop_name(row.raw_shop_name)
        chain = chain_for(row.raw_shop_name, row.raw_nip)
        groups, generic_tokens = merchant_score_groups(row.raw_shop_name, row.raw_nip)
        receipt_is_gateway = _is_gateway_receipt(session, row)
        linked_key = (getattr(row, "linked_account_id", None), getattr(row, "linked_entry_ref", None))
        ranked, fx_ranked = [], []
        nearby_exact_count = 0
        exact_in_round_up_window = False
        weak_candidate = None
        for transaction, tx_row_id, metadata in self._candidate_rows(
            session, owner, include_receipt_id=include_receipt_id,
            date_probe=_indexed_date_probe(scope_accounts, bounds),
            with_metadata=True,
        ):
            tx_key = (transaction.account_id, transaction.entry_reference)
            id_hit = tx_key in unique_id_txs
            try:
                payload = _json(transaction.payload_json)
                if (not isinstance(payload, dict) or payload.get("status") != "BOOK"
                        or payload.get("credit_debit_indicator") != direction):
                    continue
                cross_currency = payload.get("currency") != row.currency
                if cross_currency and transaction.account_id not in fx_accounts:
                    continue
                tx_amount = canonical_money(payload.get("amount"))
                if cross_currency:
                    bank_distance = _receipt_bank_distance(payload, row)
                    if bank_distance is None:
                        continue
                    distance, invoice_id_hit = bank_distance, False
                else:
                    claim = _exact_claimable(
                        payload, row, tx_amount, total, id_fee_total=fee_adjusted if id_hit else None,
                        invoice_pattern=invoice_pattern, late_id_hit=tx_key in late_id_txs,
                    )
                    if claim is None:
                        continue
                    bank_distance, distance, invoice_id_hit = claim
            except (AnalyticsError, ValueError, TypeError, KeyError, RecursionError):
                continue
            try:
                fingerprint = financial_fingerprint(payload)
            except AnalyticsError:
                continue
            # A person can still choose a withdrawal by hand, so a link to one stays visible.
            if direction == "DBIT" and tx_key != linked_key and withdraws_cash(
                payload.get("remittance_information"), bank_category_code(metadata, owner, fingerprint),
            ):
                continue
            exact_debit = not cross_currency and direction == "DBIT" and tx_amount == total and tx_key != linked_key
            if exact_debit and _in_exact_suggestion_window(row, bank_distance):
                nearby_exact_count += 1
            if exact_debit and debit_in_round_up_window(payload, target):
                exact_in_round_up_window = True
            try:
                creditor, debtor = resolved_party_names_from_metadata(owner, payload, fingerprint, metadata)
                evidence = link_evidence(
                    owner, transaction.account_id, transaction.entry_reference, payload,
                    shop_name, row.raw_nip, creditor, fingerprint, debtor=debtor)
                fx = pln_match = None
                if cross_currency:
                    suggestion = fx_candidate(session, owner, row, transaction, payload, fingerprint,
                                              receipt_fields=fx_fields)
                    if suggestion is None:
                        continue
                    fx, deviation, published_mid, pln_match = suggestion
                    # Bulk preview still counts FX evidence as a reason not to offer an automatic link.
                    if not uncapped and is_pln_debit(payload) and has_exact_debit_peer(
                        self, session, owner, row, transaction, payload, tx_amount, now=cutoff,
                    ):
                        continue
                    evidence["fx"] = fx_link_evidence(row, fx, published_mid)
                token = self._candidate_token(
                    evidence, transaction.account_id, tx_row_id, id_match=id_hit and not invoice_id_hit and not cross_currency,
                    rule="invoice_id" if invoice_id_hit else None, fx=cross_currency,
                )
            except (AnalyticsError, ValueError, TypeError, RecursionError):
                continue
            match = _merchant_tx_match(
                payload, creditor, debtor, direction=direction, raw_nip=row.raw_nip,
                chain=chain, groups=groups, generic_tokens=generic_tokens,
                is_gateway=receipt_is_gateway, id_hit=id_hit or invoice_id_hit,
            )
            hit, strength = match["hit"], match["strength"]
            nip_hit = match["nip_hit"]
            distinctive_score = match["distinctive_score"]
            generic_score = match["generic_score"]
            gateway_evidence = receipt_is_gateway and match["bank_has_gateway"]
            merchant_evidence = hit or generic_score > 0
            if strength == "none" and receipt_is_gateway and (
                distance <= _SUGGESTION_WINDOW_DAYS if gateway_evidence else merchant_evidence
            ):
                # Generic is the existing manual suggestion strength for supporting text evidence.
                strength = "generic"
            is_current_link = tx_key == linked_key
            candidate = {
                "account_id": transaction.account_id,
                "entry_reference": entry_reference_digest(transaction.entry_reference),
                "amount": tx_amount, "currency": payload["currency"],
                "credit_debit_indicator": direction,
                "transaction_date": evidence["transaction_date"],
                "booking_date": evidence["booking_date"], "value_date": evidence["value_date"],
                "merchant_token_hit": hit, "match_strength": strength, "date_distance": distance,
                "candidate_token": token,
                **self._bank_texts(payload, debtor if direction == "CRDT" else creditor),
            }
            if fx is not None:
                candidate["fx"] = fx
                candidate["match_strength"] = (
                    "ambiguous" if fx["conflicting"] else "medium" if fx["source"] == "nbp" else "id"
                )
                if pln_match is not None:
                    distance, merchant_hit = pln_match
                    candidate.update(date_distance=distance, merchant_token_hit=merchant_hit)
                    if not fx["conflicting"]:
                        candidate["match_strength"] = "medium" if merchant_hit else "weak"
                fx_ranked.append((
                    not is_current_link, fx["conflicting"], fx["source"] == "nbp", not id_hit, not nip_hit,
                    -distinctive_score, -generic_score, distance, deviation,
                    transaction.entry_reference, transaction.account_id, candidate,
                ))
                continue
            item = (
                not is_current_link, not (id_hit or invoice_id_hit), not nip_hit, -distinctive_score, -generic_score, distance,
                transaction.entry_reference, transaction.account_id, candidate,
            )
            if exact_debit and strength == "none" and not (merchant_evidence or gateway_evidence):
                if _in_exact_suggestion_window(row, bank_distance):
                    weak_candidate = (tx_key, item, payload)
            else:
                ranked.append(item)
        has_evidence = bool(ranked)
        if weak_candidate is not None and nearby_exact_count == 1:
            tx_key, item, payload = weak_candidate
            if not self._sole_debit_for_another_receipt(
                session, owner, row, total, tx_key, payload, include_receipt_id, now=cutoff,
            ):
                ranked.append(item)
        if exact_in_round_up_window:
            # Exact precedence covers the whole round-up window, including a booking at d+3.
            nearby_exact_count = max(1, nearby_exact_count)
        limit = None if uncapped else MAX_CANDIDATES
        # Rank across all matching rows before slicing MAX_CANDIDATES so hits and current link survive the cap.
        # Break equal-reference ties by account to match the default composite probe order.
        ranked.sort(key=lambda item: item[:-1])
        candidates = [item[-1] for item in ranked[:limit]]
        if not has_evidence and self._extended_matching:
            rounded = rounded_up_candidates(self, session, owner, row, total, scope_accounts, now=cutoff)
            if nearby_exact_count:
                # The same amount elsewhere doesn't rule out a round-up in the right shop, but a person has to decide.
                rounded = [{**candidate, "match_strength": "medium"} for candidate in rounded
                           if candidate["merchant_token_hit"]]
            candidates = rounded + candidates
        fx_ranked.sort(key=lambda item: item[:-1])
        remaining = len(fx_ranked) if limit is None else limit - len(candidates)
        self._mark_fx_ambiguity(session, owner, row, fx_ranked, limit=remaining, now=cutoff)
        if self._similar_amount_matching and not (candidates or fx_ranked or nearby_exact_count):
            return similar_amount_candidates(
                self, session, owner, row, total, scope_accounts, regular_bounds, now=cutoff,
            )
        # Bulk preview uses uncapped candidates to account for contenders before proposing an exact debit.
        return candidates + [
            item[-1] for item in fx_ranked[:remaining]
            if uncapped or not (item[2] and is_pln_debit(item[-1]) and item[-1]["match_strength"] == "ambiguous")
        ]

    def _bank_texts(self, payload, party):
        """What the bank calls a suggestion, only if the caller asked for it: no internal caller or AI tool does."""
        return suggestion_texts(payload, party) if self._candidate_texts else {}

    def _mark_fx_ambiguity(self, session, owner, row, ranked, *, limit, now=None):
        if not ranked or limit <= 0:
            return
        # Merchant evidence and rate deviation order market estimates. Every
        # in-band market candidate still competes for the same receipt.
        counts = {}
        market_count = 0
        for item in ranked:
            tier = item[2:7]
            counts[tier] = counts.get(tier, 0) + 1
            market_count += item[2]
        peers = self._fx_peers(session, owner, row, now=now)
        for item in ranked[:limit]:
            candidate = item[-1]
            if ((item[2] and market_count > 1) or counts[item[2:7]] > 1
                    or self._fx_has_competing_receipt(session, owner, peers, item)):
                candidate["match_strength"] = "ambiguous"

    def _fx_peers(self, session, owner, row, *, now=None):
        cutoff = self._now() if now is None else now
        day = date.fromisoformat(row.receipt_date)
        return list(session.scalars(select(Receipt).where(
            Receipt.owner == owner, Receipt.id != getattr(row, "id", None),
            Receipt.status.in_(("draft", "imported", "needs_review")),
            self._not_expired_draft_clause(cutoff),
            Receipt.linked_account_id.is_(None), Receipt.evidence_for_receipt_id.is_(None),
            Receipt.receipt_kind == row.receipt_kind, Receipt.total_amount.is_not(None),
            Receipt.currency.is_not(None),
            or_(Receipt.payment_method.is_(None), Receipt.payment_method.not_in(("cash", "mixed"))),
            Receipt.receipt_date.between(_shift_clamped(day, -14).isoformat(),
                                         _shift_clamped(day, 14).isoformat()),
            ~exists().where(ReceiptLinkMember.receipt_id == Receipt.id, ReceiptLinkMember.owner == owner),
        ).order_by(Receipt.receipt_date, Receipt.id).limit(MAX_CANDIDATES + 1)))

    def _fx_has_competing_receipt(self, session, owner, peers, ranked):
        if not peers:
            return False
        if len(peers) > MAX_CANDIDATES:
            return True
        candidate = ranked[-1]
        reference, account_id = ranked[-3:-1]
        transaction = session.get(Transaction, (account_id, reference))
        payload = _json(transaction.payload_json)
        fingerprint = financial_fingerprint(payload)
        creditor, debtor = resolved_party_names(session, owner, account_id, reference, payload, fingerprint)
        for peer in peers:
            if peer.currency == candidate["currency"]:
                continue
            if (peer.payment_method is not None and peer.card_last4 in self._card_accounts
                    and account_id not in self._card_accounts[peer.card_last4]):
                continue
            if _date_distance(payload, peer.receipt_date, document_kind=peer.document_kind, due_date=peer.due_date) is None:
                continue
            if ranked[2] and is_pln_debit(payload):
                suggestion = fx_candidate(session, owner, peer, transaction, payload, fingerprint)
                if suggestion is not None and (pln_match := suggestion[3]) is not None and (
                    pln_match[1] or not candidate["merchant_token_hit"]
                ):
                    return True
                continue
            groups, generic = merchant_score_groups(peer.raw_shop_name, peer.raw_nip)
            match = _merchant_tx_match(
                payload, creditor, debtor, direction=candidate["credit_debit_indicator"], raw_nip=peer.raw_nip,
                chain=chain_for(peer.raw_shop_name, peer.raw_nip), groups=groups, generic_tokens=generic,
                is_gateway=_is_gateway_receipt(session, peer), id_hit=False,
            )
            if match["hit"] or not candidate["merchant_token_hit"]:
                suggestion = fx_candidate(session, owner, peer, transaction, payload, fingerprint)
                if suggestion is not None and ((suggestion[0]["source"] == "nbp") == ranked[2]):
                    return True
        return False

    @staticmethod
    def _owned_account(session, owner, account_id, *, require_enabled_connection=False):
        account = session.get(Account, account_id)
        if account is None or account.owner != owner or not account.enabled:
            raise ReceiptError()
        connection = session.get(Connection, account.connection_id)
        if connection is None or connection.owner != owner:
            raise ReceiptError()
        if require_enabled_connection and not connection.enabled:
            raise ReceiptError("budget_receipt_stale_source", 409)
        return account

    def _verify_link(self, session, owner, cleaned, link, receipt_id, *, row=None, issued_as_id=False, rule=None, fx=False):
        account = self._owned_account(session, owner, link["account_id"], require_enabled_connection=fx)
        transaction = session.get(Transaction, (link["account_id"], link["entry_reference"]))
        if transaction is None:
            raise ReceiptError("budget_receipt_stale_source", 409)
        if session.get(Leg, (link["account_id"], link["entry_reference"])) is not None:
            raise ReceiptError()
        other_link = exists().where(
            Receipt.owner == owner, Receipt.id != receipt_id,
            Receipt.linked_account_id == link["account_id"], Receipt.linked_entry_ref == link["entry_reference"],
            Receipt.status.in_(("confirmed", "needs_review")),
        )
        grouped = _group_reservation(owner, link["account_id"], link["entry_reference"])
        if session.scalar(select(other_link | grouped)):
            raise ReceiptError("budget_receipt_tx_already_linked", 409)
        try:
            payload = _json(transaction.payload_json)
            expected_direction = "CRDT" if cleaned["receipt_kind"] == "refund" else "DBIT"
            if (transaction.uncertain or not isinstance(payload, dict) or payload.get("status") != "BOOK"
                    or payload.get("credit_debit_indicator") != expected_direction
                    or (payload.get("currency") != cleaned["currency"]) != fx):
                raise ReceiptError()
            tx_amount = canonical_money(payload.get("amount"))
            if fx:
                scope, _ = self._scope_accounts(session, owner, row, require_enabled_connection=True)
                if link["account_id"] not in scope or not self._is_matchable(SimpleNamespace(**cleaned)):
                    raise ReceiptError("budget_receipt_stale_source", 409)
            elif issued_as_id:
                assert row is not None
                scope_accounts, _ = self._scope_accounts(session, owner, row)
                if (row.total_amount != cleaned["total_amount"]
                        or link["account_id"] not in scope_accounts
                        or (link["account_id"], link["entry_reference"]) not in self._unique_id_matches(
                            session, owner, row,
                        )):
                    raise ReceiptError("budget_receipt_stale_source", 409)
                fee_adjusted = _fee_adjusted_total(row.total_amount, getattr(row, "fee_amount", None))
                if tx_amount != cleaned["total_amount"] and (fee_adjusted is None or tx_amount != fee_adjusted):
                    raise ReceiptError()
            elif rule == "rounded_up":
                assert row is not None
                if (canonical_money(row.total_amount) != cleaned["total_amount"]
                        or any(cleaned[key] != getattr(row, key) for key in (
                            "receipt_date", "receipt_kind", "currency",
                        ))):
                    raise ReceiptError("budget_receipt_stale_source", 409)
                # Both card and unknown confirmations require the ledger debit to be a card purchase.
                lines = payload.get("remittance_information", [])
                if not round_up_card_debit(transaction, account.kind, lines):
                    raise ReceiptError("budget_receipt_stale_source", 409)
                candidates = self._candidates(session, owner, row, {}, include_receipt_id=row.id)
                if not any(
                    candidate.get("match_rule") == rule and candidate["account_id"] == transaction.account_id
                    and candidate["entry_reference"] == entry_reference_digest(transaction.entry_reference)
                    for candidate in candidates
                ):
                    raise ReceiptError("budget_receipt_stale_source", 409)
                return financial_fingerprint(payload)
            elif tx_amount != cleaned["total_amount"]:
                raise ReceiptError()
            if rule == "invoice_id":
                assert row is not None
                pattern = invoice_number_pattern(row.invoice_number)
                scope_accounts, _ = self._scope_accounts(session, owner, row)
                if (pattern is None or cleaned["receipt_date"] != row.receipt_date or row.document_kind != "invoice"
                        or canonical_money(row.total_amount) != tx_amount or link["account_id"] not in scope_accounts
                        or not (
                            remittance_has_invoice_number(pattern, payload)
                            or (link["account_id"], link["entry_reference"]) in self._unique_id_matches(
                                session, owner, row, invoice_window=True,
                            )
                        )):
                    raise ReceiptError("budget_receipt_stale_source", 409)
            distance = _date_distance(
                payload, cleaned["receipt_date"],
                document_kind=cleaned.get("document_kind"),
                due_date=cleaned.get("due_date"),
                invoice_id=rule == "invoice_id",
            )
            if distance is None:
                raise ReceiptError()
            fingerprint = financial_fingerprint(payload)
        except ReceiptError:
            raise
        except (AnalyticsError, ValueError, TypeError, KeyError, RecursionError):
            raise ReceiptError() from None
        return fingerprint

    def _evidence_mac(self, evidence):
        """HMAC over a digest of the evidence, not the evidence itself."""
        raw = evidence_json(evidence).encode("ascii")
        digest = hashlib.sha256(raw).digest()
        return hmac.new(self._evidence_key, digest, hashlib.sha256).digest()

    def _candidate_token(self, evidence, account_id, row_id, *, id_match=False, group=False, rule=None, fx=False):
        """Seal the ledger row id. The client sees the digest, not the provider reference."""
        if not isinstance(account_id, str) or type(row_id) is not int or not 1 <= row_id <= _MAX_ROW_ID:
            raise AnalyticsError()
        raw_payload = {"a": account_id, "i": row_id, "m": self._evidence_mac(evidence).hex()}
        if id_match:
            raw_payload["id"] = True
        if group:
            raw_payload["g"] = True
        if rule is not None:
            raw_payload["rule"] = rule
        if fx:
            raw_payload["fx"] = True
        payload = json.dumps(raw_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        nonce = os.urandom(12)
        blob = nonce + AESGCM(self._token_key).encrypt(nonce, payload, None)
        token = base64.urlsafe_b64encode(blob).rstrip(b"=").decode("ascii")
        if any(char not in _TOKEN_ALPHABET for char in token):
            raise ReceiptError()
        if len(token) > _TOKEN_LIMIT:
            raise AnalyticsError()
        return token

    def _open_candidate_token(self, token, *, expect_group=False):
        """The signed row inside a candidate token. A bad token never touches the ledger."""
        if not isinstance(token, str) or any(char not in _TOKEN_ALPHABET for char in token):
            raise ReceiptError()
        try:
            padded = token + "=" * ((4 - len(token) % 4) % 4)
            blob = base64.urlsafe_b64decode(padded.encode("ascii"))
            data = json.loads(AESGCM(self._token_key).decrypt(blob[:12], blob[12:], None))
            account_id, row_id = data["a"], data["i"]
            mac = bytes.fromhex(data["m"])
            id_flag = data.get("id")
            group_flag = data.get("g")
            rule = data.get("rule")
            fx_flag = data.get("fx")
        except (InvalidTag, ValueError, KeyError, TypeError):
            raise ReceiptError() from None
        if (not isinstance(account_id, str) or type(row_id) is not int or not 1 <= row_id <= _MAX_ROW_ID
                or len(mac) != 32 or id_flag not in (None, True) or group_flag not in (None, True)
                or bool(group_flag) is not expect_group or rule not in (None, "invoice_id", "rounded_up", SIMILAR_AMOUNT_RULE)
                or fx_flag not in (None, True) or (fx_flag and (id_flag or group_flag or rule is not None))):
            raise ReceiptError()
        return account_id, row_id, mac, bool(id_flag), rule, bool(fx_flag)

    @staticmethod
    def _named_transaction(session, owner, account_id, row_id):
        """Point lookup of the row id the token names, scoped to that owner and account."""
        return session.scalar(select(Transaction).join(Account).join(Connection).where(
            _ROW_ID == row_id, Transaction.account_id == account_id,
            Account.owner == owner, Connection.owner == owner,
        ))

    def _resolve_bank_token_tx(self, session, owner, link, *, expect_group, shop_name=None, raw_nip=None, fx_row=None):
        account_id, row_id, mac, issued_as_id, rule, fx = self._open_candidate_token(
            link["candidate_token"], expect_group=expect_group,
        )
        if account_id != link["account_id"] or (fx and fx_row is None):
            raise ReceiptError()
        if rule == SIMILAR_AMOUNT_RULE:
            if not self._similar_amount_matching:
                raise ReceiptError()
        else:
            self._owned_account(session, owner, account_id, require_enabled_connection=expect_group or fx)
        transaction = self._named_transaction(session, owner, account_id, row_id)
        if transaction is None:
            raise ReceiptError("budget_receipt_stale_source", 409)
        reference = transaction.entry_reference
        presented = link["entry_reference"]
        # Only a lowercase ASCII sha256 hex can match; anything else (incl. non-ASCII, which would make
        # compare_digest raise TypeError) is a client error, never a 500.
        if not _DIGEST_HEX.fullmatch(presented) or not hmac.compare_digest(entry_reference_digest(reference), presented):
            raise ReceiptError()
        try:
            payload = _json(transaction.payload_json)
            fingerprint = None if transaction.uncertain else financial_fingerprint(payload)
            creditor, debtor = resolved_party_names(session, owner, account_id, reference, payload, fingerprint)
            current = link_evidence(
                owner, account_id, reference, payload, shop_name, raw_nip, creditor, fingerprint, debtor=debtor,
            )
            if fx:
                suggestion = fx_candidate(session, owner, fx_row, transaction, payload, fingerprint)
                if suggestion is None or suggestion[0]["conflicting"]:
                    raise ReceiptError("budget_receipt_stale_source", 409)
                details, _, published_mid, _ = suggestion
                current["fx"] = fx_link_evidence(fx_row, details, published_mid)
            expected = self._evidence_mac(current)
            stored = evidence_json(current)
        except (AnalyticsError, ValueError, TypeError, KeyError, RecursionError):
            raise ReceiptError("budget_receipt_stale_source", 409) from None
        if not hmac.compare_digest(expected, mac):
            raise ReceiptError("budget_receipt_stale_source", 409)
        return account_id, reference, transaction, payload, fingerprint, creditor, debtor, stored, issued_as_id, rule, fx

    def _confirmed_link(self, session, owner, cleaned, link, row, *, include_fx=False):
        fx_row = None
        if include_fx:
            fx_row = SimpleNamespace(**cleaned, id=row.id, card_last4=row.card_last4, fee_amount=row.fee_amount)
        _, reference, tx, payload, fingerprint, _cr, _db, stored, issued_as_id, rule, fx = self._resolve_bank_token_tx(
            session, owner, link, expect_group=False, fx_row=fx_row,
            shop_name=normalize_shop_name(cleaned["raw_shop_name"]), raw_nip=cleaned["raw_nip"],
        )
        if rule == SIMILAR_AMOUNT_RULE:
            self._verify_similar_amount(session, owner, row, cleaned, link, include_fx=include_fx)
            cleaned["payment_method"] = cleaned["payment_method"] or "unknown"
            link["entry_reference"] = reference
            return fingerprint, stored
        resolved = {**link, "entry_reference": reference}
        if rule == "rounded_up":
            # A card account permits a missing method, which is saved as unknown.
            if cleaned["payment_method"] not in (None, "card", "unknown"):
                raise ReceiptError()
            if cleaned["payment_method"] is None:
                cleaned["payment_method"] = "unknown"
        elif cleaned["payment_method"] not in PAYMENT_METHODS:
            raise ReceiptError()
        verified = self._verify_link(
            session, owner, cleaned, resolved, row.id, row=row, issued_as_id=issued_as_id, rule=rule, fx=fx,
        )
        if fx and is_pln_debit(payload):
            if _json(stored)["fx"]["details"]["source"] == "nbp":
                preview = _receipt_preview(row)
                for key in ("raw_shop_name", "raw_nip", "receipt_kind", "receipt_date", "total_amount", "currency",
                            "payment_method"):
                    setattr(preview, key, cleaned[key])
                candidates = self._candidates(session, owner, preview, {}, include_receipt_id=row.id, include_fx=True)
                if not any(
                    candidate["account_id"] == resolved["account_id"]
                    and candidate["entry_reference"] == link["entry_reference"]
                    and candidate.get("fx", {}).get("source") == "nbp"
                    for candidate in candidates
                ):
                    raise ReceiptError("budget_receipt_stale_source", 409)
            elif has_exact_debit_peer(self, session, owner, row, tx, payload, canonical_money(payload["amount"])):
                raise ReceiptError("budget_receipt_stale_source", 409)
        if rule == "rounded_up":
            delta = rounding_delta(cleaned["total_amount"], canonical_money(payload["amount"]))
            stored = evidence_json({**_json(stored), "rounding_delta": delta})
        link["entry_reference"] = reference
        return verified, stored

    def _verify_similar_amount(self, session, owner, row, cleaned, link, *, include_fx):
        fields = ("receipt_date", "receipt_kind", "currency")
        if _positive_money(row.total_amount) != cleaned["total_amount"] or any(
            cleaned[key] != getattr(row, key) for key in fields
        ):
            raise ReceiptError("budget_receipt_stale_source", 409)
        preview = _receipt_preview(row)
        if cleaned["payment_method"] not in (None, "unknown"):
            preview.payment_method = cleaned["payment_method"]
        candidates = self._candidates(session, owner, preview, {}, include_fx=include_fx)
        if not any(
            candidate.get("match_rule") == SIMILAR_AMOUNT_RULE
            and candidate["account_id"] == link["account_id"] and candidate["entry_reference"] == link["entry_reference"]
            for candidate in candidates
        ):
            raise ReceiptError("budget_receipt_stale_source", 409)

    def _open_group_bank_token(self, session, owner, link):
        account_id, reference, transaction, payload, fingerprint, creditor, debtor, _stored, _id_flag, _rule, _fx = (
            self._resolve_bank_token_tx(session, owner, link, expect_group=True)
        )
        if transaction.uncertain or not isinstance(payload, dict) or payload.get("status") != "BOOK":
            raise ReceiptError("budget_receipt_stale_source", 409)
        return account_id, reference, payload, fingerprint, creditor, debtor

    @staticmethod
    def _check_stored_lines(session, owner, receipt_id, total_amount):
        stored = list(session.scalars(select(Line).where(
            Line.receipt_id == receipt_id, Line.owner == owner).order_by(Line.line_no)))
        validate_confirm_line_totals(
            [
                {
                    "line_kind": line.line_kind,
                    "gross_line_total": line.gross_line_total,
                    "discount_amount": line.discount_amount,
                    "net_line_total": line.net_line_total,
                }
                for line in stored
            ],
            total_amount,
        )

    def confirm(self, owner, values, *, include_fx=False):
        cleaned = validate_confirm(values)
        with self.transaction() as session:
            owner = self._owner(session, owner, "budget.receipts.add")
            now = self._now()
            self._purge(session, owner, now)
            row = self._owned(session, owner, values["receipt_id"])
            own_draft = row.submitted_by == self._session_actor or (
                row.submitted_by is None and self._session_actor == owner
            )
            if row.status != "draft" and own_draft and "budget.receipts.edit" not in self._permissions:
                raise DeviceTokenError(409, "already_submitted")
            if not own_draft:
                self._owner(session, owner, "budget.receipts.edit")
            if row.version != values["expected_version"]:
                raise ReceiptError("budget_receipt_conflict", 409)
            if row.evidence_for_receipt_id is not None:
                raise ReceiptError("budget_receipt_stale_source", 409)
            effective = dict(cleaned)
            effective.setdefault("raw_shop_name", row.raw_shop_name)
            effective.setdefault("raw_nip", row.raw_nip)
            effective["chain_key"] = chain_for(effective["raw_shop_name"], effective["raw_nip"])
            effective["document_kind"] = row.document_kind
            effective["due_date"] = row.due_date
            grouped = _receipt_in_group(session, owner, row.id)
            link = effective["link"]
            if link is None and effective["payment_method"] is None:
                raise ReceiptError()
            sensitive_changed = any(
                effective[key] != getattr(row, key)
                for key in ("raw_shop_name", "raw_nip", "receipt_kind", "receipt_date",
                            "total_amount", "currency", "payment_method")
            )
            group_conflict = grouped and (link is not None or sensitive_changed)
            if effective["lines"] is None and not group_conflict:
                self._check_stored_lines(session, owner, row.id, effective["total_amount"])
            row_was_draft = row.status == "draft"
            shop_name_confirmed = row_was_draft or effective["raw_shop_name"] != row.raw_shop_name
            preserve_link = row.linked_account_id is not None and not self._match_allowed
            if link is not None and not self._match_allowed:
                raise DeviceTokenError(403, "budget_forbidden")
            if group_conflict:
                raise ReceiptError("budget_receipt_in_group", 409)
            fingerprint = None if link is None else self._confirmed_link(
                session, owner, effective, link, row, include_fx=include_fx,
            )
            before = audit_payload(row, "confirm")
            row.shop_id = self._shop_id(session, owner, effective)
            for key in ("raw_shop_name", "raw_nip", "receipt_kind", "receipt_date", "receipt_time",
                        "total_amount", "currency", "payment_method"):
                setattr(row, key, effective[key])
            row.date_assumed = False
            if effective["lines"] is not None:
                session.execute(delete(Line).where(Line.receipt_id == row.id, Line.owner == owner))
                for line in effective["lines"]:
                    session.add(Line(receipt_id=row.id, owner=owner, **line))
            if not grouped:
                if not preserve_link:
                    if link is None:
                        row.linked_account_id = row.linked_entry_ref = row.linked_fingerprint = row.linked_evidence = None
                    else:
                        row.linked_account_id = link["account_id"]
                        row.linked_entry_ref = link["entry_reference"]
                        row.linked_fingerprint, row.linked_evidence = fingerprint
                row.status = (
                    "needs_review" if preserve_link and (sensitive_changed or row.status == "needs_review") else "confirmed"
                )
            row.version, row.updated_at = row.version + 1, now
            row.import_expires_at = None
            if row_was_draft:
                row.image_expires_at = now + CONFIRMED_TEXT_TTL_SECONDS
            try:
                session.flush()
            except IntegrityError:
                raise ReceiptError("budget_receipt_tx_already_linked", 409) from None
            after = audit_payload(row, "confirm", self._actor, token_id=self._device_id)
            if _is_ocr_receipt(row):
                after[_SHOP_NAME_CONFIRMED] = shop_name_confirmed
            if grouped:
                before["linked"] = after["linked"] = True
            write_audit(session, owner, row, "confirm", before, after, now)
            return {"ok": True, "receipt": self._detail(session, row, include_fx=include_fx)}

    def _encode_cursor(self, owner, context, row):
        now = self._now()
        payload = {"owner": owner, "actor": self._session_actor, "context": context,
                   "last_date": row.receipt_date, "last_id": row.id, "expires_at": now + CURSOR_TTL_SECONDS}
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=True, allow_nan=False,
                         separators=(",", ":")).encode("ascii")
        nonce = os.urandom(12)
        protected = b"\x01" + nonce + AESGCM(self._receipt_cursor_key).encrypt(nonce, raw, _CURSOR_DOMAIN)
        encoded = base64.urlsafe_b64encode(protected).rstrip(b"=").decode("ascii")
        signature = base64.urlsafe_b64encode(hmac.new(self._receipt_cursor_key, protected, hashlib.sha256).digest())
        return encoded + "." + signature.rstrip(b"=").decode("ascii")

    def _decode_cursor(self, owner, context, cursor):
        if cursor is None:
            return None
        try:
            if not isinstance(cursor, str) or not 1 <= len(cursor) <= MAX_CURSOR_CHARS:
                raise ValueError
            encoded, signature = cursor.split(".")
            protected = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
            supplied = base64.b64decode(signature + "=" * (-len(signature) % 4), altchars=b"-_", validate=True)
            expected = hmac.new(self._receipt_cursor_key, protected, hashlib.sha256).digest()
            if not hmac.compare_digest(supplied, expected):
                raise ValueError
            if protected.startswith(b"\x01"):
                raw = AESGCM(self._receipt_cursor_key).decrypt(protected[1:13], protected[13:], _CURSOR_DOMAIN)
            else:
                if (self._session_actor or owner) != owner:
                    raise ValueError
                raw = protected
            value = _json(raw)
            if (not isinstance(value, dict)
                    or set(value) not in (
                        {"owner", "actor", "context", "last_date", "last_id", "expires_at"},
                        {"owner", "context", "last_date", "last_id", "expires_at"},
                    )
                    or value["owner"] != owner
                    or value.get("actor", owner) != (self._session_actor or owner)
                    or value["context"] != context
                    or type(value["expires_at"]) not in (int, float)
                    or not math.isfinite(value["expires_at"]) or not self._now() < value["expires_at"]
                    or not _UUID.fullmatch(value["last_id"])
                    or (value["last_date"] is not None and not _valid_date(value["last_date"]))):
                raise ValueError
            return value["last_date"], value["last_id"]
        except (InvalidTag, ValueError, TypeError, KeyError, RecursionError, OverflowError):
            raise ReceiptError() from None

    @staticmethod
    def _cursor_clause(cursor):
        """SQL predicate for rows strictly after ``cursor`` under ``ORDER BY receipt_date DESC, id``.

        SQLite sorts NULL dates last on DESC, then ``id`` ascending. A NULL cursor
        therefore excludes every dated row, and a dated cursor includes every NULL row.
        """
        last_date, last_id = cursor
        if last_date is None:
            return and_(Receipt.receipt_date.is_(None), Receipt.id > last_id)
        return or_(
            Receipt.receipt_date.is_(None),
            Receipt.receipt_date < last_date,
            and_(Receipt.receipt_date == last_date, Receipt.id > last_id),
        )

    @staticmethod
    def _filters(values, *, search):
        allowed = ({"query", "limit", "cursor"} if search
                   else {"month", "status", "statuses", "linked", "document_kind", "evidence", "row_keys", "limit",
                         "cursor"})
        if not isinstance(values, dict) or set(values) - allowed:
            raise ReceiptError()
        limit = values.get("limit", 50)
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ReceiptError()
        month = values.get("month")
        if month is not None:
            try:
                if not isinstance(month, str) or not _MONTH.fullmatch(month) or not 1 <= int(month[5:]) <= 12:
                    raise ValueError
            except ValueError:
                raise ReceiptError() from None
        status = values.get("status")
        if status is not None and status not in _RECEIPT_STATUSES:
            raise ReceiptError()
        statuses = None
        if "statuses" in values:
            raw_statuses = values["statuses"]
            if ("status" in values or not isinstance(raw_statuses, list) or not raw_statuses
                    or any(item not in _RECEIPT_STATUSES for item in raw_statuses)):
                raise ReceiptError()
            statuses = sorted(set(raw_statuses))
        kind = values.get("document_kind")
        if kind is not None and kind not in ("receipt", "invoice", "payment_confirmation"):
            raise ReceiptError()
        linked = values.get("linked")
        if linked is not None and type(linked) is not bool:
            raise ReceiptError()
        evidence = values.get("evidence", "exclude")
        if evidence not in ("exclude", "only", "include"):
            raise ReceiptError()
        try:
            row_keys = parse_row_keys(values["row_keys"]) if "row_keys" in values else None
        except AnalyticsError:
            raise ReceiptError() from None
        query = values.get("query")
        if search:
            if not isinstance(query, str) or len(query) > 128:
                raise ReceiptError()
            try:
                query.encode()
            except UnicodeEncodeError:  # a lone surrogate, which SQLite can't compare
                raise ReceiptError() from None
            # Accents alone fold to nothing, and nothing would match every receipt.
            if not fold_for_match(query).strip():
                raise ReceiptError()
        context_values = {"query": fold_for_match(query.strip())} if search else {
            "month": month, "status": status, "linked": linked,
        }
        if statuses is not None:
            context_values["statuses"] = statuses
        if kind is not None:
            context_values["document_kind"] = kind
        if evidence != "exclude":
            context_values["evidence"] = evidence
        if row_keys is not None:
            context_values["row_keys"] = row_keys
        context = hashlib.sha256(json.dumps(context_values, sort_keys=True, ensure_ascii=True,
                                            separators=(",", ":")).encode("ascii")).hexdigest()
        return limit, month, status, statuses, linked, query, kind, evidence, row_keys, context

    def _list(self, owner, values, *, search, include_linked_transaction, include_display_shop_name):
        limit, month, status, statuses, linked, query, kind, evidence, row_keys, context = self._filters(
            values, search=search)
        with self._read_with_opportunistic_purge(owner, "budget.receipts.view") as (session, owner, now):
            if row_keys is not None and not self._match_allowed:
                # The answer tells which entry a receipt belongs to, which the summary hides without this permission.
                raise DeviceTokenError(403, "budget_forbidden")
            cursor = self._decode_cursor(owner, context, values.get("cursor"))
            query_obj = select(Receipt).where(Receipt.owner == owner, self._not_expired_draft_clause(now))
            if self._hidden_sources:
                query_obj = query_obj.where(Receipt.source_kind.not_in(self._hidden_sources))
            if month is not None:
                query_obj = query_obj.where(Receipt.receipt_date >= month + "-01", Receipt.receipt_date <= month + "-31")
            if status is not None:
                query_obj = query_obj.where(Receipt.status == status)
            if statuses is not None:
                query_obj = query_obj.where(Receipt.status.in_(statuses))
            if kind is not None:
                query_obj = query_obj.where(Receipt.document_kind == kind)
            if not search:
                attached = or_(Receipt.evidence_for_receipt_id.is_not(None), _group_evidence(owner, Receipt.id))
                if evidence == "exclude":
                    query_obj = query_obj.where(~attached)
                elif evidence == "only":
                    query_obj = query_obj.where(attached)
            if linked is not None:
                is_linked = or_(Receipt.linked_account_id.is_not(None), _receipt_grouped(owner, Receipt.id))
                query_obj = query_obj.where(is_linked if linked else ~is_linked)
            if row_keys is not None:
                query_obj = query_obj.where(Receipt.id.in_(_receipts_of_entries(owner, row_keys)))
            if cursor is not None:
                query_obj = query_obj.where(self._cursor_clause(cursor))
            ordered = query_obj.order_by(Receipt.receipt_date.desc(), Receipt.id)
            if search:
                selected, display_names = self._search_page(
                    session, owner, ordered, fold_for_match(query.strip()), limit, include_display_shop_name,
                )
            else:
                selected = list(session.scalars(ordered.limit(limit + 1)))
                display_names = {}
            more = len(selected) > limit
            selected = selected[:limit]
            next_cursor = self._encode_cursor(owner, context, selected[-1]) if more else None
            if include_display_shop_name and not search:
                names = _page_shop_names(session, owner, selected)
                display_names = {
                    row.id: _display_shop_name(row, *names.get(row.raw_nip, (None, None)))
                    for row in selected
                }
            page_ids = [row.id for row in selected]
            links = _group_links_for_receipts(session, owner, page_ids)
            linked_txs = (
                _linked_transactions_for_receipts(session, owner, page_ids)
                if include_linked_transaction and self._tx_summary_allowed
                else {}
            )
            receipts = [
                self._summary(
                    session, row, group_link=links.get(row.id),
                    linked_transaction=linked_txs.get(row.id) if include_linked_transaction else _UNSET,
                    display_shop_name=display_names.get(row.id), now=now,
                )
                for row in selected
            ]
            return {"receipts": receipts, "next_cursor": next_cursor}

    def list(self, owner, values, *, include_linked_transaction=False, include_display_shop_name=False):
        return self._list(owner, values, search=False, include_linked_transaction=include_linked_transaction,
                          include_display_shop_name=include_display_shop_name)

    def search(self, owner, values, *, include_linked_transaction=False, include_display_shop_name=False):
        return self._list(owner, values, search=True, include_linked_transaction=include_linked_transaction,
                          include_display_shop_name=include_display_shop_name)

    def _search_page(self, session, owner, ordered, needle, limit, include_display_shop_name):
        if include_display_shop_name:
            # Resolve in SQL before pagination so a canonical-only match can be anywhere in the ledger.
            candidate_nips = ordered.with_only_columns(Receipt.raw_nip).order_by(None).where(
                Receipt.document_kind == "receipt", Receipt.source_kind.in_(_OCR_SOURCES),
                Receipt.raw_nip.is_not(None),
            ).distinct().cte("receipt_search_nips")
            names = _seller_names_query(owner, select(candidate_nips.c.raw_nip)).subquery()
            ordered = ordered.outerjoin(names, and_(
                names.c.nip == Receipt.raw_nip, Receipt.document_kind == "receipt",
                Receipt.source_kind.in_(_OCR_SOURCES),
            )).add_columns(names.c.confirmed, names.c.registered)
        selected, display_names = [], {}
        for entry in session.execute(ordered.execution_options(yield_per=limit + 1)):
            row = entry[0]
            name = _display_shop_name(row, entry.confirmed, entry.registered) if include_display_shop_name else None
            if (name is not None and needle in fold_for_match(name)) or self._matches(session, row, needle):
                selected.append(row)
                display_names[row.id] = name
                if len(selected) > limit:
                    break
        return selected, display_names

    @staticmethod
    def _matches(session, row, needle):
        """Whether ``needle`` is in a text of the receipt. A text is hidden only for its numbers: its words can still be
        found, but a search never confirms a number that isn't shown."""
        words = not any(char.isnumeric() for char in needle)
        shop = row.raw_shop_name if words else redact_digit_field(row.raw_shop_name)
        if needle in fold_for_match(shop or "") or needle in fold_for_match(row.raw_nip or ""):
            return True
        found = session.scalars(select(Line.raw_name_key).where(
            Line.receipt_id == row.id, Line.owner == row.owner,
            Line.raw_name_key.like("%" + _like_escape(needle) + "%", escape="\\"),
        )).all()
        return any(words or redact_digit_field(name) == name for name in found)

    def _can_attach_evidence(self):
        # A delegate holding match and edit may attach evidence too (#413).
        return self._match_allowed and "budget.receipts.edit" in self._permissions

    def _evidence_target(self, session, owner, source, *, now=None):
        cutoff = self._now() if now is None else now
        if (source.status != "imported" or source.receipt_kind != "purchase"
                or not _group_common_eligible(source, allow_imported=True)
                or _receipt_in_group(session, owner, source.id)):
            return None
        scoped, _ = self._scope_accounts(session, owner, source)
        day = date.fromisoformat(source.receipt_date)
        first_day = _shift_clamped(day, -_SUGGESTION_WINDOW_DAYS)
        last_day = _shift_clamped(day, _SUGGESTION_WINDOW_DAYS)
        host_first_day = _shift_clamped(day, -_EVIDENCE_PAYEE_HOST_WINDOW_DAYS)
        host_last_day = _shift_clamped(day, _EVIDENCE_PAYEE_HOST_WINDOW_DAYS)
        first, last = first_day.isoformat(), last_day.isoformat()
        host_first, host_last = host_first_day.isoformat(), host_last_day.isoformat()
        amount = canonical_money(source.total_amount)
        source_order, target_order, source_payee, target_payee = (aliased(AppMeta) for _ in range(4))
        tx_account = func.coalesce(Receipt.linked_account_id, ReceiptLinkGroup.account_id)
        tx_reference = func.coalesce(Receipt.linked_entry_ref, ReceiptLinkGroup.entry_reference)
        # CASE also guards json_extract on older or malformed transaction payloads.
        bank = case((func.json_valid(Transaction.payload_json), Transaction.payload_json))

        def bank_in_window(first, last):
            return or_(*(
                func.json_extract(bank, "$." + field).between(first, last) for field in _BANK_DATE_FIELDS
            ))

        legacy_window = and_(Receipt.receipt_date.between(first, last), bank_in_window(first, last))
        if source.gateway is None:
            payee_host_window = and_(Receipt.gateway.is_not(None), Receipt.payee_host.is_not(None),
                                     bank_in_window(host_first, host_last))
        elif source.payee_host is not None:
            payee_host_window = and_(Receipt.gateway.is_(None), bank_in_window(host_first, host_last))
        else:
            # Without a payee host, a merchant receipt may trail inside the outer date bound when its linked
            # debit stays inside the legacy window. Such rows need stronger corroboration below.
            payee_host_window = and_(Receipt.gateway.is_(None), bank_in_window(first, last))
        targets = (
            select(Receipt, Transaction.payload_json, source_order.value, target_order.value,
                   source_payee.value, target_payee.value, legacy_window)
            .select_from(Receipt)
            .outerjoin(ReceiptLinkMember, and_(ReceiptLinkMember.receipt_id == Receipt.id,
                                               ReceiptLinkMember.owner == Receipt.owner))
            .outerjoin(ReceiptLinkGroup, and_(ReceiptLinkGroup.id == ReceiptLinkMember.group_id,
                                              ReceiptLinkGroup.owner == Receipt.owner,
                                              ReceiptLinkGroup.status == "confirmed"))
            .join(Transaction, and_(Transaction.account_id == tx_account,
                                    Transaction.entry_reference == tx_reference))
            .outerjoin(source_order, source_order.key == _payment_order_key(source.id))
            .outerjoin(target_order, target_order.key == _payment_order_key(Receipt.id))
            .outerjoin(source_payee, source_payee.key == _payment_payee_key(source.id))
            .outerjoin(target_payee, target_payee.key == _payment_payee_key(Receipt.id))
            .where(
                Receipt.owner == owner, Receipt.id != source.id, Receipt.status == "confirmed",
                Receipt.evidence_for_receipt_id.is_(None), Receipt.receipt_kind == "purchase",
                Receipt.currency == source.currency, Receipt.receipt_date.between(host_first, host_last),
                or_(legacy_window, payee_host_window),
                Transaction.account_id.in_(scoped), Transaction.uncertain.is_(False),
                ~exists().where(Leg.account_id == Transaction.account_id,
                                Leg.entry_reference == Transaction.entry_reference),
                func.json_extract(bank, "$.status") == "BOOK",
                func.json_extract(bank, "$.credit_debit_indicator") == "DBIT",
                func.json_extract(bank, "$.currency") == source.currency,
            )
        )
        match = None
        for (target, raw_payload, source_order_ref, target_order_ref, source_payee_ref, target_payee_ref,
             within_legacy_window) in session.execute(targets):
            try:
                payload = _json(raw_payload)
            except (ValueError, RecursionError):
                continue
            bank_amount = _positive_money(payload.get("amount"))
            if bank_amount is None or not _evidence_amount_matches(source, target, amount, bank_amount):
                continue
            if source.gateway is not None and source.payee_host is None and not within_legacy_window:
                related = _trailing_hostless_evidence_matches(
                    session, owner, source, target, amount, source_order_ref, target_order_ref, now=cutoff,
                )
            else:
                related = self._related_payment_evidence(
                    session, owner, source, target, payload, source_order_ref, target_order_ref,
                    source_payee_ref, target_payee_ref, within_legacy_window=within_legacy_window, now=cutoff,
                )
            if not related:
                continue
            if match is not None:
                return None
            match = target
        if match is not None and source.gateway is not None:
            start, end = (host_first_day, host_last_day) if source.payee_host is not None else (first_day, last_day)
            if self._has_unlinked_exact_debit(session, owner, scoped, source.currency, amount, start, end):
                return None
        return match

    def attach_evidence(self, owner, values):
        with self.transaction() as session:
            owner = self._owner(session, owner, "budget.receipts.edit")
            if not self._can_attach_evidence():
                raise DeviceTokenError(403, "budget_forbidden")
            receipt_id = values["receipt_id"]
            if self._device_id is None:
                source = session.scalar(select(Receipt).where(Receipt.id == receipt_id, Receipt.owner == owner))
            else:
                source = self._owned(session, owner, receipt_id)
            if source is None or source.version != values["expected_version"]:
                raise ReceiptError("budget_receipt_conflict", 409)
            target = self._evidence_target(session, owner, source)
            if (target is None or target.id != values["target_receipt_id"]
                    or target.version != values["target_expected_version"]):
                raise ReceiptError("budget_receipt_stale_source", 409)
            now = self._now()
            before = audit_payload(source, _ATTACH_EVIDENCE)
            source.evidence_for_receipt_id = target.id
            source.status = "confirmed"
            source.payment_method = source.payment_method or "unknown"
            source.import_expires_at = None
            source.version, source.updated_at = source.version + 1, now
            write_audit(session, owner, source, _ATTACH_EVIDENCE, before,
                        audit_payload(source, _ATTACH_EVIDENCE, self._actor, token_id=self._device_id), now)
            if self._device_id is not None:
                write_device_audit(session, owner, self._device_id, "receipt_attach_evidence", now,
                                   actor=self._actor)
            session.flush()
            return {"ok": True, "receipt": self._detail(session, source)}

    def detail(self, owner, receipt_id, *, include_display_shop_name=False, include_evidence_target=False, include_fx=False):
        permission = ("budget.receipts.match" if self._device_id is not None and include_evidence_target
                      else "budget.receipts.view")
        with self._read_with_opportunistic_purge(owner, permission) as (session, owner, now):
            row = self._owned(session, owner, receipt_id, now=now)
            receipt = self._detail(session, row, include_fx=include_fx, now=now)
            if not self._match_allowed or "link_group" in receipt:
                return _detail_result(session, row, receipt, include_display_shop_name)
            want_one_to_one = row.status in ("imported", "draft", "needs_review")
            want_group = _group_member_eligible(row, allow_imported=True)
            if not want_one_to_one and not want_group:
                return _detail_result(session, row, receipt, include_display_shop_name)
            preview = _receipt_preview(row)
        with self._read(owner, permission=None) as session:
            self._owner(session, owner, permission, require_same_target=True, write=False)
            second_now = self._now()
            row = self._owned(session, owner, receipt_id, now=second_now)
            receipt = self._detail(session, row, include_fx=include_fx, now=second_now)
            result = _detail_result(session, row, receipt, include_display_shop_name)
            if not self._match_allowed or "link_group" in receipt:
                return result
            candidates = []
            if want_one_to_one:
                candidates = self._candidates(
                    session, owner, preview, {}, include_receipt_id=preview.id, include_fx=include_fx, now=second_now,
                )
                result["candidates"] = candidates
                result["no_bank_data"] = False if candidates else self._no_bank_data(session, owner, preview)
            if want_group:
                result["group_candidates"] = self._group_candidates(session, owner, row)["proposals"]
            # The receipt UI hides the evidence button while any candidate is present.
            # Weak round-ups, similar amounts and late unreferenced invoices yield to qualifying evidence.
            weak_match = False
            if len(candidates) == 1:
                candidate = candidates[0]
                weak_match = (
                    (candidate.get("match_rule") == "rounded_up" and candidate["match_strength"] == "weak")
                    or candidate.get("match_rule") == SIMILAR_AMOUNT_RULE
                    or (row.document_kind == "invoice" and candidate["match_strength"] == "none"
                        and not candidate["merchant_token_hit"] and candidate["date_distance"] > _SUGGESTION_WINDOW_DAYS)
                )
            if (include_evidence_target and (not candidates or weak_match) and self._can_attach_evidence()
                    and (target := self._evidence_target(session, owner, row, now=second_now)) is not None):
                if weak_match:
                    result["candidates"] = []
                result["evidence_target"] = {
                    "receipt_id": target.id, "version": target.version,
                    "raw_shop_name": redact_digit_field(target.raw_shop_name),
                    "receipt_date": target.receipt_date,
                }
            return result

    def _group_payload(self, session, group, members, evidence, *, include_ok=False):
        group_link = group, len(members)
        payload = {
            "group": _group_ref(*group_link),
            "members": [self._summary(session, row, group_link=group_link) for row in members],
            "evidence": None if evidence is None else self._summary(session, evidence, group_link=group_link),
            "linked_account_id": group.account_id if self._match_allowed else None,
            "linked_entry_ref": entry_reference_digest(group.entry_reference) if self._match_allowed else None,
        }
        return {"ok": True, **payload} if include_ok else payload

    def group_detail(self, owner, group_id, *, include_payment_summary=False):
        if self._device_id is not None:
            raise DeviceTokenError(403, "budget_forbidden")
        with self._read(owner, permission=None) as session:
            owner = self._owner(session, owner, "budget.receipts.view")
            if not isinstance(group_id, str) or not _UUID.fullmatch(group_id):
                raise ReceiptError("budget_receipt_not_found", 404)
            group = session.scalar(select(ReceiptLinkGroup).where(
                ReceiptLinkGroup.id == group_id, ReceiptLinkGroup.owner == owner,
            ))
            if group is None:
                raise ReceiptError("budget_receipt_not_found", 404)
            members = list(session.scalars(select(Receipt).join(
                ReceiptLinkMember, ReceiptLinkMember.receipt_id == Receipt.id,
            ).where(
                ReceiptLinkMember.group_id == group.id, ReceiptLinkMember.owner == owner, Receipt.owner == owner,
            ).order_by(Receipt.receipt_date.desc(), Receipt.id)).all())
            evidence = None if group.evidence_receipt_id is None else self._owned(session, owner, group.evidence_receipt_id)
            # Account id and entry digest leave only when match still holds. The optional payment
            # summary re-checks ledger view as well, inside ``_masked_group_payment``.
            required = {"budget.receipts.view"}
            if self._match_allowed:
                required.add("budget.receipts.match")
            verify_request_binding(session, owner, required)
            payload = self._group_payload(session, group, members, evidence)
            if include_payment_summary:
                payload["payment_summary"] = self._masked_group_payment(session, owner, group, members)
            return payload

    def _masked_group_payment(self, session, owner, group, members):
        memberships = session.scalar(select(func.count()).select_from(ReceiptLinkMember).where(
            ReceiptLinkMember.group_id == group.id,
        ))
        if not members or memberships != len(members):
            return None
        # Legacy receipt permissions omit budget.view. Eligibility follows the phase-aware
        # summary flag; the binding check still requires view, match and ledger view here.
        if not self._tx_summary_allowed:
            return None
        verify_request_binding(session, owner, _GROUP_PAYMENT_PERMISSIONS)
        return _device_group_transaction(session, owner, group)

    def device_group_detail(self, owner, group_id):
        if self._device_id is None:
            raise DeviceTokenError(403, "budget_forbidden")
        with self._read(owner, permission=None) as session:
            # Rotated, revoked and expired tokens fail here, before any group row is read.
            verify_request_binding(session, owner, "budget.receipts.view")
            token = session.get(DeviceToken, self._device_id)
            actor = self._session_actor
            permissions = _issued_mask(token) & authz.effective_permissions(session, actor, owner=owner)
            if "budget.receipts.view" not in permissions:
                raise DeviceTokenError(403, "budget_forbidden")
            if not isinstance(group_id, str) or not _UUID.fullmatch(group_id):
                raise ReceiptError("budget_receipt_not_found", 404)
            group = session.scalar(select(ReceiptLinkGroup).where(
                ReceiptLinkGroup.id == group_id, ReceiptLinkGroup.owner == owner,
            ))
            if group is None:
                raise ReceiptError("budget_receipt_not_found", 404)

            # Keep inaccessible memberships in the count for the completeness check only.
            rows = session.scalars(
                select(Receipt).select_from(ReceiptLinkMember).outerjoin(Receipt, and_(
                    Receipt.id == ReceiptLinkMember.receipt_id,
                    ReceiptLinkMember.owner == owner, Receipt.owner == owner,
                )).where(ReceiptLinkMember.group_id == group.id).order_by(Receipt.receipt_date.desc(), Receipt.id),
            ).all()
            members = [row for row in rows if row is not None]
            if not members:
                raise ReceiptError("budget_receipt_not_found", 404)
            evidence = session.scalar(select(Receipt).where(
                Receipt.id == group.evidence_receipt_id, Receipt.owner == owner,
            ))
            complete = len(members) == len(rows) and (group.evidence_receipt_id is None or evidence is not None)
            reference = _group_ref(group, len(members))
            if evidence is None:
                reference["evidence_receipt_id"] = None
            if not complete or evidence is None:
                reference["fee_amount"] = None
            transaction = None
            if complete and _GROUP_PAYMENT_PERMISSIONS <= permissions:
                verify_request_binding(session, owner, _GROUP_PAYMENT_PERMISSIONS)
                transaction = _device_group_transaction(session, owner, group)
            visible = members if evidence is None else [*members, evidence]
            names = _page_shop_names(session, owner, visible)
            return {
                "group": reference,
                "members": [_device_group_member(row, names) for row in members],
                "evidence": None if evidence is None else _device_group_member(evidence, names),
                "linked_transaction": transaction,
            }

    @staticmethod
    def _group_peer_rank(anchor_ctx, peer, *, peer_distance, tx_ctx, ev_domains):
        (anchor, anchor_chain, anchor_payee_key, _tx_hit) = anchor_ctx
        if (anchor.shop_id is not None and peer.shop_id == anchor.shop_id) or (
            anchor.raw_nip is not None and peer.raw_nip == anchor.raw_nip
        ) or (anchor_chain is not None and chain_for(peer.raw_shop_name, peer.raw_nip) == anchor_chain) or (
            anchor_payee_key is not None and _opt_payee_key(peer.raw_shop_name) == anchor_payee_key
        ):
            rank = 0
        elif (
            (anchor.payee_host is not None and peer.payee_host == anchor.payee_host)
            or (anchor.forwarded_sender_domain is not None and peer.forwarded_sender_domain == anchor.forwarded_sender_domain)
        ):
            rank = 1
        else:
            groups, generic = merchant_score_groups(peer.raw_shop_name, peer.raw_nip)
            peer_match = _merchant_tx_match(
                tx_ctx["payload"], tx_ctx["creditor"], tx_ctx["debtor"], direction=tx_ctx["direction"],
                raw_nip=peer.raw_nip, chain=chain_for(peer.raw_shop_name, peer.raw_nip),
                groups=groups, generic_tokens=generic, is_gateway=False, id_hit=False,
            )
            if (tx_ctx["gateway_or_apple"] and peer_match["hit"]) or (
                tx_ctx["anchor_hit"] and peer_match["hit"]
            ):
                rank = 1
            elif tx_ctx["has_id_evidence"] or (
                tx_ctx["gateway_or_apple"] and (
                    (peer.forwarded_sender_domain is not None and peer.forwarded_sender_domain in ev_domains)
                    or (peer.payee_host is not None and peer.payee_host in ev_domains)
                )
            ):
                rank = 2
            else:
                return None
        return rank, peer_distance, -Decimal(canonical_money(peer.total_amount)), peer.id

    def _group_candidates(self, session, owner, anchor):
        if not _group_member_eligible(anchor, allow_imported=True) or _receipt_in_group(session, owner, anchor.id):
            return {
                "anchor_receipt_id": anchor.id, "transactions": [], "proposals": [],
                "eligible_receipts": [], "eligible_evidence": [],
            }
        enabled_accounts = _enabled_account_ids(session, owner, require_enabled_connection=True)
        scope_accounts, _ = self._card_account_scope(enabled_accounts, (anchor,))
        if not scope_accounts:
            return {
                "anchor_receipt_id": anchor.id, "transactions": [], "proposals": [],
                "eligible_receipts": [], "eligible_evidence": [],
            }
        anchor_total = canonical_money(anchor.total_amount)
        anchor_date = date.fromisoformat(anchor.receipt_date)
        direction = "CRDT" if anchor.receipt_kind == "refund" else "DBIT"
        anchor_chain = chain_for(anchor.raw_shop_name, anchor.raw_nip)
        anchor_payee_key = _opt_payee_key(anchor.raw_shop_name)
        anchor_groups, anchor_generic = merchant_score_groups(anchor.raw_shop_name, anchor.raw_nip)
        anchor_id_txs = self._unique_id_matches(session, owner, anchor, require_enabled_connection=True)
        raw_peers = list(session.scalars(select(Receipt).where(
            Receipt.owner == owner, Receipt.id != anchor.id,
            Receipt.status.in_(("confirmed", "imported")),
            Receipt.currency == anchor.currency, Receipt.receipt_kind == anchor.receipt_kind,
            Receipt.receipt_date.between(
                _shift_clamped(anchor_date, -MAX_GROUP_SPAN_DAYS).isoformat(),
                _shift_clamped(anchor_date, MAX_GROUP_SPAN_DAYS).isoformat(),
            ),
            Receipt.linked_account_id.is_(None), Receipt.evidence_for_receipt_id.is_(None),
            ~_receipt_grouped(owner, Receipt.id),
        ).order_by(Receipt.receipt_date.desc(), Receipt.id)).all())
        peer_pool_all = []
        evidence_pool_all = []
        for candidate in raw_peers:
            if not _valid_date(candidate.receipt_date) or _positive_money(candidate.total_amount) is None:
                continue
            if candidate.payment_method in ("cash", "mixed"):
                continue
            if candidate.gateway is None:
                peer_pool_all.append(candidate)
            else:
                evidence_pool_all.append(candidate)
        ev_id_txs_map = {
            ev_row.id: self._unique_id_matches(session, owner, ev_row, require_enabled_connection=True)
            for ev_row in evidence_pool_all
        }
        ev_scopes = {
            ev_row.id: self._card_account_scope(enabled_accounts, (ev_row,))[0]
            for ev_row in evidence_pool_all
        }
        peer_scopes = {
            peer.id: self._card_account_scope(enabled_accounts, (peer,))[0]
            for peer in peer_pool_all
        }
        ranked_txs = []
        # The same window _date_distance applies, so a date outside it never becomes a proposal.
        bounds = (_match_date_bounds(
            anchor_date, document_kind=anchor.document_kind, due_date=anchor.due_date,
        ),)
        for transaction, tx_row_id, metadata in self._candidate_rows(
            session, owner, require_enabled_connection=True, with_metadata=True,
            date_probe=_indexed_date_probe(scope_accounts, bounds),
        ):
            try:
                payload = _json(transaction.payload_json)
                if (payload.get("status") != "BOOK" or payload.get("credit_debit_indicator") != direction
                        or payload.get("currency") != anchor.currency):
                    continue
                tx_amount = canonical_money(payload.get("amount"))
                if compare_money(tx_amount, anchor_total) <= 0:
                    continue
                distance = _date_distance(
                    payload, anchor.receipt_date, document_kind=anchor.document_kind, due_date=anchor.due_date,
                )
                if distance is None:
                    continue
                fingerprint = financial_fingerprint(payload)
                if direction == "DBIT" and withdraws_cash(
                    payload.get("remittance_information"), bank_category_code(metadata, owner, fingerprint),
                ):
                    continue
                creditor, debtor = resolved_party_names_from_metadata(owner, payload, fingerprint, metadata)
                bank_ev = link_evidence(
                    owner, transaction.account_id, transaction.entry_reference, payload,
                    None, None, creditor, fingerprint, debtor=debtor,
                )
                token = self._candidate_token(
                    bank_ev, transaction.account_id, tx_row_id,
                    id_match=(transaction.account_id, transaction.entry_reference) in anchor_id_txs,
                    group=True,
                )
            except (AnalyticsError, ValueError, TypeError, KeyError, RecursionError, AttributeError):
                continue
            tx_key = (transaction.account_id, transaction.entry_reference)
            anchor_id_hit = tx_key in anchor_id_txs
            tx_match = _merchant_tx_match(
                payload, creditor, debtor, direction=direction, raw_nip=anchor.raw_nip,
                chain=anchor_chain, groups=anchor_groups, generic_tokens=anchor_generic,
                is_gateway=False, id_hit=anchor_id_hit,
            )
            matching_ev = []
            for ev_row in evidence_pool_all:
                if transaction.account_id not in ev_scopes[ev_row.id]:
                    continue
                if canonical_money(ev_row.total_amount) != tx_amount:
                    continue
                ev_distance = _date_distance(
                    payload, ev_row.receipt_date, document_kind=ev_row.document_kind, due_date=ev_row.due_date,
                )
                if ev_distance is None:
                    continue
                matching_ev.append((ev_row, tx_key in ev_id_txs_map[ev_row.id], ev_distance))
            has_id_evidence = any(item[1] for item in matching_ev)
            id_hit = anchor_id_hit or has_id_evidence
            strength = "id" if id_hit else tx_match["strength"]
            entry_ref_digest = entry_reference_digest(transaction.entry_reference)
            tx_summary = {
                "account_id": transaction.account_id,
                "entry_reference": entry_ref_digest,
                "amount": tx_amount,
                "currency": payload["currency"],
                "credit_debit_indicator": direction,
                "transaction_date": bank_ev["transaction_date"],
                "booking_date": bank_ev["booking_date"],
                "value_date": bank_ev["value_date"],
                "merchant_token_hit": tx_match["hit"],
                "match_strength": strength,
                "date_distance": distance,
                "evidence_fingerprint": fingerprint,
                "candidate_token": token,
            }
            rank_key = (
                not id_hit, not tx_match["hit"], not tx_match["nip_hit"],
                -tx_match["distinctive_score"], -tx_match["generic_score"],
                distance, entry_ref_digest, transaction.account_id,
            )
            ranked_txs.append((rank_key, {
                "tx": transaction, "payload": payload, "creditor": creditor, "debtor": debtor,
                "tx_amount": tx_amount, "distance": distance, "fingerprint": fingerprint,
                "token": token, "strength": strength, "anchor_id_hit": anchor_id_hit,
                "has_id_evidence": has_id_evidence, "matching_ev": matching_ev,
                "summary": tx_summary, "tx_match": tx_match, "entry_ref_digest": entry_ref_digest,
            }))
        ranked_txs.sort(key=lambda item: item[0])
        top_txs = [item[1] for item in ranked_txs[:MAX_GROUP_TX_CANDIDATES]]

        eligible_peers_union = {}
        eligible_ev_union = {}
        proposals = []
        anchor_ctx = (anchor, anchor_chain, anchor_payee_key, None)
        by_id = {row.id: row for row in (anchor, *peer_pool_all)}
        summary_cache = {}

        def summary_of(item_row):
            cached = summary_cache.get(item_row.id)
            if cached is None:
                cached = self._summary(session, item_row)
                summary_cache[item_row.id] = cached
            return cached

        for tx_info in top_txs:
            transaction = tx_info["tx"]
            payload = tx_info["payload"]
            matching_ev = sorted(tx_info["matching_ev"], key=lambda item: (not item[1], item[2], item[0].receipt_date, item[0].id))
            ev_domains = {
                value for ev_row, _, _ in matching_ev
                for value in (ev_row.forwarded_sender_domain, ev_row.payee_host) if value
            }
            for ev_row, _, _ in matching_ev:
                eligible_ev_union[ev_row.id] = ev_row
            tx_ctx = {
                "payload": payload, "creditor": tx_info["creditor"], "debtor": tx_info["debtor"],
                "direction": direction, "anchor_hit": tx_info["tx_match"]["hit"],
                "gateway_or_apple": tx_info["tx_match"]["bank_has_gateway"] or "apple" in tx_info["tx_match"]["haystack_words"],
                "has_id_evidence": tx_info["has_id_evidence"],
            }
            pooled = []
            for peer in peer_pool_all:
                if transaction.account_id not in peer_scopes[peer.id]:
                    continue
                peer_distance = _date_distance(
                    payload, peer.receipt_date, document_kind=peer.document_kind, due_date=peer.due_date,
                )
                if peer_distance is None:
                    continue
                peer_rank = self._group_peer_rank(
                    anchor_ctx, peer, peer_distance=peer_distance, tx_ctx=tx_ctx, ev_domains=ev_domains,
                )
                if peer_rank is not None:
                    pooled.append((peer_rank, peer))
            pooled.sort(key=lambda item: item[0])
            pooled_peers = [item[1] for item in pooled[:MAX_GROUP_POOL]]
            for peer in pooled_peers:
                eligible_peers_union[peer.id] = peer
            if not pooled_peers:
                continue
            same_day_merchant_ids = {
                item[1].id for item in pooled[:MAX_GROUP_POOL]
                if item[0][0] == 0 and item[1].receipt_date == anchor.receipt_date
            }
            peer_tuples = [(peer.id, canonical_money(peer.total_amount)) for peer in pooled_peers]
            best_zero_fee_ev = next(
                ((ev_row, ev_id_hit) for ev_row, ev_id_hit, _ in matching_ev
                 if ev_id_hit and _parse_fee(ev_row.fee_amount) == (True, None)),
                (None, False),
            )
            passes = [(best_zero_fee_ev[0], best_zero_fee_ev[1], None, tx_info["tx_amount"])]
            if best_zero_fee_ev[0] is not None:
                passes.append((None, False, None, tx_info["tx_amount"]))
            for ev_row, ev_id_hit, _ in matching_ev:
                ev_ok, ev_fee = _parse_fee(ev_row.fee_amount)
                if not ev_ok or ev_fee is None:
                    continue
                adj = _fee_adjusted_total(ev_row.total_amount, ev_fee)
                if adj is not None and compare_money(adj, anchor_total) > 0:
                    passes.append((ev_row, ev_id_hit, ev_fee, adj))
            zero_fee_groups = set()
            for ev_row, ev_id_hit, fee_amt, target_amount in passes:
                def is_group_valid(group_ids, *, _ev=ev_row, _fee=fee_amt):
                    if _fee is None and group_ids in zero_fee_groups:
                        return False
                    rows = [by_id[gid] for gid in group_ids]
                    all_rows = (*rows, *(() if _ev is None else (_ev,)))
                    if not _date_span_ok(all_rows):
                        return False
                    sum_parts = [r.total_amount for r in rows]
                    if _fee is not None:
                        sum_parts.append(_fee)
                    return canonical_money(sum_money(sum_parts)) == tx_info["tx_amount"]

                found, _steps = find_receipt_groups(
                    (anchor.id, anchor_total), peer_tuples, target_amount,
                    same_day_merchant_ids=same_day_merchant_ids, eligible=is_group_valid,
                )
                if fee_amt is None:
                    zero_fee_groups.update(found)
                strength = "id" if (tx_info["anchor_id_hit"] or ev_id_hit) else tx_info["tx_match"]["strength"]
                for group_ids in found:
                    member_rows = sorted(
                        (by_id[gid] for gid in group_ids),
                        key=lambda r: (r.receipt_date, r.id),
                    )
                    # Match detail/list ordering: receipt_date desc, id asc.
                    ordered = sorted(sorted(member_rows, key=lambda r: r.id), key=lambda r: r.receipt_date, reverse=True)
                    ordered_ids = [r.id for r in ordered]
                    members_sum = canonical_money(sum_money(r.total_amount for r in ordered))
                    proposals.append((
                        (_GROUP_STRENGTH_ORDER[strength], tx_info["distance"], len(ordered_ids),
                         transaction.account_id, tx_info["entry_ref_digest"], tuple(ordered_ids)),
                        {
                            "account_id": transaction.account_id,
                            "entry_reference": tx_info["entry_ref_digest"],
                            "amount": tx_info["tx_amount"],
                            "currency": tx_info["summary"]["currency"],
                            "credit_debit_indicator": direction,
                            "transaction_date": tx_info["summary"]["transaction_date"],
                            "booking_date": tx_info["summary"]["booking_date"],
                            "value_date": tx_info["summary"]["value_date"],
                            "match_strength": strength,
                            "date_distance": tx_info["distance"],
                            "evidence_fingerprint": tx_info["fingerprint"],
                            "candidate_token": tx_info["token"],
                            "fee_amount": fee_amt,
                            "evidence_receipt_id": None if ev_row is None else ev_row.id,
                            "members_sum": members_sum,
                            "member_receipt_ids": ordered_ids,
                            "member_receipts": [summary_of(r) for r in ordered],
                            "evidence": None if ev_row is None else summary_of(ev_row),
                        },
                    ))
        proposals.sort(key=lambda item: item[0])
        ordered_peers = sorted(sorted(eligible_peers_union.values(), key=lambda r: r.id),
                               key=lambda r: r.receipt_date, reverse=True)
        eligible_receipts = (
            [summary_of(anchor), *(summary_of(r) for r in ordered_peers)]
            if ordered_peers else []
        )
        ordered_evidence = sorted(sorted(eligible_ev_union.values(), key=lambda r: r.id),
                                  key=lambda r: r.receipt_date, reverse=True)
        return {
            "anchor_receipt_id": anchor.id,
            "transactions": [tx_info["summary"] for tx_info in top_txs],
            "proposals": [item[1] for item in proposals[:MAX_GROUP_PROPOSALS]],
            "eligible_receipts": eligible_receipts,
            "eligible_evidence": [summary_of(r) for r in ordered_evidence],
        }

    def group_candidates(self, owner, values):
        receipt_id = _validate_group_candidates_values(values)
        with self._read(owner, permission=None) as session:
            owner = self._owner(session, owner, "budget.receipts.match")
            row = self._owned(session, owner, receipt_id)
            result = self._group_candidates(session, owner, row)
            if result["transactions"]:
                result["no_bank_data"] = False
            elif _group_member_eligible(row, allow_imported=True) and not _receipt_in_group(session, owner, row.id):
                result["no_bank_data"] = self._no_bank_data(session, owner, _receipt_preview(row), for_group=True)
            else:
                result["no_bank_data"] = False
            return result

    def group_link(self, owner, values):
        if self._device_id is not None:
            raise DeviceTokenError(403, "budget_forbidden")
        link, members_input, ev_id, ev_ver, req_fee = _validate_group_link_values(values)
        with self.transaction() as session:
            owner = self._owner(session, owner, "budget.receipts.edit")
            if not self._match_allowed:
                raise DeviceTokenError(403, "budget_forbidden")
            now = self._now()
            self._purge(session, owner, now)
            account_id, reference, payload, fingerprint, creditor, debtor = self._open_group_bank_token(
                session, owner, link,
            )
            other_link = exists().where(
                Receipt.owner == owner, Receipt.linked_account_id == account_id,
                Receipt.linked_entry_ref == reference, Receipt.status.in_(("confirmed", "needs_review")),
            )
            if session.get(Leg, (account_id, reference)) is not None or session.scalar(
                select(other_link | _group_reservation(owner, account_id, reference))
            ):
                raise ReceiptError("budget_receipt_tx_already_linked", 409)
            member_rows = []
            for item in members_input:
                row = self._owned(session, owner, item["receipt_id"])
                if row.version != item["expected_version"]:
                    raise ReceiptError("budget_receipt_conflict", 409)
                member_rows.append(row)
            ev_row = None
            if ev_id is not None:
                ev_row = self._owned(session, owner, ev_id)
                if ev_row.version != ev_ver:
                    raise ReceiptError("budget_receipt_conflict", 409)
            all_rows = [*member_rows, *(() if ev_row is None else (ev_row,))]
            for row in all_rows:
                if row.linked_account_id is not None or _receipt_in_group(session, owner, row.id):
                    raise ReceiptError("budget_receipt_tx_already_linked", 409)
                if row.evidence_for_receipt_id is not None or row.status == "needs_review":
                    raise ReceiptError("budget_receipt_stale_source", 409)
                if row.status != "confirmed":
                    raise ReceiptError("budget_receipt_invalid_request", 400)
            tx_currency = payload["currency"]
            tx_direction = payload["credit_debit_indicator"]
            tx_amount = canonical_money(payload["amount"])
            expected_kind = "refund" if tx_direction == "CRDT" else "purchase"
            for row in member_rows:
                if (not _group_member_eligible(row, allow_imported=False)
                        or row.currency != tx_currency or row.receipt_kind != expected_kind
                        or _date_distance(payload, row.receipt_date,
                                          document_kind=row.document_kind, due_date=row.due_date) is None):
                    raise ReceiptError("budget_receipt_invalid_request", 400)
            if ev_row is not None:
                if (not _group_evidence_eligible(ev_row, allow_imported=False)
                        or ev_row.currency != tx_currency or ev_row.receipt_kind != expected_kind
                        or canonical_money(ev_row.total_amount) != tx_amount
                        or _date_distance(payload, ev_row.receipt_date,
                                          document_kind=ev_row.document_kind, due_date=ev_row.due_date) is None):
                    raise ReceiptError("budget_receipt_invalid_request", 400)
            if not _date_span_ok(all_rows):
                raise ReceiptError("budget_receipt_invalid_request", 400)
            scoped, _ = self._scope_accounts_for_rows(session, owner, all_rows, require_enabled_connection=True)
            if account_id not in scoped:
                raise ReceiptError("budget_receipt_stale_source", 409)
            if ev_row is None:
                if req_fee is not None:
                    raise ReceiptGroupError("budget_receipt_group_sum_mismatch", 400)
                stored_fee = None
            else:
                ev_ok, ev_fee = _parse_fee(ev_row.fee_amount)
                if not ev_ok or ev_fee != req_fee:
                    raise ReceiptGroupError("budget_receipt_group_sum_mismatch", 400)
                stored_fee = ev_fee
            sum_parts = [row.total_amount for row in member_rows]
            if stored_fee is not None:
                sum_parts.append(stored_fee)
            if canonical_money(sum_money(sum_parts)) != tx_amount:
                raise ReceiptGroupError("budget_receipt_group_sum_mismatch", 400)
            stored_evidence = evidence_json(group_link_evidence(
                owner, account_id, reference, payload, creditor, fingerprint,
                member_rows, stored_fee, None if ev_row is None else ev_row.id, debtor=debtor,
            ))
            group_id = str(uuid.uuid4())
            group = ReceiptLinkGroup(
                id=group_id, owner=owner, account_id=account_id, entry_reference=reference,
                currency=tx_currency, tx_amount=tx_amount, credit_debit_indicator=tx_direction,
                fee_amount=stored_fee, evidence_receipt_id=None if ev_row is None else ev_row.id,
                status="confirmed", linked_fingerprint=fingerprint, linked_evidence=stored_evidence,
                version=1, created_at=now, updated_at=now,
            )
            session.add(group)
            for row in member_rows:
                session.add(ReceiptLinkMember(group_id=group_id, receipt_id=row.id, owner=owner))
            for row in all_rows:
                before = audit_payload(row, "group_link", self._actor, token_id=self._device_id)
                row.version, row.updated_at = row.version + 1, now
                after = audit_payload(row, "group_link", self._actor, token_id=self._device_id)
                after["linked"] = True
                write_audit(session, owner, row, "group_link", before, after, now)
            write_group_audit(
                session, owner, group_id, "group_link", None,
                group_audit_payload(group, "group_link", len(member_rows), self._actor, token_id=self._device_id), now,
            )
            try:
                session.flush()
            except IntegrityError:
                raise ReceiptError("budget_receipt_tx_already_linked", 409) from None
            ordered = sorted(sorted(member_rows, key=lambda r: r.id), key=lambda r: r.receipt_date, reverse=True)
            return self._group_payload(session, group, ordered, ev_row, include_ok=True)

    def _dissolve_group(self, session, owner, group, now, *, action, exclude_receipt_id=None):
        members = list(session.scalars(select(Receipt).join(
            ReceiptLinkMember, ReceiptLinkMember.receipt_id == Receipt.id,
        ).where(
            ReceiptLinkMember.group_id == group.id, ReceiptLinkMember.owner == owner, Receipt.owner == owner,
        ).order_by(Receipt.receipt_date.desc(), Receipt.id)).all())
        evidence = None if group.evidence_receipt_id is None else self._owned(session, owner, group.evidence_receipt_id)
        before_group = group_audit_payload(group, action, len(members), self._actor, token_id=self._device_id)
        after_group = {**before_group, "status": "deleted"}
        rows = [*members, *(() if evidence is None else (evidence,))]
        before_rows = {row.id: {**audit_payload(row, action, self._actor, token_id=self._device_id), "linked": True} for row in rows}
        session.execute(delete(ReceiptLinkMember).where(
            ReceiptLinkMember.group_id == group.id, ReceiptLinkMember.owner == owner,
        ))
        session.delete(group)
        # Flush group and membership deletions before updating or deleting member/evidence receipt rows.
        session.flush()
        for row in rows:
            if row.id == exclude_receipt_id:
                continue
            row.status, row.version, row.updated_at = "confirmed", row.version + 1, now
            after_row = audit_payload(row, action, self._actor, token_id=self._device_id)
            write_audit(session, owner, row, action, before_rows[row.id], after_row, now)
        write_group_audit(session, owner, group.id, action, before_group, after_group, now)
        session.flush()
        return members, evidence

    def group_unlink(self, owner, values):
        if self._device_id is not None:
            raise DeviceTokenError(403, "budget_forbidden")
        group_id, expected_version = _validate_group_unlink_values(values)
        with self.transaction() as session:
            owner = self._owner(session, owner, "budget.receipts.edit")
            if not self._match_allowed:
                raise DeviceTokenError(403, "budget_forbidden")
            now = self._now()
            self._purge(session, owner, now)
            group = session.scalar(select(ReceiptLinkGroup).where(
                ReceiptLinkGroup.id == group_id, ReceiptLinkGroup.owner == owner,
            ))
            if group is None:
                raise ReceiptError("budget_receipt_not_found", 404)
            if group.version != expected_version:
                raise ReceiptError("budget_receipt_conflict", 409)
            members, evidence = self._dissolve_group(session, owner, group, now, action="group_unlinked")
            return {
                "ok": True,
                "unlinked": True,
                "group_id": group_id,
                "members": [self._summary(session, row) for row in members],
                "evidence": None if evidence is None else self._summary(session, evidence),
            }

    def image(self, owner, receipt_id):
        with self._read_with_opportunistic_purge(owner, "budget.receipts.view") as (session, owner, now):
            self._owned(session, owner, receipt_id, now=now)
        raise ReceiptError("budget_receipt_not_found", 404)

    def delete(self, owner, values):
        receipt_id, expected_version, dissolve_group, expected_group_version = _parse_delete_values(values)
        with self.transaction() as session:
            owner = self._owner(session, owner, "budget.receipts.add")
            now = self._now()
            self._purge(session, owner, now)
            row = self._owned(session, owner, receipt_id)
            own_draft = row.status == "draft" and (
                row.submitted_by == self._session_actor
                or (row.submitted_by is None and self._session_actor == owner)
            )
            if not own_draft:
                self._owner(session, owner, "budget.receipts.edit")
            if (row.linked_account_id is not None or dissolve_group) and not self._match_allowed:
                raise DeviceTokenError(403, "budget_forbidden")
            if row.version != expected_version:
                raise ReceiptError("budget_receipt_conflict", 409)
            if row.evidence_for_receipt_id is not None:
                raise ReceiptError("budget_receipt_stale_source", 409)
            group_link = _group_links_for_receipts(session, owner, [row.id]).get(row.id)
            if group_link is not None:
                group, _member_count = group_link
                if not dissolve_group:
                    raise ReceiptError("budget_receipt_in_group", 409)
                if group.version != expected_group_version:
                    raise ReceiptError("budget_receipt_conflict", 409)
                self._dissolve_group(session, owner, group, now, action="group_unlinked", exclude_receipt_id=row.id)
            elif dissolve_group:
                raise ReceiptError("budget_receipt_conflict", 409)
            tombstone_receipt(session, owner, row.id)
            session.execute(delete(Line).where(Line.receipt_id == row.id, Line.owner == owner))
            erase_receipt_audit(session, owner, row.id)
            session.delete(row)
            if self._device_id is not None:
                write_device_audit(session, owner, self._device_id, "receipt_delete", now, actor=self._actor)
            elif self._actor not in (None, owner):
                # The receipt's own audit is erased with it; the owner still learns who deleted one (#413).
                session.add(Audit(
                    owner=owner, subject_type=DELEGATED_DELETE, subject_id=self._actor, action="receipt_delete",
                    before_json="null", after_json=json.dumps({"actor": self._actor, "via": "browser"}),
                    changed_at=now,
                ))
            session.flush()
            return {"ok": True, "deleted": True}


def fold_for_match(value):
    from .receipt_parser import fold_text
    return fold_text(value)


def _like_escape(value):
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
