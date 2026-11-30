"""Exercise ambiguous and unreadable attachments on a manual forward."""

from dataclasses import replace
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from hestia.budget.gmail_message import GmailMessageProcessor
from hestia.budget.gmail_trust import PaymentSender
from hestia.budget.gmail_worker import PDFUnsupported
from tests.test_budget_gmail_message import GMAIL_HASH, MESSAGE_ID, _metadata, _raw
from tests.test_budget_gmail_sync import SETTINGS


_FORWARD = Path(__file__).parent / "fixtures" / "gmail" / "manual_forward" / "invoice_inline.eml"
_PDF = b"%PDF-synthetic attachment"


class GmailForwardDiscoveryTests(TestCase):
    def setUp(self):
        self.settings = replace(SETTINGS, owner_mailbox="owner@example.test", sender_allowlist=(),
                                require_sender_authentication=True)
        self.message = BytesParser(policy=policy.default).parsebytes(_FORWARD.read_bytes())
        self.worker = Mock()

    def _process(self, *, pdf_result=None):
        def parse(kind, payload):
            if kind != "pdf":
                return payload.decode("utf-8")
            if isinstance(pdf_result, Exception):
                raise pdf_result
            return pdf_result

        self.worker.parse.side_effect = parse
        raw = self.message.as_bytes()
        run = Mock()
        run.message.side_effect = [_metadata(self.message, size=len(raw)), _raw(raw)]
        return GmailMessageProcessor(self.settings, self.worker).process(run, MESSAGE_ID, GMAIL_HASH)

    def test_unreadable_pdf_cannot_hide_a_second_invoice(self):
        self.message.add_attachment(_PDF, maintype="application", subtype="pdf")
        for worker_result, reason in ((PDFUnsupported(), "pdf_unsupported"), ("", "pdf_no_text")):
            with self.subTest(reason=reason):
                with self.assertLogs("hestia.budget.gmail_message", level="WARNING"):
                    result = self._process(pdf_result=worker_result)
                self.assertEqual((result.trust_path, result.outcome, result.parse_failed_reason, result.invoice),
                                 ("owner_forward", "parse_failed", reason, None))

    def test_conflicting_inline_and_pdf_amounts_cannot_create_a_receipt(self):
        self.message.add_attachment(_PDF, maintype="application", subtype="pdf")
        pdf_text = (
            "Invoice number: SYN-2026-17\nSeller: Fixture Supplies\nDate of issue: 2026-11-04\n"
            "Date due: 2026-12-04\nTotal amount: 22.13 PLN\n"
        )
        with self.assertLogs("hestia.budget.gmail_message", level="WARNING"):
            result = self._process(pdf_result=pdf_text)
        self.assertEqual((result.outcome, result.parse_failed_reason, result.invoice),
                         ("parse_failed", "multiple_documents", None))

    def test_oversized_pdf_is_not_sent_to_worker(self):
        self.message.add_attachment(_PDF, maintype="application", subtype="pdf")
        with patch("hestia.budget.gmail_message.MAX_PDF_BYTES", len(_PDF) - 1):
            result = self._process()
        self.assertEqual((result.outcome, result.invoice), ("skipped_oversized", None))
        self.assertNotIn("pdf", [call.args[0] for call in self.worker.parse.call_args_list])

    def test_inline_document_uses_configured_original_sender_merchant(self):
        body = self.message.get_content().replace("Seller: Fixture Supplies\n", "")
        self.message.set_content(body)
        self.settings = replace(self.settings, document_senders=(
            PaymentSender("@vendor.example.test", "Configured Fixture Supplier"),
        ))
        result = self._process()
        self.assertEqual((result.outcome, result.trust_path, result.forwarded_manually, result.sender_domain,
                          result.card_required, result.invoice.issuer),
                         ("imported", "owner_forward", True, "vendor.example.test", False, "Configured Fixture Supplier"))
