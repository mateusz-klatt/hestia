"""Recognize user-password PDFs on every supported manual-forward path."""

from dataclasses import replace
from datetime import date
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from hestia.budget.gmail_message import GmailMessageProcessor
from hestia.budget.gmail_trust import PaymentSender
from hestia.budget.gmail_worker import ReceiptParserWorker, _render
from tests.test_budget_gmail_message import GMAIL_HASH, MESSAGE_ID, _metadata, _raw
from tests.test_budget_gmail_sync import SETTINGS
from tests.test_budget_gmail_worker import _pdf_text, _pdf_writer, _write_pdf


_FIXTURES = Path(__file__).parent / "fixtures" / "gmail" / "manual_forward"
_SETTINGS = replace(SETTINGS, owner_mailbox="owner@example.test", sender_allowlist=())
_SELLER = "accounts@vendor.example.test"


def _invoice_pdf(password):
    writer = _pdf_writer(_pdf_text(
        b"Invoice number: SYN-LOCK-2026-17", b"Seller: Fixture Supplies", b"Date of issue: 2026-11-20",
        b"Date due: 2026-12-04", b"Total amount: 19.27 PLN",
    ), flate=True)
    writer.encrypt(user_password=password, owner_password="synthetic owner password", algorithm="AES-256")
    return _write_pdf(writer)


class GmailForwardEncryptedTests(TestCase):
    def _process(self, password, *, settings=_SETTINGS, inner_attachment=False, missing_inner=False,
                 nested=False, readable_second=False, readable_on_outer=False, body=None, render=_render):
        name = ("invoice_rfc822_nested_octet_magic.eml" if nested else
                "invoice_rfc822_pdf.eml" if inner_attachment else "invoice_pdf_attachment.eml")
        envelope = BytesParser(policy=policy.default).parsebytes((_FIXTURES / name).read_bytes())
        if missing_inner:
            envelope.get_body().set_content("Synthetic cover note.")
        original = envelope
        for _ in range(2 if nested else int(inner_attachment)):
            original = next(original.iter_attachments()).get_payload(0)
        if body is not None:
            original.get_body().set_content(body)
        attachment = next(original.iter_attachments())
        if readable_second:
            target = envelope if readable_on_outer else original
            target.add_attachment(attachment.get_payload(decode=True), maintype="application", subtype="pdf",
                                  filename="readable.pdf")
        attachment.set_content(_invoice_pdf(password), maintype="application", subtype="pdf", filename="example.pdf")
        raw = envelope.as_bytes()
        run = Mock()
        run.message.side_effect = [_metadata(envelope, size=len(raw)), _raw(raw)]
        worker = ReceiptParserWorker()
        with patch.object(worker, "_exchange", side_effect=lambda request, **_: render(request)):
            return GmailMessageProcessor(settings, worker, discover_documents=True).process(run, MESSAGE_ID, GMAIL_HASH)

    def test_password_protected_forward_has_review_reason_in_all_pdf_routes(self):
        document_sender = PaymentSender(_SELLER, "Fixture Supplies")
        for kwargs in (
            {},
            {"settings": replace(_SETTINGS, document_senders=(document_sender,))},
            {"settings": replace(_SETTINGS, sender_allowlist=(_SELLER,)), "inner_attachment": True},
            {"settings": replace(_SETTINGS, require_sender_authentication=False), "missing_inner": True},
        ):
            with self.subTest(**kwargs):
                result = self._process("synthetic user password", **kwargs)
                self.assertEqual((result.outcome, result.trust_path, result.source_kind, result.review_reason,
                                  result.diagnostic_reason, result.forwarded_manually),
                                 ("imported", "owner_forward", "attachment", "encrypted_pdf", "worker_rejected", True))
                self.assertEqual((result.invoice, result.payment, result.card_required, result.rfc_message_id_hmac,
                                  result.document_provenance), (None, None, False, None, None))

    def test_empty_user_password_forward_still_extracts_invoice(self):
        result = self._process("")
        self.assertEqual((result.outcome, result.trust_path, result.source_kind, result.review_reason),
                         ("imported", "owner_forward", "attachment", None))
        self.assertEqual((result.invoice.invoice_number, result.invoice.amount, result.invoice.issue_date),
                         ("SYN-LOCK-2026-17", "19.27", "2026-11-20"))

    def test_password_protected_pdf_does_not_hide_readable_second_pdf(self):
        sender = PaymentSender(_SELLER, "Fixture Supplies")
        for settings in (
            _SETTINGS,
            replace(_SETTINGS, document_senders=(sender,)),
            replace(_SETTINGS, sender_allowlist=(_SELLER,)),
            replace(_SETTINGS, require_sender_authentication=False),
        ):
            with self.subTest(settings=settings):
                result = self._process("synthetic user password", settings=settings, inner_attachment=True,
                                       readable_second=True)
                self.assertEqual((result.outcome, result.forwarded_manually, result.review_reason),
                                 ("imported", True, None))
                self.assertIsNone(result.document_provenance)
                self.assertIsNone(result.rfc_message_id_hmac)
                self.assertEqual((result.invoice.invoice_number, result.invoice.amount, result.invoice.issue_date),
                                 ("SYN-PDF-2026-17", "19.27", "2026-11-20"))

    def test_password_protected_pdf_does_not_hide_payment_body(self):
        sender = PaymentSender(_SELLER, "Fixture Supplies")
        settings = replace(_SETTINGS, payment_senders=(sender,))
        for kwargs in (
            {"settings": settings, "inner_attachment": True},
            {"settings": replace(settings, document_senders=(sender,)), "inner_attachment": True},
            {"settings": replace(settings, sender_allowlist=(_SELLER,)), "inner_attachment": True},
            {"settings": settings, "nested": True},
        ):
            with self.subTest(**kwargs):
                result = self._process("synthetic user password", body="Thank you.\nAmount paid: 17.25 PLN", **kwargs)
                self.assertEqual((result.outcome, result.forwarded_manually, result.review_reason, result.invoice),
                                 ("imported", True, None, None))
                self.assertEqual((result.payment.fields.total_amount, result.payment.receipt_date),
                                 ("17.25", date(2026, 11, 20)))
                self.assertEqual((result.rfc_message_id_hmac, result.failed_gateway, result.payment.sender_hmac,
                                  result.payment.order_reference_hmac, result.payment.gateway_ref_hmac), (None,) * 5)

    def test_readable_outer_pdf_still_precedes_payment_after_encrypted_inner_pdf(self):
        sender = PaymentSender(_SELLER, "Fixture Supplies")
        settings = replace(_SETTINGS, payment_senders=(sender,), sender_allowlist=(_SELLER,))
        result = self._process("synthetic user password", settings=settings, inner_attachment=True,
                               readable_second=True, readable_on_outer=True, body="Amount paid: 17.25 PLN")
        self.assertEqual((result.outcome, result.forwarded_manually, result.review_reason, result.payment),
                         ("imported", True, None, None))
        self.assertEqual((result.invoice.invoice_number, result.invoice.amount), ("SYN-PDF-2026-17", "19.27"))

    def test_password_protected_pdf_keeps_review_reason_when_body_is_rejected(self):
        sender = PaymentSender(_SELLER, "Fixture Supplies")
        settings = replace(_SETTINGS, payment_senders=(sender,), document_senders=(sender,))

        def render(request):
            return b"-text_size" if request[:1] == b"t" else _render(request)

        for kwargs in ({"inner_attachment": True}, {"nested": True}):
            with self.subTest(**kwargs):
                result = self._process("synthetic user password", settings=settings, render=render, **kwargs)
                self.assertEqual((result.outcome, result.review_reason, result.invoice, result.payment),
                                 ("imported", "encrypted_pdf", None, None))
