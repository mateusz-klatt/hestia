"""Regression for receipt fields lost when the owner manually forwards an invoice."""
from dataclasses import replace
from email import policy
from email.parser import BytesParser
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from sqlalchemy import select

from hestia import db
from hestia.budget.gmail_message import GmailMessageProcessor
from hestia.budget.gmail_store import GmailStore
from tests.test_budget_gmail_message import GMAIL_HASH, MESSAGE_ID, _metadata, _raw
from tests.test_budget_gmail_sync import NOW, OWNER, SETTINGS

FIXTURES = Path(__file__).parent / "fixtures" / "gmail" / "manual_forward"


class ManualForwardTests(TestCase):
    def test_owner_inline_invoice_populates_review_instead_of_storing_stub(self):
        raw = (FIXTURES / "invoice_inline.eml").read_bytes()
        envelope = BytesParser(policy=policy.default).parsebytes(raw)
        settings = replace(SETTINGS, owner_mailbox="owner@example.test")
        worker = Mock()
        worker.parse.side_effect = lambda _kind, payload: payload.decode()
        run = Mock()
        run.message.side_effect = [_metadata(envelope), _raw(raw)]
        pending = GmailMessageProcessor(settings, worker).process(run, MESSAGE_ID, GMAIL_HASH)

        with TemporaryDirectory() as directory:
            self.addCleanup(db.reset_engine_cache)
            _, sessions = db.init_db(Path(directory) / "forward.db")
            with sessions.begin() as session:
                session.add(db.User(username=OWNER, password_hash="synthetic", role="admin"))
                session.add(db.AppMeta(key="users_authoritative", value="1"))
            store = GmailStore(sessions, clock=lambda: NOW)
            store.transition(OWNER, 1, "active")
            store.commit(OWNER, 1, {}, (pending,))
            with sessions() as session:
                receipt = session.scalars(select(db.BudgetReceipt)).one()
                source = session.get(db.BudgetGmailMessage, (OWNER, GMAIL_HASH))
                self.assertEqual((source.trust_path, source.outcome, source.receipt_id),
                                 ("owner_forward", "imported", receipt.id))
                self.assertEqual((receipt.forwarded_manually, receipt.forwarded_sender_domain, receipt.status),
                                 (1, "vendor.example.test", "needs_review"))
                self.assertEqual((receipt.raw_shop_name, receipt.total_amount, receipt.receipt_date,
                                  receipt.invoice_number, receipt.due_date),
                                 ("Fixture Supplies", "19.27", "2026-11-04", "SYN-2026-17", "2026-12-04"))
