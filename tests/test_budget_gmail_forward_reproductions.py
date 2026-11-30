"""Exercise synthetic manual forwards through MIME parsing and the worker client."""
from copy import deepcopy
from dataclasses import replace
from email import policy
from email.parser import BytesParser
from html import escape
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from hestia.budget.gmail_message import GmailMessageProcessor
from hestia.budget.gmail_trust import PaymentSender
from hestia.budget.gmail_worker import ReceiptParserWorker, _render, _request_kind
from tests.test_budget_gmail_message import GMAIL_HASH, MESSAGE_ID, _metadata, _raw
from tests.test_budget_gmail_sync import SETTINGS


_FIXTURES = Path(__file__).parent / "fixtures" / "gmail" / "manual_forward"
_SETTINGS = replace(SETTINGS, owner_mailbox="owner@example.test", sender_allowlist=())
_LOG = "hestia.budget.gmail_message"


class GmailForwardReproductionTests(TestCase):
    def process(self, name, *, transform=None, render=_render, settings=_SETTINGS):
        raw = (_FIXTURES / f"{name}.eml").read_bytes()
        envelope = BytesParser(policy=policy.default).parsebytes(raw)
        if transform is not None:
            transform(envelope)
            raw = envelope.as_bytes()
        run = Mock()
        run.message.side_effect = [_metadata(envelope, size=len(raw)), _raw(raw)]
        worker = ReceiptParserWorker()
        with patch.object(worker, "_exchange", side_effect=lambda request, **_: render(request)) as exchange:
            processor = GmailMessageProcessor(settings, worker, discover_documents=True)
            result = processor.process(run, MESSAGE_ID, GMAIL_HASH)
        self.assertEqual((result.trust_path, result.rfc_message_id_hmac, result.document_provenance,
                          result.failed_gateway), ("owner_forward", None, None, None))
        if result.outcome == "imported":
            self.assertTrue(result.forwarded_manually)
        return result, [entry.args[0] for entry in exchange.call_args_list]

    def assert_pdf_import(self, result, requests):
        self.assertEqual((result.outcome, result.source_kind), ("imported", "attachment"))
        self.assertIsNotNone(result.invoice)
        self.assertEqual((result.invoice.invoice_number, result.invoice.amount, result.invoice.issue_date),
                         ("SYN-PDF-2026-17", "19.27", "2026-11-20"))
        pdf_requests = [request for request in requests if _request_kind(request[:1]) == b"P"]
        self.assertEqual(len(pdf_requests), 1)
        self.assertTrue(pdf_requests[0][1:].startswith(b"%PDF-"))

    def test_pdf_attachments_use_the_worker_for_declared_named_inline_and_rfc822_parts(self):
        for name in ("invoice_pdf_attachment", "invoice_octet_pdf_filename", "invoice_pdf_inline",
                     "invoice_rfc822_pdf", "invoice_rfc822_octet_pdf"):
            with self.subTest(fixture=name):
                self.assert_pdf_import(*self.process(name))

    def test_unnamed_octet_stream_pdf_reaches_worker_through_bounded_forward_chain(self):
        for name in ("invoice_octet_pdf_magic", "invoice_rfc822_octet_magic", "invoice_rfc822_nested_octet_magic"):
            with self.subTest(fixture=name):
                self.assert_pdf_import(*self.process(name))

    def test_nested_rfc822_checks_pdf_attachments_on_the_outer_and_middle_envelopes(self):
        for layer in ("outer", "middle"):
            def move_pdf(outer):
                middle = next(outer.iter_attachments()).get_payload(0)
                innermost = next(middle.iter_attachments()).get_payload(0)
                pdf = next(innermost.iter_attachments())
                innermost.set_payload([innermost.get_body()])
                target = outer if layer == "outer" else middle
                target.attach(pdf)

            with self.subTest(layer=layer):
                self.assert_pdf_import(*self.process("invoice_rfc822_nested_octet_magic", transform=move_pdf))

    def test_rfc822_beyond_depth_limit_does_not_reach_worker(self):
        def nest_one_more(outer):
            middle = next(outer.iter_attachments()).get_payload(0)
            inner = next(middle.iter_attachments()).get_payload(0)
            original = deepcopy(inner)
            inner.clear_content()
            inner.set_content("Example additional forward.")
            inner.replace_header("From", "Example Relay <relay@relay.example.test>")
            inner.add_attachment(original, filename="synthetic-deep-original.eml")

        result, requests = self.process("invoice_rfc822_nested_octet_magic", transform=nest_one_more)
        self.assertEqual((result.outcome, result.parse_failed_subcode, result.invoice),
                         ("skipped_non_receipt", "nested_depth", None))
        self.assertEqual(requests, [])

    def test_optional_plaintext_rejection_does_not_hide_pdf_invoice(self):
        def reject_text(request):
            return b"-text_lines" if request[:1].upper() == b"T" else _render(request)

        result, requests = self.process("invoice_pdf_attachment", render=reject_text)
        self.assert_pdf_import(result, requests)
        self.assertIn(b"T", [request[:1].upper() for request in requests])

    def test_unreadable_second_pdf_does_not_import_only_the_first(self):
        def add_unreadable(outer):
            outer.add_attachment(b"Synthetic non-PDF bytes", maintype="application", subtype="pdf",
                                 filename="synthetic-unreadable.pdf")

        with self.assertLogs(_LOG, "WARNING"):
            result, requests = self.process("invoice_pdf_attachment", transform=add_unreadable)
        self.assertEqual((result.outcome, result.parse_failed_reason, result.parse_failed_subcode, result.invoice),
                         ("parse_failed", "worker_rejected", "mime", None))
        self.assertEqual(sum(_request_kind(request[:1]) == b"P" for request in requests), 1)

    def test_pdf_invoice_wins_over_body_payment_from_configured_sender(self):
        def use_payment_body(outer):
            plain = BytesParser(policy=policy.default).parsebytes((_FIXTURES / "inline_en.eml").read_bytes())
            outer.get_body().set_content(plain.get_content())

        for require_auth in (True, False):
            with self.subTest(require_auth=require_auth):
                settings = replace(_SETTINGS, require_sender_authentication=require_auth,
                                   payment_senders=(PaymentSender("@merchant.example.test", "Fixture Supplies"),))
                payment, _ = self.process("inline_en", settings=settings)
                self.assertEqual(payment.outcome, "imported")
                self.assertIsNotNone(payment.payment)
                self.assertEqual(payment.payment.fields.total_amount, "17.25")
                result, requests = self.process("invoice_pdf_attachment", transform=use_payment_body, settings=settings)
                self.assert_pdf_import(result, requests)
                self.assertIsNone(result.payment)

    def test_declared_pdf_without_magic_is_rejected_before_the_socket_exchange(self):
        with self.assertLogs(_LOG, "WARNING") as logs:
            result, requests = self.process("invoice_declared_pdf_without_magic")
        self.assertEqual((result.outcome, result.parse_failed_reason, result.parse_failed_subcode, result.invoice),
                         ("parse_failed", "worker_rejected", "mime", None))
        self.assertEqual(logs.output, [f"WARNING:{_LOG}:gmail parse_failed reason=worker_rejected subcode=mime"])
        self.assertFalse(any(_request_kind(request[:1]) == b"P" for request in requests))

    def test_outlook_tnef_html_without_fields_and_missing_document_are_distinguished(self):
        for name, subcode in (("invoice_outlook_tnef", "unsupported_tnef"),
                              ("invoice_html_without_fields", "no_fields"),
                              ("invoice_no_document", "no_document")):
            with self.subTest(fixture=name), self.assertLogs(_LOG, "WARNING") as logs:
                result, requests = self.process(name)
                self.assertEqual((result.outcome, result.parse_failed_reason, result.parse_failed_subcode,
                                  result.invoice), ("parse_failed", "other", subcode, None))
                self.assertEqual(logs.output, [f"WARNING:{_LOG}:gmail parse_failed reason=other subcode={subcode}"])
                self.assertFalse(any(_request_kind(request[:1]) == b"P" for request in requests))

    def test_tnef_magic_in_octet_stream_reports_unsupported(self):
        def relabel_attachment(outer):
            next(outer.iter_attachments()).replace_header("Content-Type", "application/octet-stream")

        with self.assertLogs(_LOG, "WARNING") as logs:
            result, requests = self.process("invoice_outlook_tnef", transform=relabel_attachment)
        self.assertEqual((result.outcome, result.parse_failed_reason, result.parse_failed_subcode),
                         ("parse_failed", "other", "unsupported_tnef"))
        self.assertEqual(logs.output, [f"WARNING:{_LOG}:gmail parse_failed reason=other subcode=unsupported_tnef"])
        self.assertFalse(any(_request_kind(request[:1]) == b"P" for request in requests))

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

    def test_tnef_without_inline_marker_is_reported_as_unsupported(self):
        def remove_inline_marker(outer):
            outer.get_body().set_content("Example note accompanying an opaque Outlook attachment.")

        with self.assertLogs(_LOG, "WARNING"):
            result, requests = self.process("invoice_outlook_tnef", transform=remove_inline_marker)
        self.assertEqual((result.outcome, result.parse_failed_reason, result.parse_failed_subcode),
                         ("parse_failed", "other", "unsupported_tnef"))
        self.assertEqual(requests, [])

    def test_empty_declared_pdf_is_diagnosed_without_a_worker_call_for_the_pdf(self):
        def empty_pdf(outer):
            next(outer.iter_attachments()).set_payload("")

        with self.assertLogs(_LOG, "WARNING"):
            result, requests = self.process("invoice_pdf_attachment", transform=empty_pdf)
        self.assertEqual((result.outcome, result.parse_failed_subcode, result.invoice), ("parse_failed", "empty", None))
        self.assertFalse(any(_request_kind(request[:1]) == b"P" for request in requests))

    def test_mismatched_inline_alternatives_cannot_attribute_the_pdf_to_an_original_sender(self):
        def add_conflicting_html(outer):
            plain = outer.get_body()
            conflicting = plain.get_content().replace("accounts@vendor.example.test", "accounts@other.example.test")
            plain.add_alternative(f"<pre>{escape(conflicting)}</pre>", subtype="html")

        skipped, requests = self.process("invoice_pdf_attachment", transform=add_conflicting_html)
        self.assertEqual((skipped.outcome, skipped.parse_failed_subcode, skipped.invoice, skipped.sender_domain),
                         ("skipped_non_receipt", "invalid_forward", None, None))
        self.assertFalse(any(_request_kind(request[:1]) == b"P" for request in requests))

        relaxed = replace(_SETTINGS, require_sender_authentication=False)
        review, requests = self.process("invoice_pdf_attachment", transform=add_conflicting_html, settings=relaxed)
        self.assert_pdf_import(review, requests)
        self.assertIsNone(review.sender_domain)

    def test_optional_text_rejection_without_a_pdf_keeps_the_worker_subcode(self):
        def reject_text(request):
            return b"-text_lines" if request[:1].upper() == b"T" else _render(request)

        with self.assertLogs(_LOG, "WARNING") as logs:
            result, requests = self.process("invoice_html_without_fields", render=reject_text)
        self.assertEqual((result.outcome, result.parse_failed_reason, result.parse_failed_subcode, result.invoice),
                         ("parse_failed", "worker_rejected", "text_lines", None))
        self.assertEqual(logs.output, [f"WARNING:{_LOG}:gmail parse_failed reason=worker_rejected subcode=text_lines"])
        self.assertFalse(any(_request_kind(request[:1]) == b"P" for request in requests))

    def test_relaxed_forward_pdf_precedence_respects_discovery_limit(self):
        settings = replace(_SETTINGS, payment_senders=(PaymentSender("@vendor.example.test", "Fixture Supplies"),))
        relaxed = replace(settings, require_sender_authentication=False)

        with patch("hestia.budget.gmail_discovery._MAX_DISCOVERY_PDF_BYTES", 1):
            self.assert_pdf_import(*self.process("invoice_pdf_attachment", settings=settings))
            with self.assertLogs(_LOG, "WARNING"):
                result, requests = self.process("invoice_pdf_attachment", settings=relaxed)
        self.assertEqual((result.outcome, result.parse_failed_reason, result.parse_failed_subcode),
                         ("parse_failed", "discovery_pdf_too_large", "size"))
        self.assertFalse(any(_request_kind(request[:1]) == b"P" for request in requests))
