"""Exercise synthetic manual forwards through MIME parsing and the worker client."""
from dataclasses import replace
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from hestia.budget.gmail_message import GmailMessageProcessor
from hestia.budget.gmail_worker import ReceiptParserWorker, _render
from tests.test_budget_gmail_message import GMAIL_HASH, MESSAGE_ID, _metadata, _raw
from tests.test_budget_gmail_sync import SETTINGS


_FIXTURES = Path(__file__).parent / "fixtures" / "gmail" / "manual_forward"
_SETTINGS = replace(SETTINGS, owner_mailbox="owner@example.test", sender_allowlist=())
_LOG = "hestia.budget.gmail_message"


class GmailForwardReproductionTests(TestCase):
    def process(self, name):
        raw = (_FIXTURES / f"{name}.eml").read_bytes()
        envelope = BytesParser(policy=policy.default).parsebytes(raw)
        run = Mock()
        run.message.side_effect = [_metadata(envelope, size=len(raw)), _raw(raw)]
        worker = ReceiptParserWorker()
        with patch.object(worker, "_exchange", side_effect=lambda request, **_: _render(request)) as exchange:
            result = GmailMessageProcessor(_SETTINGS, worker).process(run, MESSAGE_ID, GMAIL_HASH)
        self.assertEqual((result.trust_path, result.forwarded_manually, result.rfc_message_id_hmac,
                          result.document_provenance), ("owner_forward", True, None, None))
        return result, [entry.args[0] for entry in exchange.call_args_list]

    def test_pdf_attachments_use_the_worker_for_declared_named_inline_and_rfc822_parts(self):
        for name in ("invoice_pdf_attachment", "invoice_octet_pdf_filename", "invoice_pdf_inline",
                     "invoice_rfc822_pdf", "invoice_rfc822_octet_pdf"):
            with self.subTest(fixture=name):
                result, requests = self.process(name)
                self.assertEqual((result.outcome, result.source_kind, result.invoice.invoice_number,
                                  result.invoice.amount, result.invoice.issue_date),
                                 ("imported", "attachment", "SYN-PDF-2026-17", "19.27", "2026-11-20"))
                pdf_requests = [request for request in requests if request[:1].upper() == b"P"]
                self.assertEqual(len(pdf_requests), 1)
                self.assertTrue(pdf_requests[0][1:].startswith(b"%PDF-"))

    def test_unnamed_octet_stream_pdf_is_ignored_before_the_worker(self):
        for name in ("invoice_octet_pdf_magic", "invoice_rfc822_octet_magic", "invoice_rfc822_nested_octet_magic"):
            with self.subTest(fixture=name), self.assertLogs(_LOG, "WARNING") as logs:
                result, requests = self.process(name)
                self.assertEqual((result.outcome, result.parse_failed_reason, result.parse_failed_subcode,
                                  result.invoice), ("parse_failed", "other", "no_fields", None))
                self.assertEqual(logs.output, [f"WARNING:{_LOG}:gmail parse_failed reason=other subcode=no_fields"])
                self.assertFalse(any(request[:1].upper() == b"P" for request in requests))

    def test_declared_pdf_without_magic_is_rejected_before_the_socket_exchange(self):
        with self.assertLogs(_LOG, "WARNING") as logs:
            result, requests = self.process("invoice_declared_pdf_without_magic")
        self.assertEqual((result.outcome, result.parse_failed_reason, result.parse_failed_subcode, result.invoice),
                         ("parse_failed", "worker_rejected", "mime", None))
        self.assertEqual(logs.output, [f"WARNING:{_LOG}:gmail parse_failed reason=worker_rejected subcode=mime"])
        self.assertFalse(any(request[:1].upper() == b"P" for request in requests))

    def test_outlook_tnef_html_without_fields_and_missing_document_are_distinguished(self):
        for name, subcode in (("invoice_outlook_tnef", "unsupported_tnef"),
                              ("invoice_html_without_fields", "no_fields"),
                              ("invoice_no_document", "no_document")):
            with self.subTest(fixture=name), self.assertLogs(_LOG, "WARNING") as logs:
                result, requests = self.process(name)
                self.assertEqual((result.outcome, result.parse_failed_reason, result.parse_failed_subcode,
                                  result.invoice), ("parse_failed", "other", subcode, None))
                self.assertEqual(logs.output, [f"WARNING:{_LOG}:gmail parse_failed reason=other subcode={subcode}"])
                self.assertFalse(any(request[:1].upper() == b"P" for request in requests))

    def test_html_only_quoted_printable_and_base64_bodies_reach_the_worker(self):
        for name, prefix, kinds in (
            ("invoice_html_only", "HTML", [b"H", b"T"]),
            ("invoice_quoted_printable", "QP", [b"T"]),
            ("invoice_base64_text", "B64", [b"T"]),
        ):
            with self.subTest(fixture=name):
                result, requests = self.process(name)
                self.assertEqual((result.outcome, result.source_kind, result.invoice.invoice_number),
                                 ("imported", "email", f"SYN-{prefix}-2026-17"))
                self.assertEqual([request[:1].upper() for request in requests], kinds)
