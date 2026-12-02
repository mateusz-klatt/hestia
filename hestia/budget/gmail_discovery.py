"""Extract structured purchase documents for subsequent owner-card corroboration."""
from __future__ import annotations

import re
from dataclasses import replace
from itertools import chain, islice

from .gmail_document import ImportedDocument, extract_document
from .gmail_invoice import _FORWARDED_INVOICE_NUMBERS, extract_invoice
from .gmail_payment import _CURRENCY, _body_marker, _subject_rejected, confirms_order_cancellation, purchase_payment_scope
from .gmail_trust import _is_forward_marker, classify_sender, forward_sender_domain, inline_forward_body
from .gmail_worker import WorkerRejected
from .receipt_parser import fold_text

# A discovery hit may contain two body alternatives and several small PDFs.
# Limit worker calls even if a single Gmail message contains many attachments.
_MAX_PARTS = 8
_MAX_DISCOVERY_PDF_BYTES = 2 * 1024 * 1024
_NOTICE = re.compile(
    r"\b(?:(?:faktura |invoice )?pro[ -]?forma|quotation|payment reminder"
    r"|przypomnienie o płatności)\b", re.IGNORECASE,
)
_REVERSAL_SUBJECT = re.compile(
    r"\b(?:anulowan\w*|cancell?ed|cancellation|returned|"
    r"return (?:confirmation|notice|approved|received|completed)|"
    r"corrected invoice|invoice correction|credit memo)\b"
)
_REVERSAL_HEADING = re.compile(
    r"^(?:credit (?:note|memo)|corrected invoice|invoice correction|"
    r"(?:potwierdzenie )?anulowanie (?:zamowienia|platnosci|transakcji)|"
    r"(?:order )?cancell?ation (?:confirmation|notice)|"
    r"return (?:confirmation|notice|approved|received|completed)|"
    r"(?:zwrot (?:srodkow|platnosci|pieniedzy|za zamowienie|towaru)|"
    r"zwrot|dokonano zwrotu|refund|return|korekta|anulowanie|anulowan[aeoy]|cancell?ed|returned|(?:order )?cancell?ation)"
    r"(?=\s*[:#–-]|\s+\d|\s*[.!]?$))\b"
)
_REFUND_AMOUNT = re.compile(
    r"^(?:(?:zwrot|dokonano zwrotu)(?: srodkow| platnosci| pieniedzy)? w kwocie"
    r"|(?:your )?refund of|refund amount)\b"
    rf" *[:=]? *(?:(?:{_CURRENCY}|zl) *)?[-−]? *[0-9]",
    re.IGNORECASE,
)
_REVERSAL_STATUS = re.compile(
    r"\b(?:(?:zamowienie|platnosc|transakcja) (?:zostal[ao] )?anulowan[aeo]|"
    r"(?:order|payment|transaction) (?:(?:has been|was|is now) )?cancell?ed|"
    r"(?:anulowalismy|anulowano) (?:zamowienie|platnosc|transakcje)|"
    r"(?:zwrot|refund|return) (?:(?:has been|was|zostal) )?"
    r"(?:issued|processed|approved|received|completed|zlecony|wykonany|przyjety|zaakceptowany)|"
    r"(?:otrzymalismy|przyjelismy|zaakceptowalismy|zlecilismy) zwrot|"
    r"(?:we (?:issued|processed|approved) (?:a |your )?(?:refund|return))|"
    r"(?:we (?:have )?refunded|zwrocilismy) (?:your|the|ci|twoje|platnosc|srodki)|"
    r"(?:faktura korygujaca|korekta faktury|credit note|credit memo)\b)"
)
_CONDITIONAL = re.compile(r"^(?:if\b|jesli\b|jezeli\b|w przypadku\b)")


def _body_reversal(line):
    line = " ".join(fold_text(line).split()).lstrip("-*• ")
    return bool(_REVERSAL_HEADING.match(line) or _REFUND_AMOUNT.match(line)
                or (not _CONDITIONAL.match(line) and _REVERSAL_STATUS.search(line)))


_STAGE_PRIORITY = {"heading": 1, "rejected": 2, "number": 3, "date": 4, "total": 5, "seller": 6}


def _better_stage(current: str | None, candidate: str) -> str:
    return candidate if current is None or _STAGE_PRIORITY[candidate] > _STAGE_PRIORITY[current] else current


def _no_fields_stage(pdf_stage: str | None, body_stage: str | None) -> str:
    if pdf_stage is not None:
        return pdf_stage
    return body_stage if body_stage not in (None, "heading") else "no_pdf"


def _extract_purchase(text, *, pdf=False, merchant="", review_pdf=False, stage_out=None):
    invoice = extract_invoice(text) if review_pdf else None
    document = extract_document(text, merchant=merchant, allow_unnumbered_receipt=not review_pdf, pdf=pdf,
                                review_invoice=review_pdf and invoice is None, stage_out=stage_out)
    if document is not None:
        return document
    if not review_pdf:
        invoice = extract_invoice(text)
    if (invoice is None or invoice.issue_date is None
            or not _FORWARDED_INVOICE_NUMBERS[invoice.issuer].fullmatch(invoice.invoice_number)):
        return None
    return ImportedDocument(invoice.issuer, invoice.nip, invoice.invoice_number, invoice.amount, invoice.currency,
                            invoice.issue_date, invoice.due_date, "invoice", False, None)


def _record_body_review(text, *, merchant, selected, review_body, conflict, body_stage):
    stages: list[str] = []
    body_doc = _extract_purchase(text, pdf=False, merchant=merchant, review_pdf=True, stage_out=stages)
    if body_doc is None:
        return review_body, conflict, _better_stage(body_stage, stages[-1])
    if (selected is not None and body_doc != selected) or (review_body is not None and body_doc != review_body):
        return review_body, True, body_stage
    return body_doc, conflict, body_stage


def _subject_rejection(subjects, *, review_only: bool) -> tuple[bool, bool]:
    """Return (rejected, shipping_only) for a message's Subject headers."""
    if any(confirms_order_cancellation(str(subject)) or _subject_rejected(str(subject), None, allow_shipping=True)
           or _NOTICE.search(str(subject)) or _REVERSAL_SUBJECT.search(fold_text(str(subject)))
           or _body_reversal(str(subject))
           for subject in subjects):
        return True, False
    shipping = any(_subject_rejected(str(subject), None) for subject in subjects)
    return shipping and not review_only, shipping


def _lines_rejection(lines, *, allow_shipping: bool) -> tuple[bool, bool]:
    """Return (rejected, shipping_only) for one rendered MIME part."""
    if any(_body_marker(line, None, allow_shipping=allow_shipping) or _NOTICE.match(line)
           or confirms_order_cancellation(line) or _body_reversal(line) for line in lines):
        return True, False
    return False, allow_shipping and any(_body_marker(line, None) for line in lines)


def discover_document(processor, message, pending, *, attachment_envelopes=(), attachments_only=False,
                      review_merchant=None, inline_html=None):
    """Extract a purchase for manual review or for corroboration against a unique bank match."""
    from .gmail_message import (
        _PartOversized, _document_parts, _document_payload, _has_tnef_attachment, _parse_failed, _pdf_parts,
        _worker_failure,
    )

    rejected, shipping_notice = _subject_rejection(message.get_all("Subject", ()), review_only=pending.review_only)
    if rejected:
        return replace(pending, outcome="skipped_non_receipt")
    parts = ((kind, part, message) for kind, part in _document_parts(message))
    if inline_html is not None:
        parts = chain(parts, (("inline_html", inline_html, attachment_envelopes[0]),))
    parts = chain(parts, (("pdf", part, outer) for outer in attachment_envelopes for part in _pdf_parts(outer)))
    parts = list(islice(parts, _MAX_PARTS + 1))
    if len(parts) > _MAX_PARTS:
        return None if review_merchant is None else _parse_failed(pending, "other", "part_limit")
    # Check the decoded PDFs before sending any part of an untrusted discovery hit to the worker.
    pdf_payloads = {part: part.get_payload(decode=True) or b"" for kind, part, _ in parts if kind == "pdf"}
    if shipping_notice and not pdf_payloads:
        return replace(pending, outcome="skipped_non_receipt")
    if attachments_only and not pdf_payloads:
        return None
    oversized_envelopes = {envelope for kind, part, envelope in parts
                           if kind == "pdf" and len(pdf_payloads[part]) > _MAX_DISCOVERY_PDF_BYTES}
    settings = processor.settings
    if review_merchant is None or processor.discover_documents:
        for envelope in oversized_envelopes:
            if attachments_only or pending.review_only or classify_sender(
                envelope.raw_items(), settings.sender_allowlist, settings.spouse_forward_senders,
                getattr(settings, "owner_mailbox", None),
                document_senders=getattr(settings, "document_senders", ()),
                require_authentication=processor.require_auth,
            ) != "direct_allowlist":
                return _parse_failed(pending, "discovery_pdf_too_large")
    selected = None
    source_kind = "email"
    payment_lines = []
    body_failure = None
    encrypted = None
    review_body_selected = None
    review_body_conflict = False
    pdf_stage = None
    body_stage = None
    for kind, part, _ in parts:
        render_kind = "html" if kind == "inline_html" else kind
        try:
            payload = _document_payload(render_kind, part, decoded=pdf_payloads.get(part))
            if not payload:
                if render_kind == "pdf" and review_merchant is not None:
                    return _parse_failed(pending, "pdf_no_text")
                continue
            text = processor._parse_document_text(render_kind, payload, pending)
        except WorkerRejected as error:
            failure = _worker_failure(pending, error)
            if failure.review_reason is not None:
                encrypted = failure
                continue
            if review_merchant is None:
                return None
            if isinstance(error, _PartOversized):
                return replace(pending, outcome="skipped_oversized")
            # Except for password protection, unreadable PDFs still fail closed.
            if render_kind == "pdf":
                return failure
            body_failure = failure
            continue
        if kind == "inline_html":
            if sum(_is_forward_marker(line) for line in text.splitlines()) != 1:
                continue
            text = inline_forward_body(text)
        pdf = render_kind == "pdf"
        if pdf and not text.strip():
            return None if review_merchant is None else _parse_failed(pending, "pdf_no_text")
        lines = [line.strip() for line in text.splitlines()]
        rejected, body_shipping = _lines_rejection(
            lines, allow_shipping=pending.review_only and bool(pdf_payloads) and not pdf,
        )
        if rejected:
            return replace(pending, outcome="skipped_non_receipt")
        if body_shipping:
            shipping_notice = True
            selected = None
        payment_lines.extend(lines)
        if (attachments_only or shipping_notice) and not pdf:
            continue
        stages: list[str] = []
        document = _extract_purchase(
            text, pdf=pdf, merchant=review_merchant or "", review_pdf=pdf and pending.review_only, stage_out=stages,
        )
        if document is None and pending.review_only and not pdf and not pdf_payloads:
            body_merchant = (
                review_merchant if review_merchant is not None else (forward_sender_domain(message) or "")[:128]
            )
            review_body_selected, review_body_conflict, body_stage = _record_body_review(
                text, merchant=body_merchant, selected=selected,
                review_body=review_body_selected, conflict=review_body_conflict, body_stage=body_stage,
            )
            continue
        if document is None:
            if pdf:
                pdf_stage = _better_stage(pdf_stage, stages[-1])
            else:
                body_stage = _better_stage(body_stage, stages[-1])
            continue
        if review_body_selected is not None and document != review_body_selected:
            return None if review_merchant is None else _parse_failed(pending, "multiple_documents")
        if selected is not None and document != selected:
            return None if review_merchant is None else _parse_failed(pending, "multiple_documents")
        if selected is None or pdf and source_kind != "attachment":
            selected = document
        elif pdf and selected.items != document.items:
            selected = replace(selected, items=())
        if pdf:
            source_kind = "attachment"
    if review_body_conflict:
        return None if review_merchant is None else _parse_failed(pending, "multiple_documents")
    if review_merchant is not None and selected is None and review_body_selected is not None:
        selected = review_body_selected
    if selected is None:
        if encrypted is not None:
            return encrypted
        if review_merchant is None:
            return None
        if shipping_notice:
            return replace(pending, outcome="skipped_non_receipt")
        if body_failure is not None:
            return body_failure
        if _has_tnef_attachment(message, *attachment_envelopes):
            return _parse_failed(pending, "other", "unsupported_tnef")
        if payment_lines:
            return _parse_failed(pending, "other", "no_fields", stage=_no_fields_stage(pdf_stage, body_stage))
        return _parse_failed(pending, "other", "no_document")
    last4, payment_method = purchase_payment_scope(payment_lines)
    selected = replace(selected, card_last4=last4, payment_method=payment_method)
    return replace(processor._document_result(message, pending, selected, source_kind), card_required=review_merchant is None)
