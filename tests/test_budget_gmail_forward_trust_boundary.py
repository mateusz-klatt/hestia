"""Forwarded content supplies review fields without verified mail provenance."""

from dataclasses import replace
from email import policy
from email.parser import BytesParser
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from sqlalchemy import select

from hestia import db
from hestia.budget.gmail_card_import import waiting_key
from hestia.budget.gmail_message import GmailMessageProcessor
from hestia.budget.gmail_store import (
    GATEWAY_REF_DOMAIN, GMAIL_MESSAGE_DOMAIN, ORDER_REFERENCE_DOMAIN, PAYMENT_SENDER_DOMAIN, RFC_MESSAGE_DOMAIN,
    GmailStore, _document_number_key, _failed_gateway_key, _gateway_ref_key, _payment_order_key, _payment_payee_key,
    _payment_sender_key, _payment_strong_order_key, digest,
)
from hestia.budget.gmail_trust import PaymentSender
from hestia.budget.gmail_worker import _render, _validate_output
from tests.test_budget_gmail_message import _email, _metadata, _raw
from tests.test_budget_gmail_sync import NOW, OWNER, SETTINGS


_FIXTURES = Path(__file__).parent / "fixtures" / "gmail" / "manual_forward"
_SHOP = "orders@shop.example.test"
_P24 = "receipts@p24.example.test"
_PAYNOW = "receipts@paynow.example.test"
_P24_REFERENCE = "P24-SYN-123-ABC"
_PAYNOW_REFERENCE = "SYN1-ABC-DEF-123"
_SHOP_SUBJECT = "Potwierdzenie zamówienia nr 610027005"
_SHOP_BODY = "Zamówienie nr 610027005\nŁącznie: 62,50 PLN"
_P24_REGISTERED = (
    "Potwierdzamy zarejestrowaniu nowej transakcji.\nOdbiorca wpłaty: Example Shop\n"
    "Kwota transakcji: 62,50 PLN\nDodatkowe opłaty: 0,00 PLN"
)
_P24_PAID = (
    "Odbiorca wpłaty: Example Shop\nKwota transakcji: 62,50 PLN\n"
    "Dodatkowe opłaty: 1,50 PLN\nDo zapłaty: 64,00 PLN"
)


def _fixture(name):
    return BytesParser(policy=policy.default).parsebytes((_FIXTURES / f"{name}.eml").read_bytes())


def _forward(sender, subject, body, *, fixture="inline_en", original_id="copy@example.test"):
    outer = _fixture(fixture)
    marker, sender_header, date_header, subject_header = {
        "inline_en": ("---------- Forwarded message ---------", "From", "Date", "Subject"),
        "inline_pl": ("---------- Wiadomość przekazana dalej ---------", "Od", "Data", "Temat"),
        "inline_outlook": ("-----Original Message-----", "From", "Sent", "Subject"),
    }[fixture]
    outer.set_content(
        f"{marker}\n{sender_header}: {sender}\n{date_header}: Tue, 24 Nov 2026 15:27:00 +0100\n"
        f"{subject_header}: {subject}\nMessage-ID: <{original_id}>\n\n{body}\n"
    )
    return outer


class GmailForwardTrustBoundaryTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        _, self.sessions = db.init_db(Path(directory.name) / "forward-trust.db")
        with self.sessions.begin() as session:
            session.add(db.User(username=OWNER, password_hash="synthetic", role="admin"))
            session.add(db.AppMeta(key="users_authoritative", value="1"))
        self.store = GmailStore(self.sessions, clock=lambda: NOW)
        self.store.transition(OWNER, 1, "active")
        self.settings = replace(
            SETTINGS, owner_mailbox="owner@example.test", sender_allowlist=(),
            payment_senders=(
                PaymentSender(_SHOP, "Example Shop"),
                PaymentSender(_P24, "Example P24", gateway=True, provider="p24"),
                PaymentSender(_PAYNOW, "Example Paynow", gateway=True, provider="paynow"),
            ),
            document_senders=(PaymentSender(_PAYNOW, "Example Paynow"),),
        )
        self.worker = Mock()
        codes = {"text": b"T", "html": b"H", "pdf": b"P"}
        self.worker.parse.side_effect = lambda kind, data: _validate_output(_render(codes[kind] + data))
        self.processor = GmailMessageProcessor(self.settings, self.worker)

    def _parse(self, label, message):
        raw = message.as_bytes()
        run = Mock()
        run.message.side_effect = [{**_metadata(message, size=len(raw)), "id": label}, {**_raw(raw), "id": label}]
        return self.processor.process(run, label, digest(self.settings.hmac_secret, GMAIL_MESSAGE_DOMAIN, label))

    def _direct(self, label, sender, subject, body, *, rfc=None):
        rfc = rfc or f"{label}@example.test"
        message = _email(sender, body, rfc_id=f"<{rfc}>")
        message["Subject"] = subject
        pending = self._parse(label, message)
        self.assertEqual((pending.trust_path, pending.outcome), ("direct_allowlist", "imported"))
        return pending

    def _commit(self, item):
        return self.store.commit(OWNER, 1, {}, (item,))

    @staticmethod
    def _source(session, item):
        return session.get(db.BudgetGmailMessage, (OWNER, item.gmail_id_hmac))

    def _assert_review(self, session, item, *, trust, domain, suggestions):
        self.assertEqual((item.trust_path, item.forwarded_manually, item.card_required), (trust, True, False))
        self.assertEqual((item.rfc_message_id_hmac, item.document_provenance, item.failed_gateway), (None,) * 3)
        if item.payment is not None:
            payment = item.payment
            self.assertEqual((payment.sender_hmac, payment.order_reference_hmac, payment.payee_hmac,
                              payment.gateway_ref_hmac, payment.gateway_ref_secondary_hmac, payment.blik_ref_hmac,
                              payment.apple_document_hmac), (None,) * 7)
            self.assertFalse(payment.strong_order_reference)
        return self._assert_stored_review(session, item, trust=trust, domain=domain, suggestions=suggestions)

    def _assert_stored_review(self, session, item, *, trust, domain, suggestions):
        source = self._source(session, item)
        self.assertEqual((source.trust_path, source.outcome, source.rfc_message_id_hmac), (trust, "imported", None))
        receipt = session.get(db.BudgetReceipt, source.receipt_id)
        self.assertEqual((receipt.status, receipt.forwarded_manually, receipt.forwarded_sender_domain),
                         ("needs_review", 1, domain))
        self.assertEqual((receipt.raw_shop_name, receipt.total_amount, receipt.receipt_date), suggestions)
        self.assertEqual((receipt.gateway, receipt.gateway_status, receipt.gateway_ref_hmac, receipt.blik_ref_hmac,
                          receipt.evidence_for_receipt_id), (None,) * 5)
        self.assertIsNone(session.scalar(select(db.BudgetReceipt.id).where(
            db.BudgetReceipt.evidence_for_receipt_id == receipt.id,
        )))
        for key in (_payment_sender_key, _payment_order_key, _payment_strong_order_key,
                    _payment_payee_key, _gateway_ref_key, _document_number_key):
            self.assertIsNone(session.get(db.AppMeta, key(receipt.id)))
        return receipt

    def test_inline_shop_cannot_supply_verified_gateway_evidence(self):
        paid = self._direct("gateway-paid", _P24, f"Potwierdzenie ({_P24_REFERENCE})", _P24_PAID)
        self.assertEqual(self._commit(paid), (1, 0, True))
        forward = self._parse("shop-forward", _forward(
            _SHOP, _SHOP_SUBJECT, _SHOP_BODY, fixture="inline_outlook",
        ))
        self.assertEqual(self._commit(forward), (1, 0, True))
        with self.sessions() as session:
            review = self._assert_review(session, forward, trust="owner_forward", domain="shop.example.test",
                                         suggestions=("Example Shop", "62.5", "2026-11-24"))
            gateway_source = self._source(session, paid)
            gateway = session.get(db.BudgetReceipt, gateway_source.receipt_id)
            self.assertEqual((gateway_source.outcome, gateway.gateway_status, gateway.evidence_for_receipt_id),
                             ("imported", "paid", None))
            self.assertNotEqual(review.id, gateway.id)

        genuine = self._direct("shop-direct", _SHOP, _SHOP_SUBJECT, _SHOP_BODY)
        self.assertEqual(self._commit(genuine), (1, 0, True))
        with self.sessions() as session:
            genuine_source = self._source(session, genuine)
            gateway = session.get(db.BudgetReceipt, self._source(session, paid).receipt_id)
            self.assertEqual((genuine_source.outcome, gateway.evidence_for_receipt_id),
                             ("imported", genuine_source.receipt_id))
            for key, domain, value in (
                (_payment_sender_key, PAYMENT_SENDER_DOMAIN, _SHOP),
                (_payment_order_key, ORDER_REFERENCE_DOMAIN, "610027005"),
            ):
                self.assertEqual(session.get(db.AppMeta, key(genuine_source.receipt_id)).value,
                                 digest(self.settings.hmac_secret, domain, value))

    def test_inline_gateway_registration_cannot_claim_reference(self):
        registered_subject = f"Nowa transakcja płatnicza ({_P24_REFERENCE})"
        forward = self._parse("gateway-forward", _forward(
            _P24, registered_subject, _P24_REGISTERED, fixture="inline_pl",
        ))
        self.assertEqual(self._commit(forward), (1, 0, True))
        genuine = self._direct("gateway-direct", _P24, f"Potwierdzenie ({_P24_REFERENCE})", _P24_PAID)
        self.assertEqual(self._commit(genuine), (1, 0, True))
        with self.sessions() as session:
            review = self._assert_review(session, forward, trust="spouse_forward", domain="p24.example.test",
                                         suggestions=("Example Shop", "62.5", "2026-11-24"))
            genuine_source = self._source(session, genuine)
            paid = session.get(db.BudgetReceipt, genuine_source.receipt_id)
            reference = digest(self.settings.hmac_secret, GATEWAY_REF_DOMAIN, _P24_REFERENCE)
            self.assertNotEqual(review.id, paid.id)
            self.assertEqual((genuine_source.outcome, paid.status, paid.gateway_status, paid.gateway_ref_hmac,
                              paid.total_amount, paid.receipt_date, paid.evidence_for_receipt_id),
                             ("imported", "imported", "paid", reference, "64", "2026-11-25", None))
            self.assertIsNone(session.get(db.AppMeta, _failed_gateway_key(OWNER, paid.gateway, reference)))

    def test_inline_gateway_cancellation_cannot_tombstone_registration(self):
        registration = self._direct(
            "register", _PAYNOW, "Zarejestrowaliśmy zlecenie płatności",
            f"Zarejestrowaliśmy zlecenie płatności\nIdentyfikator transakcji: {_PAYNOW_REFERENCE}\n"
            "Odbiorca: Example Shop\nKwota transakcji: 24,75 PLN",
        )
        self.assertEqual(self._commit(registration), (1, 0, True))
        with self.sessions() as session:
            registered_id = self._source(session, registration).receipt_id

        cancellation = _forward(
            _PAYNOW, "Potwierdzenie anulowania zamówienia",
            f"Status transakcji: anulowana\nIdentyfikator transakcji: {_PAYNOW_REFERENCE}\nKwota transakcji: 24,75 PLN",
        )
        notice_only = self._parse("cancel-notice", cancellation)
        self.assertEqual((notice_only.outcome, notice_only.failed_gateway, notice_only.rfc_message_id_hmac),
                         ("skipped_non_receipt", None, None))
        self.assertEqual(self._commit(notice_only), (0, 1, True))

        invoice = next(at for at in _fixture("document_with_image").iter_attachments()
                       if at.get_content_type() == "application/pdf")
        cancellation.add_attachment(invoice.get_payload(decode=True), maintype="application", subtype="pdf")
        forward = self._parse("cancel-with-document", cancellation)
        self.assertEqual(self._commit(forward), (1, 0, True))
        reference = digest(self.settings.hmac_secret, GATEWAY_REF_DOMAIN, _PAYNOW_REFERENCE)
        with self.sessions() as session:
            review = self._assert_review(session, forward, trust="owner_forward", domain="paynow.example.test",
                                         suggestions=("Fixture Supplies", "19.27", "2026-11-20"))
            self.assertEqual(review.invoice_number, "SYN-PDF-2026-17")
            notice_source = self._source(session, notice_only)
            self.assertEqual((notice_source.outcome, notice_source.receipt_id, notice_source.rfc_message_id_hmac),
                             ("skipped_non_receipt", None, None))
            registered = session.get(db.BudgetReceipt, registered_id)
            row = self._source(session, registration)
            self.assertEqual((row.outcome, row.receipt_id, registered.gateway_status,
                              registered.gateway_ref_hmac, registered.evidence_for_receipt_id),
                             ("imported", registered_id, "registered", reference, None))
            self.assertIsNone(session.get(db.AppMeta, _failed_gateway_key(OWNER, registered.gateway, reference)))

        genuine = self._direct(
            "pay-now", _PAYNOW, "Potwierdzenie płatności",
            f"Status transakcji: opłacona\nIdentyfikator transakcji: {_PAYNOW_REFERENCE}\n"
            "Odbiorca: Example Shop\nKwota transakcji: 25,25 PLN",
        )
        self.assertEqual(self._commit(genuine), (0, 1, True))
        with self.sessions() as session:
            registered = session.get(db.BudgetReceipt, registered_id)
            self.assertEqual((registered.gateway_status, registered.total_amount, registered.evidence_for_receipt_id,
                              self._source(session, registration).outcome, self._source(session, genuine).outcome),
                             ("paid", "25.25", None, "imported", "skipped_duplicate"))

    def test_inline_message_id_cannot_deduplicate_direct_mail(self):
        shared_id = "shared-message@shop.example.test"
        forward = self._parse("forwarded-rfc", _forward(
            _SHOP, _SHOP_SUBJECT, _SHOP_BODY, original_id=shared_id,
        ))
        self.assertEqual(self._commit(forward), (1, 0, True))
        self.assertEqual(self._commit(forward), (0, 0, True))
        genuine = self._direct("direct-rfc", _SHOP, _SHOP_SUBJECT, _SHOP_BODY, rfc=shared_id)
        self.assertEqual(self._commit(genuine), (1, 0, True))
        with self.sessions() as session:
            review = self._assert_review(session, forward, trust="owner_forward", domain="shop.example.test",
                                         suggestions=("Example Shop", "62.5", "2026-11-24"))
            genuine_source = self._source(session, genuine)
            receipt = session.get(db.BudgetReceipt, genuine_source.receipt_id)
            self.assertNotEqual(review.id, receipt.id)
            self.assertEqual((genuine_source.outcome, receipt.status, receipt.evidence_for_receipt_id),
                             ("imported", "imported", None))
            self.assertEqual(genuine_source.rfc_message_id_hmac,
                             digest(self.settings.hmac_secret, RFC_MESSAGE_DOMAIN, shared_id))

    def test_store_forces_review_before_card_staging_for_forward_trust(self):
        invoice = next(at for at in _fixture("document_with_image").iter_attachments()
                       if at.get_content_type() == "application/pdf")
        email = _email(_PAYNOW, "See the attached invoice.", rfc_id="<verified-document@example.test>")
        email["Subject"] = "Example invoice"
        email.add_attachment(invoice.get_payload(decode=True), maintype="application", subtype="pdf")
        genuine = self._parse("genuine-document", email)
        self.assertIsNotNone(genuine.document_provenance)
        unsafe = replace(
            genuine, gmail_id_hmac=digest(self.settings.hmac_secret, GMAIL_MESSAGE_DOMAIN, "unsafe-forward"),
            trust_path="owner_forward", forwarded_manually=False, card_required=True, sender_domain="paynow.example.test",
        )
        self.assertEqual(self._commit(unsafe), (1, 0, True))
        self.assertEqual(self._commit(genuine), (1, 0, True))
        with self.sessions() as session:
            review = self._assert_stored_review(session, unsafe, trust="owner_forward", domain="paynow.example.test",
                                                suggestions=("Fixture Supplies", "19.27", "2026-11-20"))
            self.assertIsNone(session.get(db.AppMeta, waiting_key(OWNER, unsafe.gmail_id_hmac)))
            direct_source = self._source(session, genuine)
            self.assertEqual(direct_source.outcome, "imported")
            self.assertNotEqual(review.id, direct_source.receipt_id)
            self.assertIsNotNone(session.get(db.AppMeta, _document_number_key(direct_source.receipt_id)))
