"""Keep manual forward review fields out of automatic Gmail evidence."""
from dataclasses import replace
from email import policy
from email.parser import BytesParser
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from hestia import db
from hestia.budget.gmail_card_import import waiting_key
from hestia.budget.gmail_message import GmailMessageProcessor
from hestia.budget.gmail_store import (
    GmailStore, _document_number_key, _failed_gateway_key, _gateway_ref_key, _payment_order_key,
    _payment_payee_key, _payment_sender_key,
)
from tests.test_budget_gmail_message import GMAIL_HASH, MESSAGE_ID, _metadata, _raw
from tests.test_budget_gmail_sync import NOW, OWNER, SETTINGS


_FIXTURES = Path(__file__).parent / "fixtures" / "gmail" / "manual_forward"


class GmailForwardStorageTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        _, self.sessions = db.init_db(Path(directory.name) / "forward-evidence.db")
        with self.sessions.begin() as session:
            session.add(db.User(username=OWNER, password_hash="synthetic", role="admin"))
            session.add(db.AppMeta(key="users_authoritative", value="1"))
        self.store = GmailStore(self.sessions, clock=lambda: NOW)
        self.store.transition(OWNER, 1, "active")

    def _parse(self, filename):
        raw = (_FIXTURES / filename).read_bytes()
        envelope = BytesParser(policy=policy.default).parsebytes(raw)
        worker = Mock()
        worker.parse.side_effect = lambda _kind, payload: payload.decode("utf-8")
        run = Mock()
        run.message.side_effect = [_metadata(envelope, size=len(raw)), _raw(raw)]
        settings = replace(SETTINGS, owner_mailbox="owner@example.test", sender_allowlist=())
        parsed = GmailMessageProcessor(settings, worker).process(run, MESSAGE_ID, GMAIL_HASH)
        self.assertTrue(parsed.forwarded_manually)
        return parsed

    def test_manual_gateway_cannot_shadow_or_attach_to_verified_payment(self):
        parsed = self._parse("inline_en.eml")
        payment = replace(parsed.payment, gateway=True, gateway_name="Fixture Gateway", status="paid", sender_hmac="a" * 64,
                          gateway_ref_hmac="b" * 64, gateway_ref_secondary_hmac="c" * 64,
                          order_reference_hmac="d" * 64, payee_hmac="e" * 64, blik_ref_hmac="f" * 64)
        manual = replace(parsed, payment=payment, rfc_message_id_hmac="1" * 64)
        verified = replace(manual, gmail_id_hmac="2" * 64, trust_path="direct_allowlist", forwarded_manually=False,
                           sender_domain=None, payment=replace(payment, status="registered"))
        manual_failure = replace(manual, gmail_id_hmac="3" * 64, outcome="skipped_non_receipt", payment=None,
                                 failed_gateway=(payment.gateway_name, payment.gateway_ref_hmac))
        self.assertEqual(self.store.commit(OWNER, 1, {}, (manual, verified, manual_failure)), (2, 1, True))

        with self.sessions() as session:
            manual_source = session.get(db.BudgetGmailMessage, (OWNER, GMAIL_HASH))
            verified_source = session.get(db.BudgetGmailMessage, (OWNER, verified.gmail_id_hmac))
            review = session.get(db.BudgetReceipt, manual_source.receipt_id)
            direct = session.get(db.BudgetReceipt, verified_source.receipt_id)
            self.assertNotEqual(review.id, direct.id)
            self.assertEqual((review.status, review.total_amount, review.forwarded_manually),
                             ("needs_review", "17.25", 1))
            self.assertEqual((review.gateway, review.gateway_ref_hmac, review.blik_ref_hmac,
                              review.evidence_for_receipt_id, manual_source.rfc_message_id_hmac), (None,) * 5)
            keys = (_gateway_ref_key, _payment_order_key, _payment_payee_key, _payment_sender_key)
            for key in keys:
                self.assertIsNone(session.get(db.AppMeta, key(review.id)))
                self.assertIsNotNone(session.get(db.AppMeta, key(direct.id)))
            self.assertEqual((direct.status, direct.gateway_status, direct.gateway_ref_hmac,
                              direct.evidence_for_receipt_id, verified_source.rfc_message_id_hmac),
                             ("imported", "registered", payment.gateway_ref_hmac, None, "1" * 64))
            self.assertIsNone(session.get(db.AppMeta, _failed_gateway_key(
                OWNER, payment.gateway_name, payment.gateway_ref_hmac,
            )))

    def test_manual_invoice_can_prune_a_direct_card_candidate_after_owner_confirmation(self):
        manual = self._parse("invoice_inline.eml")
        provenance = {"number_hmac": "3" * 64, "seller_key": "fixture supplies", "receipt_number_hmac": None,
                      "paid": False}
        discovery = replace(manual, gmail_id_hmac="2" * 64, trust_path="untrusted", forwarded_manually=False,
                            sender_domain=None, card_required=True, document_provenance=provenance)
        stage = waiting_key(OWNER, discovery.gmail_id_hmac)
        self.assertEqual(self.store.commit(OWNER, 1, {}, (manual, discovery), settle_cards=True), (1, 0, True))
        with self.sessions.begin() as session:
            self.assertIsNone(session.get(db.BudgetGmailMessage, (OWNER, discovery.gmail_id_hmac)))
            self.assertIsNotNone(session.get(db.AppMeta, stage))
            source = session.get(db.BudgetGmailMessage, (OWNER, GMAIL_HASH))
            review = session.get(db.BudgetReceipt, source.receipt_id)
            self.assertIsNone(session.get(db.AppMeta, _document_number_key(review.id)))
            review.status, review.payment_method, review.import_expires_at = "confirmed", "cash", None

        self.store.commit(OWNER, 1, {}, settle_cards=True)
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AppMeta, stage))
            source = session.get(db.BudgetGmailMessage, (OWNER, discovery.gmail_id_hmac))
            self.assertEqual((source.outcome, source.receipt_id), ("skipped_duplicate", None))
