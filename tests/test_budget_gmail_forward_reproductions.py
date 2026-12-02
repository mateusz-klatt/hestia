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
        for name, subcode, expected_log in (
            ("invoice_outlook_tnef", "unsupported_tnef", "gmail parse_failed reason=other subcode=unsupported_tnef"),
            ("invoice_html_without_fields", "no_fields", "gmail parse_failed reason=other subcode=no_fields stage=number"),
            ("invoice_no_document", "no_document", "gmail parse_failed reason=other subcode=no_document"),
        ):
            with self.subTest(fixture=name), self.assertLogs(_LOG, "WARNING") as logs:
                result, requests = self.process(name)
                self.assertEqual((result.outcome, result.parse_failed_reason, result.parse_failed_subcode,
                                  result.invoice), ("parse_failed", "other", subcode, None))
                self.assertEqual(logs.output, [f"WARNING:{_LOG}:{expected_log}"])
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

    def test_manual_forward_review_body_fallback_pdf_precedence_and_conflicts(self):
        def review_body_only(outer):
            outer.get_body().set_content(
                "---------- Forwarded message ---------\n"
                "From: Billing <billing@vendor.example.test>\n"
                "Date: Fri, 20 Nov 2026 10:00:00 +0100\n"
                "Subject: Dokument rozliczeniowy\n\n"
                "Faktura\nNr faktury: BODY-2026-1\nWystawca: Fixture Body Vendor\n"
                "Data i miejsce wystawienia: Warszawa, 20.11.2026\nRazem brutto: 45,00 PLN\n"
            )

        for require_auth in (True, False):
            with self.subTest(body_only_require_auth=require_auth):
                result, _ = self.process(
                    "invoice_html_without_fields", transform=review_body_only,
                    settings=replace(_SETTINGS, require_sender_authentication=require_auth),
                )
                self.assertEqual((result.outcome, result.source_kind, result.invoice.invoice_number,
                                  result.invoice.issuer, result.invoice.amount),
                                 ("imported", "email", "BODY-2026-1", "Fixture Body Vendor", "45"))

        # When both a looser review-body summary and a richer PDF invoice exist, the PDF wins without conflict.
        def add_summary_body(outer):
            outer.get_body().set_content(
                "---------- Forwarded message ---------\n"
                "From: Billing <accounts@vendor.example.test>\n"
                "Date: Fri, 20 Nov 2026 10:00:00 +0100\n"
                "Subject: Your invoice\n\n"
                "Faktura\nNr faktury: SYN-PDF-2026-17\nData wystawienia: 2026-11-20\nRazem: 19,27 PLN\n"
            )

        pdf_win, _ = self.process("invoice_pdf_attachment", transform=add_summary_body)
        self.assertEqual((pdf_win.outcome, pdf_win.source_kind, pdf_win.invoice.invoice_number),
                         ("imported", "attachment", "SYN-PDF-2026-17"))

        # Conflicting plain and HTML review bodies in an attached forward fail closed as multiple_documents.
        def conflicting_review_bodies(outer):
            inner = next(outer.iter_attachments()).get_payload(0)
            plain_text = (
                "Faktura\nNr faktury: BODY-1\nWystawca: Fixture Vendor\n"
                "Data wystawienia: 2026-11-20\nRazem brutto: 10,00 PLN\n"
            )
            html_text = plain_text.replace("10,00 PLN", "20,00 PLN")
            inner.clear_content()
            inner.set_content(plain_text)
            inner.add_alternative(f"<pre>{escape(html_text)}</pre>", subtype="html")

        with self.assertLogs(_LOG, "WARNING"):
            conflict, _ = self.process("invoice_rfc822_pdf", transform=conflicting_review_bodies,
                                       settings=replace(_SETTINGS, require_sender_authentication=False))
        self.assertEqual((conflict.outcome, conflict.parse_failed_reason, conflict.parse_failed_subcode),
                         ("parse_failed", "multiple_documents", "multiple_documents"))

        # A shipping marker in the HTML alternative clears an earlier plain review-body candidate while keeping PDF precedence.
        def shipping_html_with_pdf(outer):
            inner = next(outer.iter_attachments()).get_payload(0)
            pdf = next(inner.iter_attachments()).get_payload(decode=True)
            plain_text = (
                "Faktura\nNr faktury: BODY-2\nWystawca: Fixture Vendor\n"
                "Data wystawienia: 2026-11-20\nRazem brutto: 10,00 PLN\n"
            )
            inner.clear_content()
            inner.set_content(plain_text)
            inner.add_alternative(f"<pre>{escape(plain_text)}\nPaczka została wysłana.</pre>", subtype="html")
            inner.add_attachment(pdf, maintype="application", subtype="pdf", filename="invoice.pdf")

        pdf_after_shipping, _ = self.process("invoice_rfc822_pdf", transform=shipping_html_with_pdf)
        self.assertEqual((pdf_after_shipping.outcome, pdf_after_shipping.source_kind,
                          pdf_after_shipping.invoice.invoice_number),
                         ("imported", "attachment", "SYN-PDF-2026-17"))

        # PDF without an explicit Seller line still wins over a review body on the hinted manual-forward pass.
        from tests.test_budget_gmail_worker import _pdf_text, _pdf_writer, _write_pdf

        def sellerless_pdf_with_review_body(outer):
            outer.get_body().set_content(
                "---------- Forwarded message ---------\n"
                "From: Billing <accounts@vendor.example.test>\n"
                "Date: Fri, 20 Nov 2026 10:00:00 +0100\n"
                "Subject: Your invoice\n\n"
                "Faktura\nNr faktury: BODY-FALLBACK-9\nWystawca: Body Merchant\n"
                "Data wystawienia: 2026-11-20\nRazem brutto: 99,00 PLN\n"
            )
            pdf_no_seller = _write_pdf(_pdf_writer(_pdf_text(
                b"Faktura VAT PDF-REAL-1", b"Data wystawienia: 2026-11-20", b"Do zaplaty: 19,27 PLN",
                b"Razem brutto: 19,27 PLN",
            )))
            next(outer.iter_attachments()).set_content(
                pdf_no_seller, maintype="application", subtype="pdf", filename="invoice.pdf",
            )

        hinted_pdf, _ = self.process("invoice_pdf_attachment", transform=sellerless_pdf_with_review_body,
                                     settings=replace(_SETTINGS, require_sender_authentication=False))
        self.assertEqual((hinted_pdf.outcome, hinted_pdf.source_kind, hinted_pdf.invoice.invoice_number),
                         ("imported", "attachment", "PDF-REAL-1"))

        # Strict vs relaxed body conflicts and inline HTML alternative conflicts fail closed in both auth and discovery modes.
        def strict_vs_relaxed_bodies(outer):
            inner = next(outer.iter_attachments()).get_payload(0)
            strict_plain = (
                "Invoice number: STRICT-1\nSeller: Fixture Vendor\n"
                "Date of issue: 2026-11-20\nTotal amount: 10.00 PLN\n"
            )
            relaxed_html = (
                "<p>Faktura</p><p>Nr faktury: RELAX-1</p>"
                "<p>Data wystawienia: 2026-11-20</p><p>Razem brutto: 20,00 PLN</p>"
            )
            inner.clear_content()
            inner.set_content(strict_plain)
            inner.add_alternative(relaxed_html, subtype="html")

        for require_auth in (True, False):
            with self.subTest(strict_vs_relaxed_require_auth=require_auth), self.assertLogs(_LOG, "WARNING"):
                strict_relaxed, _ = self.process(
                    "invoice_rfc822_pdf", transform=strict_vs_relaxed_bodies,
                    settings=replace(_SETTINGS, require_sender_authentication=require_auth),
                )
                self.assertEqual((strict_relaxed.outcome, strict_relaxed.parse_failed_reason),
                                 ("parse_failed", "multiple_documents"))

        def relaxed_then_strict_bodies(outer):
            inner = next(outer.iter_attachments()).get_payload(0)
            relaxed_plain = (
                "Faktura\nNr faktury: RELAX-2\nWystawca: Fixture Vendor\n"
                "Data wystawienia: 2026-11-20\nRazem brutto: 10,00 PLN\n"
            )
            strict_html = (
                "<p>Invoice number: STRICT-2</p><p>Seller: Fixture Vendor</p>"
                "<p>Date of issue: 2026-11-20</p><p>Total amount: 20.00 PLN</p>"
            )
            inner.clear_content()
            inner.set_content(relaxed_plain)
            inner.add_alternative(strict_html, subtype="html")

        for require_auth in (True, False):
            with self.subTest(relaxed_then_strict_require_auth=require_auth), self.assertLogs(_LOG, "WARNING"):
                relaxed_strict, _ = self.process(
                    "invoice_rfc822_pdf", transform=relaxed_then_strict_bodies,
                    settings=replace(_SETTINGS, require_sender_authentication=require_auth),
                )
                self.assertEqual((relaxed_strict.outcome, relaxed_strict.parse_failed_reason),
                                 ("parse_failed", "multiple_documents"))

        def inline_html_conflict(outer):
            plain = outer.get_body()
            header = (
                "---------- Forwarded message ---------\n"
                "From: Billing <billing@vendor.example.test>\n"
                "Date: Fri, 20 Nov 2026 10:00:00 +0100\n"
                "Subject: Dokument\n\n"
            )
            plain_body = (
                "Invoice number: INLINE-1\nSeller: Fixture Vendor\n"
                "Date of issue: 2026-11-20\nTotal amount: 10.00 PLN\n"
            )
            html_body = (
                "Faktura\nNr faktury: INLINE-1\n"
                "Data wystawienia: 2026-11-20\nRazem brutto: 25,00 PLN\n"
            )
            plain.set_content(header + plain_body)
            plain.add_alternative(f"<pre>{escape(header + html_body)}</pre>", subtype="html")

        for require_auth in (True, False):
            with self.subTest(inline_html_conflict_require_auth=require_auth), self.assertLogs(_LOG, "WARNING"):
                inline_conflict, _ = self.process(
                    "invoice_html_without_fields", transform=inline_html_conflict,
                    settings=replace(_SETTINGS, require_sender_authentication=require_auth),
                )
                self.assertEqual((inline_conflict.outcome, inline_conflict.parse_failed_reason),
                                 ("parse_failed", "multiple_documents"))

        def inline_html_without_marker(outer):
            plain = outer.get_body()
            header = (
                "---------- Forwarded message ---------\n"
                "From: Billing <billing@vendor.example.test>\n"
                "Date: Fri, 20 Nov 2026 10:00:00 +0100\n"
                "Subject: Dokument\n\n"
            )
            plain_body = (
                "Faktura\nNr faktury: INLINE-2\nWystawca: Fixture Vendor\n"
                "Data wystawienia: 2026-11-20\nRazem brutto: 15,00 PLN\n"
            )
            plain.set_content(header + plain_body)
            plain.add_alternative("<p>Plain cover note without marker.</p>", subtype="html")

        inline_ok, _ = self.process("invoice_html_without_fields", transform=inline_html_without_marker)
        self.assertEqual((inline_ok.outcome, inline_ok.invoice.invoice_number, inline_ok.invoice.amount),
                         ("imported", "INLINE-2", "15"))

        # A cancellation or shipping notice confined to the alternate inline HTML Subject still vetoes the forward.
        for alt_subject in ("Potwierdzenie anulowania zamówienia", "Wysłaliśmy Twoje zamówienie"):
            def inline_html_rejected_subject(outer, subject=alt_subject):
                plain = outer.get_body()
                body = (
                    "Faktura\nNr faktury: INLINE-SUBJ-1\nWystawca: Fixture Vendor\n"
                    "Data wystawienia: 2026-11-20\nRazem brutto: 15,00 PLN\n"
                )
                plain_header = (
                    "---------- Forwarded message ---------\n"
                    "From: Billing <billing@vendor.example.test>\n"
                    "Date: Fri, 20 Nov 2026 10:00:00 +0100\n"
                    "Subject: Dokument\n\n"
                )
                html_header = plain_header.replace("Subject: Dokument", f"Subject: {subject}")
                plain.set_content(plain_header + body)
                plain.add_alternative(f"<pre>{escape(html_header + body)}</pre>", subtype="html")

            with self.subTest(alt_subject=alt_subject):
                vetoed, _ = self.process(
                    "invoice_html_without_fields", transform=inline_html_rejected_subject,
                    settings=replace(_SETTINGS, require_sender_authentication=False),
                )
                self.assertEqual((vetoed.outcome, vetoed.invoice), ("skipped_non_receipt", None))

    def test_no_fields_logs_highest_priority_fixed_stage_for_pdfs_and_bodies(self):
        from tests.test_budget_gmail_worker import _pdf_text, _pdf_writer, _write_pdf

        def multi_incomplete_pdfs(outer):
            pdf_heading = _write_pdf(_pdf_writer(_pdf_text(b"Cover page only")))
            pdf_total = _write_pdf(_pdf_writer(_pdf_text(
                b"Faktura nr FV/100", b"Data wystawienia: 2026-11-20",
            )))
            pdf_date = _write_pdf(_pdf_writer(_pdf_text(b"Faktura nr FV/101")))
            att = next(outer.iter_attachments())
            att.set_content(pdf_heading, maintype="application", subtype="pdf", filename="a.pdf")
            outer.add_attachment(pdf_total, maintype="application", subtype="pdf", filename="b.pdf")
            outer.add_attachment(pdf_date, maintype="application", subtype="pdf", filename="c.pdf")

        with self.assertLogs(_LOG, "WARNING") as logs:
            result, _ = self.process("invoice_pdf_attachment", transform=multi_incomplete_pdfs)
        self.assertEqual((result.outcome, result.parse_failed_reason, result.parse_failed_subcode,
                          result.parse_failed_stage), ("parse_failed", "other", "no_fields", "total"))
        self.assertEqual(logs.output, [f"WARNING:{_LOG}:gmail parse_failed reason=other subcode=no_fields stage=total"])

        def plain_no_pdf_no_heading(outer):
            outer.get_body().set_content(
                "---------- Forwarded message ---------\n"
                "From: Billing <billing@vendor.example.test>\n"
                "Date: Fri, 20 Nov 2026 10:00:00 +0100\n"
                "Subject: Your portal link\n\n"
                "Please sign in to download your statement.\n"
            )

        with self.assertLogs(_LOG, "WARNING") as logs:
            no_pdf, _ = self.process("invoice_html_without_fields", transform=plain_no_pdf_no_heading)
        self.assertEqual((no_pdf.outcome, no_pdf.parse_failed_subcode, no_pdf.parse_failed_stage),
                         ("parse_failed", "no_fields", "no_pdf"))
        self.assertEqual(logs.output, [f"WARNING:{_LOG}:gmail parse_failed reason=other subcode=no_fields stage=no_pdf"])
