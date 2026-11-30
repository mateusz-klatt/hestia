"""Recognize user-password PDFs on every supported manual-forward path."""

from dataclasses import replace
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
    def _process(self, password, *, settings=_SETTINGS, inner_attachment=False, missing_inner=False):
        name = "invoice_rfc822_pdf.eml" if inner_attachment else "invoice_pdf_attachment.eml"
        envelope = BytesParser(policy=policy.default).parsebytes((_FIXTURES / name).read_bytes())
        if missing_inner:
            envelope.get_body().set_content("Synthetic cover note.")
        attachment = next(envelope.iter_attachments())
        if inner_attachment:
            attachment = next(attachment.get_payload(0).iter_attachments())
        attachment.set_content(_invoice_pdf(password), maintype="application", subtype="pdf", filename="example.pdf")
        raw = envelope.as_bytes()
        run = Mock()
        run.message.side_effect = [_metadata(envelope, size=len(raw)), _raw(raw)]
        worker = ReceiptParserWorker()
        with patch.object(worker, "_exchange", side_effect=lambda request, **_: _render(request)):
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
