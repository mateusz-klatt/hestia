"""Keep the Gmail sync cursor moving past a crashing attachment on a manual forward."""
from dataclasses import replace
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call

from sqlalchemy import select

from hestia import db
from hestia.budget.gmail_client import GmailClient
from hestia.budget.gmail_message import GmailMessageProcessor
from hestia.budget.gmail_store import GMAIL_MESSAGE_DOMAIN, GmailStore, digest
from hestia.budget.gmail_sync import GmailSync
from hestia.budget.gmail_trust import PaymentSender
from hestia.budget.gmail_worker import WorkerUnavailable, _render, _validate_output
from tests.test_budget_gmail_message import GMAIL_HASH, MESSAGE_ID, _metadata, _raw
from tests.test_budget_gmail_sync import FakeClock, FakeGmailTransport, OWNER, SETTINGS, page, response


_FIXTURES = Path(__file__).parent / "fixtures" / "gmail" / "manual_forward"


class GmailForwardWorkerTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "forward-worker.db"
        _, self.sessions = db.init_db(self.path)
        with self.sessions.begin() as session:
            session.add_all([db.User(username=OWNER, password_hash="synthetic", role="admin"),
                             db.AppMeta(key="users_authoritative", value="1")])
        self.clock = FakeClock()
        self.store = GmailStore(self.sessions, clock=self.clock.wall)
        self.settings = replace(SETTINGS, owner_mailbox="owner@example.test", sender_allowlist=())

    @staticmethod
    def _process(settings, worker, envelope, *, raw=None):
        raw = envelope.as_bytes() if raw is None else raw
        run = Mock()
        run.message.side_effect = [_metadata(envelope, size=len(raw)), _raw(raw)]
        return GmailMessageProcessor(settings, worker).process(run, MESSAGE_ID, GMAIL_HASH)

    def test_forwarded_pdf_uses_direct_document_worker_and_ignores_adjacent_image(self):
        raw = (_FIXTURES / "document_with_image.eml").read_bytes()
        forwarded = BytesParser(policy=policy.default).parsebytes(raw)

        worker = Mock()
        worker.parse.side_effect = lambda kind, content: _validate_output(_render({"pdf": b"P", "text": b"T"}[kind] + content))
        result = self._process(self.settings, worker, forwarded, raw=raw)
        self.assertEqual((result.outcome, result.trust_path, result.source_kind, result.sender_domain),
                         ("imported", "owner_forward", "attachment", "vendor.example.test"))
        pdf, image = forwarded.iter_attachments()
        self.assertEqual((pdf.get_content_type(), image.get_content_type()), ("application/pdf", "image/png"))
        pdf_call = call("pdf", pdf.get_payload(decode=True))
        self.assertEqual(worker.parse.call_args_list.count(pdf_call), 1)

        direct = EmailMessage()
        direct["From"] = "accounts@vendor.example.test"
        direct["Authentication-Results"] = ("mx.google.com; dkim=pass header.d=vendor.example.test; "
                                            "dmarc=pass header.from=vendor.example.test")
        direct.set_content("The example invoice is attached.")
        direct.make_mixed()
        for attachment in forwarded.iter_attachments():
            direct.attach(attachment)
        direct_settings = replace(self.settings, document_senders=(PaymentSender("@vendor.example.test", "Fixture Supplies"),))
        worker.parse.reset_mock()
        comparison = self._process(direct_settings, worker, direct)
        self.assertEqual((comparison.outcome, comparison.trust_path, comparison.source_kind),
                         ("imported", "direct_allowlist", "attachment"))
        worker.parse.assert_called_once_with(*pdf_call.args)
        self.assertEqual(comparison.invoice, result.invoice)

        self.store.transition(OWNER, 1, "active")
        self.store.commit(OWNER, 1, {}, (result,))
        with self.sessions() as session:
            receipt, = session.scalars(select(db.BudgetReceipt))
            self.assertEqual((receipt.raw_shop_name, receipt.total_amount, receipt.receipt_date,
                              receipt.image_relpath, receipt.raw_ocr_text),
                             ("Fixture Supplies", "19.27", "2026-11-20", None, None))

    def test_forwarded_image_without_a_parseable_document_records_failure(self):
        raw = (_FIXTURES / "image_only.eml").read_bytes()
        envelope = BytesParser(policy=policy.default).parsebytes(raw)
        worker = Mock()
        worker.parse.side_effect = lambda kind, content: content.decode("utf-8")
        result = self._process(self.settings, worker, envelope, raw=raw)
        self.assertEqual((result.outcome, result.trust_path), ("parse_failed", "owner_forward"))
        self.assertIsNotNone(result.parse_failed_reason)
        self.assertTrue(all(exchange.args[0] == "text" for exchange in worker.parse.call_args_list))

        self.store.transition(OWNER, 1, "active")
        self.store.commit(OWNER, 1, {}, (result,))
        self.assertEqual(self.store.status(OWNER)["parse_failed_reasons"], {result.parse_failed_reason: 1})
        with self.sessions() as session:
            source = session.get(db.BudgetGmailMessage, (OWNER, GMAIL_HASH))
            self.assertEqual((source.outcome, source.receipt_id), ("parse_failed", None))
            self.assertIsNone(session.scalars(select(db.BudgetReceipt)).first())

    def test_forwarded_poison_pdf_is_isolated_and_following_payment_commits(self):
        settings = replace(self.settings,
                           payment_senders=(PaymentSender("@merchant.example.test", "Example Merchant"),))
        worker = Mock()
        worker.ready.return_value = True

        def parse(kind, content):
            if kind == "pdf":
                raise WorkerUnavailable("synthetic child exit")
            return content.decode("utf-8")

        worker.parse.side_effect = parse
        transport = FakeGmailTransport()
        transport.profile["emailAddress"] = settings.owner_mailbox
        transport.routes[("/messages", None)] = response(page("forward-poison", "forward-good"))
        for message_id, fixture in (("forward-poison", "poison_pdf.eml"), ("forward-good", "inline_en.eml")):
            raw = (_FIXTURES / fixture).read_bytes()
            envelope = BytesParser(policy=policy.default).parsebytes(raw)
            responses = {"raw": _raw(raw), "metadata": _metadata(envelope, size=len(raw))}
            transport.routes[(f"/messages/{message_id}", None)] = (
                lambda params, responses=responses, message_id=message_id:
                response({**responses[params["format"][0]], "id": message_id})
            )

        client = GmailClient(transport, monotonic=self.clock.monotonic, sleep=self.clock.sleep)
        sync = GmailSync(settings, self.store, client, GmailMessageProcessor(settings, worker), self.path)
        sync.transition(OWNER, 1, "active")
        with self.assertLogs("hestia.budget.gmail_sync", level="WARNING") as logs:
            result = sync.sync(OWNER)
        self.assertIn("reason=worker_crash", logs.output[0])
        self.assertEqual((result["imported_count"], result["skipped_count"], result["has_more"]), (1, 1, False))
        self.assertEqual(self.store.status(OWNER)["parse_failed_reasons"], {"worker_crash": 1})
        self.assertEqual(self.store.state(OWNER).history_id, "100")
        self.assertEqual(worker.ready.call_count, 2)
        self.assertIn(call("pdf", b"%PDF-1.4 synthetic-forward-poison\n"), worker.parse.call_args_list)
        with self.sessions() as session:
            messages = {row.gmail_id_hmac: row for row in session.scalars(select(db.BudgetGmailMessage))}
            receipt, = session.scalars(select(db.BudgetReceipt))
            failed = messages[digest(settings.hmac_secret, GMAIL_MESSAGE_DOMAIN, "forward-poison")]
            good = messages[digest(settings.hmac_secret, GMAIL_MESSAGE_DOMAIN, "forward-good")]
            self.assertEqual((failed.outcome, failed.trust_path, failed.receipt_id),
                             ("parse_failed", "spouse_forward", None))
            self.assertEqual((good.outcome, good.trust_path, good.receipt_id), ("imported", "owner_forward", receipt.id))
            self.assertEqual((receipt.status, receipt.raw_shop_name, receipt.total_amount),
                             ("needs_review", "Example Merchant", "17.25"))
