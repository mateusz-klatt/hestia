"""Manual review only uses the authenticated outer envelope and the original purchase."""
from dataclasses import replace
from datetime import date
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock

from hestia.budget.gmail_message import GmailMessageProcessor
from hestia.budget.gmail_trust import PaymentSender
from hestia.budget.gmail_worker import PDFUnsupported, WorkerRejected
from tests.test_budget_gmail_message import GMAIL_HASH, MESSAGE_ID, _metadata, _raw
from tests.test_budget_gmail_sync import SETTINGS


FIXTURES = Path(__file__).parent / "fixtures" / "gmail" / "manual_forward"
STRICT = replace(SETTINGS, owner_mailbox="owner@example.test")


class GmailForwardParsingTests(TestCase):
    def setUp(self):
        self.worker = Mock()
        self.worker.parse.side_effect = lambda _kind, payload: payload.decode()
        self.run = Mock()

    def process(self, message, *, settings=STRICT, raw=None):
        self.run.reset_mock()
        self.run.message.side_effect = [_metadata(message), _raw(message if raw is None else raw)]
        return GmailMessageProcessor(settings, self.worker).process(self.run, MESSAGE_ID, GMAIL_HASH)

    @staticmethod
    def envelope(name):
        return BytesParser(policy=policy.default).parsebytes((FIXTURES / f"{name}.eml").read_bytes())

    def test_en_pl_outlook_and_attached_originals_feed_the_payment_parser(self):
        cases = (("inline_en", "owner", "email"), ("inline_pl", "spouse", "email"),
                 ("inline_outlook", "owner", "email"), ("attached_message", "owner", "attachment"))
        for fixture, forwarder, source in cases:
            with self.subTest(fixture=fixture):
                pending = self.process(self.envelope(fixture))
                self.assertEqual((pending.trust_path, pending.forwarded_manually, pending.source_kind,
                                  pending.sender_domain, pending.rfc_message_id_hmac),
                                 (f"{forwarder}_forward", True, source, "merchant.example.test", None))
                self.assertEqual((pending.outcome, pending.payment.fields.total_amount,
                                  pending.payment.fields.merchant, pending.payment.receipt_date),
                                 ("imported", "17.25", "merchant.example.test", date(2026, 11, 20)))

    def test_registered_original_selects_the_existing_merchant_parser(self):
        settings = replace(STRICT, payment_senders=(
            PaymentSender("@example.test", "Forwarder configuration"),
            PaymentSender("@merchant.example.test", "Fixture Merchant"),
        ))
        pending = self.process(self.envelope("inline_en"), settings=settings)
        self.assertEqual((pending.outcome, pending.trust_path, pending.forwarded_manually, pending.payment.fields.merchant,
                          pending.payment.fields.total_amount, pending.payment.receipt_date),
                         ("imported", "owner_forward", True, "Fixture Merchant", "17.25", date(2026, 11, 20)))

    def test_nested_inline_alternatives_have_to_identify_the_same_original(self):
        outer = self.envelope("inline_en")
        first_marker, _, second = outer.get_content().partition("---------- Forwarded message ---------\n")
        relay = "---------- Forwarded message ---------\nFrom: relay@relay.example.test\n\n"
        nested = first_marker + relay + "---------- Forwarded message ---------\n" + second
        for alternative, outcome in (
            (nested.replace("17.25", "27.31"), "imported"),
            ("A separate cover note", "imported"),
            (relay + second, "skipped_non_receipt"),
            (nested.replace("billing@merchant.example.test", "billing@different.example.test"),
             "skipped_non_receipt"),
            (nested.replace("relay@relay.example.test", "invalid"), "skipped_non_receipt"),
        ):
            with self.subTest(alternative=alternative):
                outer.set_content(nested)
                outer.add_alternative(alternative, subtype="html")
                pending = self.process(outer)
                self.assertEqual((pending.outcome, pending.trust_path), (outcome, "owner_forward"))
                if outcome == "imported":
                    self.assertEqual((pending.forwarded_manually, pending.sender_domain,
                                      pending.payment.fields.total_amount), (True, "merchant.example.test", "17.25"))
                else:
                    self.assertIsNone(pending.payment)
                outer = self.envelope("inline_en")

    def test_forwarded_payment_can_keep_a_pdf_diagnostic(self):
        outer = self.envelope("document_with_image")
        outer.get_body().set_content(self.envelope("inline_en").get_content())
        self.worker.parse.side_effect = lambda kind, payload: "" if kind == "pdf" else payload.decode()
        pending = self.process(outer)
        self.assertEqual((pending.outcome, pending.forwarded_manually, pending.diagnostic_reason,
                          pending.payment.fields.total_amount), ("imported", True, "pdf_no_text", "17.25"))

    def test_worker_rejection_of_original_body_records_failure(self):
        self.worker.parse.side_effect = WorkerRejected()
        for senders in ((), (PaymentSender("@merchant.example.test", "Fixture Merchant"),)):
            with self.subTest(registered=bool(senders)):
                with self.assertLogs("hestia.budget.gmail_message", "WARNING") as logs:
                    pending = self.process(self.envelope("inline_en"), settings=replace(STRICT, payment_senders=senders))
                self.assertEqual((pending.outcome, pending.parse_failed_reason, pending.trust_path),
                                 ("parse_failed", "worker_rejected", "owner_forward"))
                self.assertEqual(logs.output, [
                    "WARNING:hestia.budget.gmail_message:gmail parse_failed reason=worker_rejected subcode=parser_rejected",
                ])

    def test_no_invoice_in_original_body_preserves_registered_pdf_failure(self):
        def parse(kind, payload):
            if kind == "pdf":
                raise PDFUnsupported
            return payload.decode()

        self.worker.parse.side_effect = parse
        sender = "accounts@vendor.example.test"
        settings = replace(STRICT, sender_allowlist=(sender,),
                           document_senders=(PaymentSender(sender, "Fixture Supplies"),))
        with self.assertLogs("hestia.budget.gmail_message", "WARNING"):
            result = self.process(self.envelope("document_with_image"), settings=settings)
        self.assertEqual((result.outcome, result.parse_failed_reason, result.invoice),
                         ("parse_failed", "pdf_unsupported", None))

    def test_strict_outer_auth_is_required_even_if_the_attached_original_claims_it(self):
        outer = self.envelope("attached_message")
        inner = next(outer.iter_attachments()).get_payload(0)
        inner["Authentication-Results"] = (
            "mx.google.com; dkim=pass header.d=merchant.example.test;"
            " dmarc=pass header.from=merchant.example.test"
        )
        working = self.process(outer)
        self.assertEqual((working.trust_path, working.forwarded_manually, working.sender_domain),
                         ("owner_forward", True, "merchant.example.test"))

        self.worker.reset_mock()
        original = outer.as_bytes()
        del outer["Authentication-Results"]
        failed = self.process(outer, raw=original)
        self.assertEqual((failed.outcome, failed.trust_path), ("skipped_untrusted_sender", "untrusted"))
        self.assertEqual(self.run.message.call_count, 1)
        self.worker.parse.assert_not_called()

        metadata = self.envelope("attached_message")
        failed = self.process(metadata, raw=outer)
        self.assertEqual((failed.outcome, failed.trust_path), ("skipped_untrusted_sender", "untrusted"))
        self.assertEqual(self.run.message.call_count, 2)
        self.worker.parse.assert_not_called()
