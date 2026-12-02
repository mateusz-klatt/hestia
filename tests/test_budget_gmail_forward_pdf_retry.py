"""Synthetic manual-forward retries through Gmail, MIME, and the parser protocol."""
from collections import Counter
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject
from sqlalchemy import select

from hestia import db
from hestia.budget.gmail_client import GmailClient
from hestia.budget.gmail_document import extract_document
from hestia.budget.gmail_message import GmailMessageProcessor
from hestia.budget.gmail_store import (
    GMAIL_MESSAGE_DOMAIN, GmailStore, PendingMessage, _document_number_key, _failed_gateway_prefix,
    _gateway_ref_key, _payment_order_key, _payment_payee_key, _payment_sender_key, digest,
)
from hestia.budget.gmail_sync import GmailSync
from hestia.budget.gmail_trust import PaymentSender
from hestia.budget.gmail_worker import MAX_TEXT_LINES, ReceiptParserWorker, WorkerUnavailable, _render
from tests.test_budget_gmail_message import _email, _metadata, _raw
from tests.test_budget_gmail_sync import FakeClock, FakeGmailTransport, OWNER, SETTINGS, page, response
from tests.test_budget_gmail_worker import _pdf_text, _pdf_writer, _write_pdf


_OWNER_MAILBOX = "owner@example.test"
_SELLER_NIP = "1000000012"
_BUYER_NIP = "2000000024"
_TIMEOUT_PDF = b"%PDF-1.4 synthetic exchange timeout\n"
_OVERSIZED_PDF = b"%PDF-1.4\n" + b" " * (2 * 1024 * 1024)
_INVALID_PDF = b"synthetic wrong media type"


def _pdf(*pages, user_password=None):
    writer = _pdf_writer(*(_pdf_text(*(line.encode("cp1250") for line in page)) for page in pages), flate=True)
    # Map the Polish glyphs used by these synthetic invoices onto the test font.
    for page in writer.pages:
        font = page["/Resources"]["/Font"]["/F1"]
        font[NameObject("/Encoding")] = DictionaryObject({
            NameObject("/BaseEncoding"): NameObject("/WinAnsiEncoding"),
            NameObject("/Differences"): ArrayObject([
                NumberObject(156), NameObject("/sacute"),
                NumberObject(179), NameObject("/lslash"),
                NumberObject(191), NameObject("/zdotaccent"),
            ]),
        })
    if user_password is not None:
        writer.encrypt(user_password=user_password, owner_password="synthetic owner password", algorithm="AES-256")
    return _write_pdf(writer)


def _long_pdf(number, *, total_on_last):
    summary = (
        f"Invoice number: {number}", "Seller: Example Metering", f"NIP: {_SELLER_NIP}",
        "Date of issue: 2026-11-20", "Date due: 2026-12-04",
    )
    total = ("Do zapłaty: 1 234,56 PLN",)
    itemisation = tuple(f"Synthetic line {index}: 1.00" for index in range(MAX_TEXT_LINES + 20))
    return _pdf(summary if total_on_last else (*summary, *total), itemisation, itemisation,
                total if total_on_last else ("Synthetic annex notes",))


def _generic_pl(number):
    return (
        f"Nr faktury: {number}", "Wystawca: Example Studio", f"NIP: {_SELLER_NIP}",
        "Nabywca: Example Buyer", f"NIP: {_BUYER_NIP}", "Data sprzedaży: 20.11.2026",
        "Termin płatności: 04.12.2026", "Razem: 2 345,67 zł", "Kwota do zapłaty: 1.234,56 zł",
    )


def _generic_en(number):
    return (
        f"Invoice no.: {number}", "Seller: Example Studio", f"NIP: {_SELLER_NIP}",
        "Buyer: Example Buyer", f"NIP: {_BUYER_NIP}", "Issue date: 2026-11-20",
        "Due date: 2026-12-04", "Subtotal: EUR 9,999.99", "Amount due: EUR 1,234.56",
    )


def _forward(message_id, payload=None, *, cover="Example forwarding note.", original="Example invoice attached.",
             original_subject="Example invoice", outer_subject="Fwd: Example invoice"):
    message = _email(
        _OWNER_MAILBOX,
        f"{cover}\n\n---------- Forwarded message ---------\n"
        "From: Example Studio <billing@studio.example.test>\n"
        "Date: Fri, 20 Nov 2026 15:27:00 +0100\n"
        f"Subject: {original_subject}\n\n"
        f"{original}",
        rfc_id=f"<{message_id}@example.test>",
    )
    message["Subject"] = outer_subject
    if payload is not None:
        message.add_attachment(payload, maintype="application", subtype="pdf", filename="example-invoice.pdf")
    return message


class GmailForwardPdfRetryTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "forward-pdf-retry.db"
        _, self.sessions = db.init_db(self.path)
        with self.sessions.begin() as session:
            session.add_all((db.User(username=OWNER, password_hash="synthetic", role="admin"),
                             db.AppMeta(key="users_authoritative", value="1")))
        self.clock = FakeClock()
        self.store = GmailStore(self.sessions, clock=self.clock.wall)
        self.settings = replace(SETTINGS, owner_mailbox=_OWNER_MAILBOX, sender_allowlist=(),
                                require_sender_authentication=False)
        self.transport = FakeGmailTransport()
        self.transport.profile["emailAddress"] = _OWNER_MAILBOX
        self.client = GmailClient(self.transport, monotonic=self.clock.monotonic, sleep=self.clock.sleep)
        self.worker = ReceiptParserWorker()
        self.processor = GmailMessageProcessor(self.settings, self.worker, discover_documents=True)

    def _route(self, message_id, message):
        raw = message.as_bytes()
        variants = {"metadata": _metadata(message, size=len(raw)), "raw": _raw(raw)}
        self.transport.routes[f"/messages/{message_id}", None] = (
            lambda params: response({**variants[params["format"][0]], "id": message_id})
        )

    def _stub_ids(self, message_ids, populated):
        hashes = {key: digest(self.settings.hmac_secret, GMAIL_MESSAGE_DOMAIN, key) for key in message_ids}
        placeholder = PendingMessage("", self.clock.now, "owner_forward", "imported", forwarded_manually=True)
        self.store.commit(OWNER, 1, {}, [replace(placeholder, gmail_id_hmac=value) for value in hashes.values()])
        with self.sessions.begin() as session:
            sources = {row.gmail_id_hmac: row for row in session.scalars(select(db.BudgetGmailMessage))}
            receipts = {key: sources[value].receipt_id for key, value in hashes.items()}
            for value in tuple(hashes.values())[:9]:
                sources[value].outcome = "parse_failed"
            receipt = session.get(db.BudgetReceipt, receipts[populated])
            receipt.total_amount, receipt.receipt_date = "21.42", "2026-11-18"
        return hashes, receipts

    def test_explicit_retry_recovers_nine_of_fourteen_and_records_remaining_reasons(self):
        repaired = {
            "first-summary-one": (_long_pdf("SYN-FIRST-1", total_on_last=False), "SYN-FIRST-1", "PLN"),
            "first-summary-two": (_long_pdf("SYN-FIRST-2", total_on_last=False), "SYN-FIRST-2", "PLN"),
            "last-summary-one": (_long_pdf("SYN-LAST-1", total_on_last=True), "SYN-LAST-1", "PLN"),
            "last-summary-two": (_long_pdf("SYN-LAST-2", total_on_last=True), "SYN-LAST-2", "PLN"),
            "generic-pl-one": (_pdf(_generic_pl("SYN-PL-1")), "SYN-PL-1", "PLN"),
            "generic-pl-two": (_pdf(_generic_pl("SYN-PL-2")), "SYN-PL-2", "PLN"),
            "generic-en-one": (_pdf(_generic_en("SYN-EN-1")), "SYN-EN-1", "EUR"),
            "generic-en-two": (_pdf(_generic_en("SYN-EN-2")), "SYN-EN-2", "EUR"),
            "empty-password": (_pdf(_generic_en("SYN-EMPTY-1"), user_password=""), "SYN-EMPTY-1", "EUR"),
        }
        terminal = "user-password"
        pending = {
            "timeout": (_TIMEOUT_PDF, "pdf_parse_timeout"),
            "oversized": (_OVERSIZED_PDF, "pdf_too_large"),
            "mismatched-mime": (_INVALID_PDF, "invalid_pdf_mime"),
        }
        populated = "already-filled"
        message_ids = (*pending, *repaired, terminal, populated)
        self.transport.routes["/messages", None] = response(page(*message_ids))
        for key, (payload, *_) in (repaired | pending).items():
            self._route(key, _forward(key, payload))
        self._route(terminal, _forward(terminal, _pdf(_generic_en("SYN-LOCKED-1"), user_password="synthetic user")))
        sync = GmailSync(self.settings, self.store, self.client, self.processor, self.path)
        sync.transition(OWNER, 1, "active")
        hashes, receipt_ids = self._stub_ids(message_ids, populated)

        def exchange(request, **_):
            if request == b"?":
                return b"+"
            if request[1:] == _TIMEOUT_PDF:
                raise WorkerUnavailable(subcode="timeout")
            return _render(request)

        with patch.object(self.worker, "_exchange", side_effect=exchange), self.assertLogs("hestia.budget", "WARNING") as logs:
            self.clock.now += 60
            sync.schedule(OWNER, retry_parse_failed=True)
            result = sync.sync(OWNER, poll=True)
        self.assertEqual((result["imported_count"], result["skipped_count"], result["has_more"]), (10, 3, False))
        for reason in ("reason=worker_crash subcode=timeout", "reason=discovery_pdf_too_large subcode=size",
                       "reason=worker_rejected subcode=mime"):
            self.assertTrue(any(reason in entry for entry in logs.output), logs.output)
        self.assertEqual(self.store.status(OWNER)["parse_failed_reasons"],
                         {"worker_crash": 1, "discovery_pdf_too_large": 1, "worker_rejected": 2})

        with self.sessions() as session:
            receipts = {row.id: row for row in session.scalars(select(db.BudgetReceipt))}
            self.assertEqual(set(receipts), set(receipt_ids.values()))
            self.assertEqual(Counter(receipt.total_amount is not None for receipt in receipts.values()), {True: 10, False: 4})
            for key, receipt_id in receipt_ids.items():
                with self.subTest(message=key):
                    source = session.get(db.BudgetGmailMessage, (OWNER, hashes[key]))
                    receipt = receipts[receipt_id]
                    self.assertEqual((source.outcome, source.receipt_id, source.rfc_message_id_hmac),
                                     ("parse_failed" if key in pending else "imported", receipt_id, None))
                    self.assertEqual((receipt.status, receipt.forwarded_manually), ("needs_review", 1))
                    self.assertEqual((receipt.gateway, receipt.gateway_ref_hmac, receipt.blik_ref_hmac,
                                      receipt.evidence_for_receipt_id, receipt.linked_evidence), (None,) * 5)
                    self.assertFalse(any(session.get(db.AppMeta, meta_key(receipt_id)) for meta_key in (
                        _document_number_key, _gateway_ref_key, _payment_order_key, _payment_payee_key, _payment_sender_key,
                    )))
                    if key in repaired:
                        _, number, currency = repaired[key]
                        self.assertEqual((receipt.invoice_number, receipt.total_amount, receipt.currency, receipt.raw_nip,
                                          receipt.receipt_date, receipt.due_date, receipt.gmail_review_reason),
                                         (number, "1234.56", currency, _SELLER_NIP, "2026-11-20", "2026-12-04", None))
                    elif key == terminal:
                        self.assertEqual(receipt.gmail_review_reason, "encrypted_pdf")
                    elif key in pending:
                        self.assertEqual(receipt.gmail_review_reason, pending[key][1])
                    else:
                        self.assertEqual((receipt.total_amount, receipt.receipt_date), ("21.42", "2026-11-18"))
            self.assertIsNone(session.scalar(select(db.AppMeta.key).where(
                db.AppMeta.key.startswith(_failed_gateway_prefix(OWNER)),
            )))

        # A later operator retry may revisit ordinary failures; the encrypted document stays terminal.
        with patch.object(self.worker, "_exchange", side_effect=exchange), self.assertLogs("hestia.budget", "WARNING"):
            self.clock.now += 60
            sync.schedule(OWNER, retry_parse_failed=True)
            result = sync.sync(OWNER, poll=True)
        self.assertEqual((result["imported_count"], result["skipped_count"], result["has_more"]), (0, 3, False))
        self.assertEqual([len(self.transport.requests(f"/messages/{key}")) for key in message_ids], [4] * 3 + [2] * 10 + [0])

    def test_generic_invoice_fields_cannot_come_from_the_cover_note_or_quoted_body(self):
        fields = _generic_en("SYN-ONLY-IN-FORWARD-1")
        cover = "\n".join(fields)
        payload = _pdf(("Document without invoice fields",))
        for prefix in ("", "> "):
            with self.subTest(quoted=bool(prefix)):
                original = "\n".join(f"{prefix}{line}" for line in fields)
                message_id = "invoice-fields-in-wrapper-only"
                self._route(message_id, _forward(message_id, payload, cover=cover, original=original))

                with (patch.object(self.worker, "_exchange", side_effect=lambda request, **_: _render(request)),
                      patch("hestia.budget.gmail_discovery.extract_document", wraps=extract_document) as extract,
                      self.assertLogs("hestia.budget.gmail_message", "WARNING")):
                    result = self.processor.process(self.client.run(OWNER, 1, self.settings.credentials, lambda: None),
                                                    message_id, "a" * 64)
                self.assertEqual((result.outcome, result.parse_failed_subcode, result.invoice, result.trust_path),
                                 ("parse_failed", "no_fields", None, "owner_forward"))
                review_texts = [call.args[0] for call in extract.call_args_list if call.kwargs.get("review_invoice")]
                self.assertEqual(set(review_texts), {"Document without invoice fields"})

    def test_forwarded_shipping_notice_still_imports_attached_pdf_and_fails_closed_otherwise(self):
        invoice_with_seller = _pdf(_generic_pl("SYN-SHIP-1"))
        invoice_domain_fallback = _pdf((
            "Faktura VAT SYN-SHIP-2", "Issue date: 20 November 2026", "Do zapłaty: 123,45 PLN",
        ))
        packing_slip = _pdf(("Packing list", "Quantity: 1"))
        shipping_label_pdf = _pdf((*_generic_pl("SYN-SHIP-LABEL"), "Paczka została wysłana"))
        body_invoice = (
            "Faktura nr SYN-BODY-1\nSprzedawca: Example Studio\n"
            "Data wystawienia: 20.11.2026\nDo zapłaty: 50,00 PLN"
        )
        rfc822_inner = _email("billing@studio.example.test", body_invoice, rfc_id="<inner-ship@example.test>")
        rfc822_inner.add_alternative("<p>Twoja paczka została wysłana.</p>", subtype="html")
        rfc822_inner.add_attachment(packing_slip, maintype="application", subtype="pdf", filename="slip.pdf")
        rfc822_forward = _email(_OWNER_MAILBOX, "Forwarding.", rfc_id="<rfc822-ship@example.test>")
        rfc822_forward.add_attachment(rfc822_inner)
        run = self.client.run(OWNER, 1, self.settings.credentials, lambda: None)

        def process(message_id, message):
            self._route(message_id, message)
            with patch.object(self.worker, "_exchange", side_effect=lambda request, **_: _render(request)):
                return self.processor.process(run, message_id, "b" * 64)

        for key, message, expected_number, expected_issuer in (
            ("ship-subj-and-body", _forward(
                "ship-subj-and-body", invoice_with_seller,
                original_subject="Wysłaliśmy Twoje zamówienie",
                original="Twoja paczka została wysłana. Faktura w załączniku.",
            ), "SYN-SHIP-1", "Example Studio"),
            ("ship-body-domain-fallback", _forward(
                "ship-body-domain-fallback", invoice_domain_fallback,
                original="Your order has shipped. Invoice attached.",
            ), "SYN-SHIP-2", "studio.example.test"),
        ):
            with self.subTest(case=key):
                result = process(key, message)
                self.assertEqual((result.outcome, result.source_kind, result.forwarded_manually),
                                 ("imported", "attachment", True))
                self.assertEqual((result.invoice.invoice_number, result.invoice.issuer),
                                 (expected_number, expected_issuer))

        untrusted_ship = _email("billing@studio.example.test", "Twoja paczka została wysłana.",
                                rfc_id="<untrusted-ship@example.test>")
        untrusted_ship["Subject"] = "Wysłaliśmy Twoje zamówienie"
        untrusted_ship.add_attachment(invoice_with_seller, maintype="application", subtype="pdf", filename="inv.pdf")

        for key, message in (
            ("ship-subject-no-pdf", _forward(
                "ship-subject-no-pdf", None,
                original_subject="Wysłaliśmy Twoje zamówienie", original=body_invoice,
            )),
            ("ship-body-packing-slip", _forward(
                "ship-body-packing-slip", packing_slip,
                original="Twoja paczka została wysłana.",
            )),
            ("ship-body-payment-failed", _forward(
                "ship-body-payment-failed", invoice_with_seller,
                original="Twoja paczka została wysłana.\nPayment failed",
            )),
            ("shipping-label-pdf", _forward("shipping-label-pdf", shipping_label_pdf)),
            ("plain-invoice-html-shipping", rfc822_forward),
            ("untrusted-direct-shipping", untrusted_ship),
        ):
            with self.subTest(rejected=key):
                result = process(key, message)
                self.assertEqual((result.outcome, result.invoice), ("skipped_non_receipt", None))

    def test_configured_sender_forwards_honour_hard_rejections(self):
        invoice_pdf = _pdf(_generic_pl("SYN-DOC-1"))
        strict_pdf = _pdf((
            "Faktura VAT nr SYN-STRICT-1", f"Seller: Example Studio Buyer NIP: {_BUYER_NIP}",
            "Data wystawienia: 20.11.2026", "Do zapłaty: 123,45 PLN",
        ))
        rejected_pdf = _pdf((
            "Faktura VAT nr SYN-DOC-REJ", "Sprzedawca: Example Studio",
            "Data wystawienia: 20.11.2026", "Do zapłaty: 123,45 PLN", "Payment failed",
        ))
        settings = replace(
            self.settings,
            sender_allowlist=("billing@studio.example.test",),
            document_senders=(PaymentSender("@studio.example.test", "Example Studio"),),
            payment_senders=(PaymentSender("@studio.example.test", "Example Studio"),),
        )
        processor = GmailMessageProcessor(settings, self.worker, discover_documents=True)
        run = self.client.run(OWNER, 1, settings.credentials, lambda: None)

        def run_msg(key, message, *, proc=processor):
            self._route(key, message)
            with patch.object(self.worker, "_exchange", side_effect=lambda request, **_: _render(request)):
                return proc.process(run, key, "c" * 64)

        for key, message in (
            ("cancelled-subject-review-pdf", _forward("cancelled-subject-review-pdf", invoice_pdf,
                                                      original_subject="Potwierdzenie anulowania zamówienia")),
            ("failed-body-review-pdf", _forward("failed-body-review-pdf", invoice_pdf, original="Payment failed")),
            ("rejected-pdf-with-payment-body", _forward(
                "rejected-pdf-with-payment-body", rejected_pdf,
                original="Kwota transakcji: 50,00 PLN",
            )),
            ("proforma-payment-body", _forward(
                "proforma-payment-body", None,
                original="Pro forma\nKwota do zapłaty: 50,00 PLN",
            )),
        ):
            with self.subTest(rejected=key):
                result = run_msg(key, message)
                self.assertEqual((result.outcome, result.invoice, result.payment), ("skipped_non_receipt", None, None))

        strict_ok = run_msg("strict-ok", _forward("strict-ok", strict_pdf))
        self.assertEqual((strict_ok.invoice.invoice_number, strict_ok.invoice.issuer, strict_ok.invoice.nip),
                         ("SYN-STRICT-1", "Example Studio", None))
        self.assertEqual(run_msg("review-ok", _forward("review-ok", invoice_pdf)).invoice.invoice_number, "SYN-DOC-1")

        supplier_proc = GmailMessageProcessor(
            replace(self.settings, sender_allowlist=("billing@studio.example.test",)),
            self.worker, discover_documents=True,
        )
        sup_res = run_msg("supplier-proforma", _forward("supplier-proforma", None,
                                                        original="Pro forma\nDo zapłaty: 10 PLN"), proc=supplier_proc)
        self.assertEqual((sup_res.outcome, sup_res.invoice), ("skipped_non_receipt", None))

        pay_proc = GmailMessageProcessor(
            replace(self.settings, payment_senders=(PaymentSender("@studio.example.test", "Example Studio"),)),
            self.worker, discover_documents=True,
        )
        pay_res = run_msg("pay-proforma", _forward("pay-proforma", None,
                                                   original="Pro forma\nKwota do zapłaty: 50,00 PLN"), proc=pay_proc)
        self.assertEqual((pay_res.outcome, pay_res.payment), ("skipped_non_receipt", None))
        pay_pdf_rej = run_msg("pay-pdf-rejected", _forward(
            "pay-pdf-rejected", rejected_pdf, original="Kwota transakcji: 50,00 PLN",
        ), proc=pay_proc)
        self.assertEqual((pay_pdf_rej.outcome, pay_pdf_rej.invoice, pay_pdf_rej.payment),
                         ("skipped_non_receipt", None, None))

        for key, html_body, expected_outcome in (
            ("pay-html-proforma", "<p>Pro forma</p><p>Kwota do zapłaty: 50,00 PLN</p>", "skipped_non_receipt"),
            ("pay-html-clean", "<p>Kwota do zapłaty: 50,00 PLN</p>", "imported"),
        ):
            inner_alt = _email("billing@studio.example.test", "Kwota do zapłaty: 50,00 PLN",
                               rfc_id=f"<{key}-inner@example.test>")
            inner_alt.add_alternative(html_body, subtype="html")
            outer_alt = _email(_OWNER_MAILBOX, "Forwarding", rfc_id=f"<{key}-outer@example.test>")
            outer_alt.add_attachment(inner_alt)
            with self.subTest(alt=key):
                alt_res = run_msg(key, outer_alt, proc=pay_proc)
                self.assertEqual(alt_res.outcome, expected_outcome)

    def test_html_worker_timeout_during_forward_retry_is_not_labeled_pdf_parse_timeout(self):
        html_inner = _email("billing@studio.example.test", "<html><body>Example</body></html>",
                            subtype="html", rfc_id="<html-timeout-inner@example.test>")
        html_outer = _email(_OWNER_MAILBOX, "Forwarding", rfc_id="<html-timeout-outer@example.test>")
        html_outer.add_attachment(html_inner)
        ok_msg = _forward("ok-after-html", _pdf(_generic_pl("SYN-OK-1")))
        self.transport.routes["/messages", None] = response(page("html-timeout", "ok-after-html"))
        self._route("html-timeout", html_outer)
        self._route("ok-after-html", ok_msg)
        sync = GmailSync(self.settings, self.store, self.client, self.processor, self.path)
        sync.transition(OWNER, 1, "active")
        hashes, receipt_ids = self._stub_ids(("html-timeout", "ok-after-html"), "ok-after-html")
        with self.sessions.begin() as session:
            receipt = session.get(db.BudgetReceipt, receipt_ids["ok-after-html"])
            receipt.total_amount = receipt.receipt_date = None

        def exchange(request, **_):
            if request == b"?":
                return b"+"
            if request[:1].lower() == b"h":
                raise WorkerUnavailable(subcode="timeout")
            return _render(request)

        with patch.object(self.worker, "_exchange", side_effect=exchange), self.assertLogs("hestia.budget", "WARNING"):
            self.clock.now += 60
            sync.schedule(OWNER, retry_parse_failed=True)
            sync.sync(OWNER, poll=True)
        with self.sessions() as session:
            source = session.get(db.BudgetGmailMessage, (OWNER, hashes["html-timeout"]))
            receipt = session.get(db.BudgetReceipt, receipt_ids["html-timeout"])
            self.assertEqual((source.outcome, receipt.gmail_review_reason), ("parse_failed", None))
