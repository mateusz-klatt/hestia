"""Receipts are matched without SQLite's write lock, and what others save meanwhile always wins (#604)."""
from contextlib import contextmanager
import sqlite3
from unittest import mock

from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from hestia import db
from hestia.budget import gmail_card_match, gmail_store, runtime, store as store_module
from hestia.budget.gmail_document import ImportedDocument
from hestia.budget.gmail_payment import _payee_key
from hestia.budget.gmail_store import GmailStore, PendingMessage
from hestia.budget.jobs import BudgetJobRunner
from hestia.budget.normalize import AccountSnapshot, Snapshot
from hestia.budget.receipt_transaction_search import ReceiptTransactionSearch
from hestia.budget.views import BudgetHTTPStore
from tests.test_budget_analytics_store import AnalyticsCase

OWNER = "owner"
SHOP = "Cedar Tools"
DAY = "2026-11-23"
CARD_LINES = ["Płatność kartą", SHOP]
POSTPONED = "WARNING:hestia.budget.store:Receipt link check postponed (%s)"


class Crash(BaseException):
    """The process ends here, so no handler may clean up."""


class ReceiptWriteLockTests(AnalyticsCase):
    def setUp(self):
        super().setUp()
        self.now = 1795600000
        self.gmail = GmailStore(self.sessions, clock=lambda: self.now)
        self.gmail.transition(OWNER, 1, "active", "0" * 64)
        self.receipts = ReceiptTransactionSearch(self.sessions, clock=lambda: self.now, cursor_secret=b"write-lock-test")

    def add_debit(self, reference, amount="7.5"):
        return self.add_transaction("a", reference, entry_reference=reference, amount=amount, booking_date=DAY,
                                    transaction_date=DAY, remittance_information=CARD_LINES)

    def document(self, number, amount="7.5", *, card_required=True):
        invoice = ImportedDocument(SHOP, None, f"TEST/{number}", amount, "PLN", DAY, None, "invoice", True, None)
        return PendingMessage(
            f"{number:064x}", self.now, "untrusted", "imported", rfc_message_id_hmac=f"{number:063x}f", invoice=invoice,
            document_provenance={"number_hmac": f"{number:062x}ff", "seller_key": _payee_key(SHOP), "paid": True,
                                 "receipt_number_hmac": None}, card_required=card_required)

    def finish_mail_sync(self, *items):
        return self.gmail.commit(OWNER, 1, {"sync_phase": "idle", "last_sync_at": self.now}, items, settle_cards=True)

    def commit_bank(self, *transactions):
        self.store.commit_snapshot("bank", Snapshot(self.now + 10000, tuple(
            AccountSnapshot(primary, None, transactions if primary == "a" else None) for primary in ("a", "b", "c", "d")
        ), "2026-01-01", "2026-12-31"))

    def saved(self):
        return {row.invoice_number: (row.status, row.total_amount, row.linked_entry_ref, row.version)
                for row in self.rows(db.BudgetReceipt)}

    def waiting(self):
        return [row.key for row in self.rows(db.AppMeta) if row.key.startswith("budget_gmail_card_wait:")]

    def unchecked(self):
        return [row.value for row in self.rows(db.AppMeta) if row.key == "budget_receipt_links_unchecked:owner"]

    def write_lock_is_free(self):
        """Try to take the lock from another connection, without waiting."""
        connection = sqlite3.connect(self.path, timeout=0, isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("ROLLBACK")
        except sqlite3.OperationalError:
            return False
        finally:
            connection.close()
        return True

    @contextmanager
    def while_comparing(self, action):
        """Run an action each time a document is compared with a card debit, and collect what it returns."""
        compare, results, failures = gmail_card_match._payment_matches, [], []

        def observed(*args):
            results.append(None)
            try:
                results[-1] = action()
            except Exception as error:
                failures.append(error)  # The matcher skips a debit on some errors, which would hide this one.
                raise
            return compare(*args)

        with mock.patch.object(gmail_card_match, "_payment_matches", observed):
            yield results
        self.assertTrue(results, "no document was compared")
        self.assertEqual(failures, [])

    @contextmanager
    def once_while_comparing(self, change):
        """Let somebody else save a change while the first comparison runs."""
        changes = [change]
        with self.while_comparing(lambda: changes and changes.pop()()):
            yield

    def save_by_hand(self, *, link_to=None, **changes):
        """What the app saves when the user edits the receipt, with the debit picked for it or without a link."""
        row, = self.rows(db.BudgetReceipt)
        values = {"receipt_id": row.id, "expected_version": row.version, "receipt_kind": "purchase",
                  "receipt_date": DAY, "receipt_time": None, "total_amount": row.total_amount, "currency": "PLN",
                  "payment_method": "card", "link": None, **changes}
        if link_to is None:
            self.receipts.confirm(OWNER, values)
            return
        with self.sessions() as session:
            row_id = session.scalar(
                text("SELECT rowid FROM budget_transactions WHERE entry_reference = :reference"), {"reference": link_to})
        picked, = (item["id"] for item in self.receipts.search_transactions(OWNER, {"receipt_id": row.id})["items"]
                   if item["id"].startswith(f"{row_id}."))
        self.receipts.confirm_manual(OWNER, {**values, "link": {"transaction_id": picked}})

    def delete_by_hand(self):
        row, = self.rows(db.BudgetReceipt)
        self.receipts.delete(OWNER, {"receipt_id": row.id, "expected_version": row.version})

    def link_automatically(self):
        """A receipt that the mail import has linked to the only debit that fits."""
        debit = self.add_debit("sale")
        self.assertEqual(self.finish_mail_sync(self.document(1)), (1, 0, True))
        self.assertEqual(self.saved(), {"TEST/1": ("confirmed", "7.5", "sale", 2)})
        return debit

    def linked_receipt(self, number, reference, amount="7.5"):
        """A confirmed receipt as the user links it, with evidence that no longer fits the bank data."""
        return db.BudgetReceipt(
            id=f"receipt-{number}", owner=OWNER, status="confirmed", source_kind="photo", document_kind="receipt",
            receipt_kind="purchase", raw_shop_name=SHOP, invoice_number=number, receipt_date=DAY, total_amount=amount,
            currency="PLN", payment_method="card", version=1, created_at=self.now, updated_at=self.now,
            linked_account_id=self.accounts["a"], linked_entry_ref=reference, linked_fingerprint="0" * 64,
            linked_evidence="{}")

    # Mail import

    def test_others_can_write_while_mail_documents_are_matched(self):
        self.add_debit("sale")
        self.add_debit("pending-sale", "9")
        self.gmail.commit(OWNER, 1, {}, [self.document(2, "9", card_required=False)])
        with self.while_comparing(self.write_lock_is_free) as free:
            self.assertEqual(self.finish_mail_sync(self.document(1)), (1, 0, True))
        self.assertEqual(set(free), {True})
        self.assertEqual(self.saved(), {"TEST/1": ("confirmed", "7.5", "sale", 2),
                                        "TEST/2": ("confirmed", "9", "pending-sale", 2)})

    def test_mail_import_keeps_a_link_that_the_user_makes_while_it_matches(self):
        self.add_debit("sale")

        def link_another_receipt():
            with self.sessions.begin() as session:
                session.add(self.linked_receipt("BY-HAND", "sale"))

        with self.once_while_comparing(link_another_receipt):
            self.assertEqual(self.finish_mail_sync(self.document(1)), (0, 0, True))
        self.assertEqual(self.saved(), {"BY-HAND": ("confirmed", "7.5", "sale", 1)})
        self.assertEqual(len(self.waiting()), 1)

    def test_mail_import_keeps_an_edit_that_the_user_makes_while_it_matches(self):
        self.add_debit("sale")
        self.gmail.commit(OWNER, 1, {}, [self.document(1, card_required=False)])
        with self.once_while_comparing(lambda: self.save_by_hand(payment_method="cash")):
            self.assertEqual(self.finish_mail_sync(), (0, 0, True))
        self.assertEqual(self.saved(), {"TEST/1": ("confirmed", "7.5", None, 2)})

    def test_mail_import_does_not_bring_back_a_receipt_that_the_user_deletes_while_it_matches(self):
        self.add_debit("sale")
        self.gmail.commit(OWNER, 1, {}, [self.document(1, card_required=False)])
        with self.once_while_comparing(self.delete_by_hand):
            self.assertEqual(self.finish_mail_sync(), (0, 0, True))
        self.assertEqual(self.saved(), {})

    def test_mail_import_matches_again_when_the_bank_data_changes_meanwhile(self):
        self.add_debit("sale")

        with self.once_while_comparing(lambda: self.add_debit("twin")):
            self.assertEqual(self.finish_mail_sync(self.document(1)), (0, 0, True))
        # Two debits fit now, so none of them may be chosen.
        self.assertEqual(self.saved(), {})
        self.assertEqual(len(self.waiting()), 1)

    def test_mail_documents_wait_for_the_next_sync_when_the_bank_data_never_rests(self):
        self.add_debit("sale")

        def change_ledger():
            with self.sessions.begin() as session:
                row = session.get(db.BudgetTransaction, (self.accounts["a"], "sale"))
                row.observed_at += 1

        with self.while_comparing(change_ledger) as attempts, \
                self.assertLogs("hestia.budget.gmail_store", "WARNING") as captured:
            self.assertEqual(self.finish_mail_sync(self.document(1)), (0, 0, True))
        self.assertEqual(len(attempts), gmail_store.MATCH_ATTEMPTS)
        self.assertIn("left for the next sync", captured.output[0])
        self.assertEqual((self.saved(), len(self.waiting())), ({}, 1))
        state = self.gmail.state(OWNER)
        self.assertEqual((state.sync_phase, state.last_sync_at), ("idle", self.now))
        self.assertEqual(self.finish_mail_sync(), (1, 0, True))
        self.assertEqual(self.saved(), {"TEST/1": ("confirmed", "7.5", "sale", 2)})

    def test_many_mail_documents_are_linked_in_several_short_transactions(self):
        amounts = [f"{number}.25" for number in range(1, 24)]
        for amount in amounts:
            self.add_debit(f"sale-{amount}", amount)
        free, synced = [], []

        def pause(seconds):
            # Longer than the 100 ms after which a waiting SQLite connection looks again.
            self.assertGreater(seconds, 0.1)
            free.append(self.write_lock_is_free())
            synced.append(self.gmail.state(OWNER).last_sync_at)
            with self.sessions.begin() as session:
                session.get(db.BudgetTransaction, (self.accounts["a"], "debit")).observed_at += 1

        items = [self.document(number, amount) for number, amount in enumerate(amounts, 1)]
        with mock.patch.object(gmail_store.time, "sleep", pause):
            self.assertEqual(self.finish_mail_sync(*items), (23, 0, True))
        # The sync only counts as finished after the last document, and a changed ledger does not lose any.
        self.assertEqual((free, synced), ([True], [None]))
        self.assertEqual(self.gmail.state(OWNER).last_sync_at, self.now)
        self.assertEqual({(status, amount, entry) for status, amount, entry, _ in self.saved().values()},
                         {("confirmed", amount, f"sale-{amount}") for amount in amounts})
        self.assertEqual(self.waiting(), [])

    # Bank sync

    def test_others_can_write_while_links_are_checked_after_a_bank_sync(self):
        debit = self.link_automatically()
        with self.while_comparing(self.write_lock_is_free) as free:
            self.commit_bank(debit, {**debit, "entry_reference": "other-sale", "amount": "9"})
        self.assertEqual(set(free), {True})
        self.assertIsNotNone(self.transaction(reference="other-sale"))
        self.assertEqual(self.saved(), {"TEST/1": ("confirmed", "7.5", "sale", 2)})
        self.assertEqual(self.unchecked(), [])

    def check_links_during(self, change):
        """A second equal purchase makes the automatic link doubtful, so without the change it would go to review."""
        debit = self.link_automatically()
        with self.once_while_comparing(change):
            self.commit_bank(debit, {**debit, "entry_reference": "twin"})
        self.assertEqual(self.unchecked(), [])
        return self.saved()

    def test_a_doubtful_automatic_link_goes_to_review(self):
        self.assertEqual(self.check_links_during(lambda: None), {"TEST/1": ("needs_review", "7.5", "sale", 3)})

    def test_link_check_keeps_a_link_that_the_user_confirms_meanwhile(self):
        self.assertEqual(self.check_links_during(lambda: self.save_by_hand(link_to="sale")),
                         {"TEST/1": ("confirmed", "7.5", "sale", 3)})

    def test_link_check_keeps_another_link_that_the_user_chooses_meanwhile(self):
        self.assertEqual(self.check_links_during(lambda: self.save_by_hand(link_to="twin")),
                         {"TEST/1": ("confirmed", "7.5", "twin", 3)})

    def test_link_check_keeps_a_receipt_that_the_user_unlinks_meanwhile(self):
        self.assertEqual(self.check_links_during(self.save_by_hand), {"TEST/1": ("confirmed", "7.5", None, 3)})

    def test_link_check_does_not_bring_back_a_receipt_that_the_user_deletes_meanwhile(self):
        self.assertEqual(self.check_links_during(self.delete_by_hand), {})

    def test_links_are_checked_later_when_the_process_ends_after_the_bank_import(self):
        debit = self.link_automatically()
        twin = {**debit, "entry_reference": "twin"}

        def crash():
            raise Crash

        def start_again():
            runner = BudgetJobRunner(self.path, clock=lambda: self.now, config_loader=lambda: self.config)
            self.assertIsNone(runner.step())

        def sync_from_the_command_line():
            with mock.patch.object(runtime, "_run_connection", return_value={}):
                runtime.run_once(self.config, path=self.path, clock=lambda: self.now)

        def next_snapshot():
            self.commit_bank(debit, twin)

        for resume in (start_again, sync_from_the_command_line, next_snapshot):
            with self.subTest(resume=resume.__name__):
                with self.sessions.begin() as session:
                    session.query(db.BudgetTransaction).filter_by(entry_reference="twin").delete()
                    row = session.query(db.BudgetReceipt).one()
                    row.status, row.version = "confirmed", 2
                with self.while_comparing(crash), self.assertRaises(Crash):
                    self.commit_bank(debit, twin)
                self.assertIsNotNone(self.transaction(reference="twin"))
                self.assertEqual(self.saved(), {"TEST/1": ("confirmed", "7.5", "sale", 2)})
                self.assertEqual(len(self.unchecked()), 1)
                resume()
                self.assertEqual(self.saved(), {"TEST/1": ("needs_review", "7.5", "sale", 3)})
                self.assertEqual(self.unchecked(), [])

    def test_a_busy_database_postpones_the_link_check_but_not_the_bank_import(self):
        debit = self.link_automatically()
        busy = OperationalError("BEGIN IMMEDIATE", {}, sqlite3.OperationalError("database is locked"))
        with mock.patch.object(store_module, "reconcile_receipt_links", side_effect=busy), \
                self.assertLogs("hestia.budget.store", "WARNING") as captured:
            self.commit_bank(debit, {**debit, "entry_reference": "twin"})
        self.assertEqual(captured.output, [POSTPONED % "OperationalError"])
        self.assertIsNotNone(self.transaction(reference="twin"))
        self.assertEqual(len(self.unchecked()), 1)
        self.now += 60
        self.store.check_receipt_links()
        self.assertEqual(self.saved(), {"TEST/1": ("needs_review", "7.5", "sale", 3)})
        self.assertEqual(self.unchecked(), [])

    def test_a_newer_bank_import_keeps_its_own_link_check(self):
        debit = self.link_automatically()

        def import_again():
            with self.sessions.begin() as session:
                session.merge(db.AppMeta(key="budget_receipt_links_unchecked:owner", value="newer"))

        with self.once_while_comparing(import_again):
            self.commit_bank(debit)
        self.assertEqual(self.unchecked(), ["newer"])
        self.store.check_receipt_links()
        self.assertEqual(self.unchecked(), [])

    def test_many_doubtful_links_are_latched_in_several_short_transactions(self):
        count = store_module.RECEIPT_LINK_BATCH + 1
        for number in range(count):
            self.add_debit(f"sale-{number}")
        with self.sessions.begin() as session:
            session.add_all(self.linked_receipt(number, f"sale-{number}") for number in range(count))
        free, unchecked = [], []

        def pause(seconds):
            self.assertGreater(seconds, 0.1)
            free.append(self.write_lock_is_free())
            unchecked.append(len(self.unchecked()))

        with mock.patch.object(store_module.time, "sleep", pause):
            self.commit_bank()
        self.assertEqual((free, unchecked, self.unchecked()), ([True], [1], []))
        self.assertEqual({(status, version) for status, _, _, version in self.saved().values()}, {("needs_review", 2)})
        audits = [row.subject_id for row in self.rows(db.BudgetAnalyticsAudit) if row.action == "source_changed"]
        self.assertEqual(sorted(audits), sorted(f"receipt-{number}" for number in range(count)))

    # A link check that keeps failing (#620)

    @contextmanager
    def failing_links(self, broken_owner=OWNER):
        """No check of this owner's links succeeds. Collects the minutes at which one was tried."""
        start, tries, scan = self.now, [], store_module.outdated_receipt_links

        def broken(session, owner):
            if owner != broken_owner:
                return scan(session, owner)
            tries.append((self.now - start) / 60)
            raise ValueError(f"private details of {owner}")

        with mock.patch.object(store_module, "outdated_receipt_links", broken), \
                self.assertLogs("hestia.budget.store", "WARNING") as captured:
            yield tries
        self.assertEqual(captured.output, [POSTPONED % "ValueError"] * len(tries))

    def idle(self, minutes):
        """What the job runner does each minute while no job waits."""
        runner = BudgetJobRunner(self.path, clock=lambda: self.now, config_loader=lambda: self.config)
        for _ in range(minutes):
            self.now += 60
            self.assertIsNone(runner.step())

    def shown(self, owner=OWNER):
        store = BudgetHTTPStore(self.sessions, clock=lambda: self.now, cursor_secret=b"write-lock-test")
        return store.receipt_link_check_failing(owner)

    def leave_links_unchecked(self, *transactions):
        """The process ends after the bank import, before it has checked the links."""
        with mock.patch.object(store_module, "outdated_receipt_links", side_effect=Crash), self.assertRaises(Crash):
            self.commit_bank(*transactions)

    def test_a_link_check_that_always_fails_is_tried_less_and_less_often(self):
        debit = self.link_automatically()
        with self.failing_links() as tries:
            self.commit_bank(debit)
            self.idle(160)
        self.assertEqual(tries, [0, 1, 6, 36, 96, 156])

    def test_a_failing_link_check_is_shown_until_it_succeeds(self):
        debit = self.link_automatically()
        twin = {**debit, "entry_reference": "twin"}
        self.assertFalse(self.shown())
        with self.failing_links():
            self.commit_bank(debit, twin)
            self.idle(5)
            self.assertFalse(self.shown())
            self.idle(1)
            self.assertTrue(self.shown())
        self.idle(29)
        self.assertTrue(self.shown())
        self.assertEqual(self.saved(), {"TEST/1": ("confirmed", "7.5", "sale", 2)})
        self.idle(1)
        self.assertFalse(self.shown())
        self.assertEqual(self.saved(), {"TEST/1": ("needs_review", "7.5", "sale", 3)})
        self.assertEqual(self.unchecked(), [])
        with self.failing_links():
            self.commit_bank(debit, twin)
        self.assertFalse(self.shown())  # A success ends the count.

    def test_a_new_bank_import_checks_the_links_again_at_once(self):
        debit = self.link_automatically()
        with self.failing_links() as tries:
            self.commit_bank(debit)
            self.idle(10)
            self.assertTrue(self.shown())
            self.commit_bank(debit)
            self.assertTrue(self.shown())  # Only a successful check may end the warning.
            self.idle(10)
        self.assertEqual(tries, [0, 1, 6, 10, 11, 16])
        self.commit_bank(debit)
        self.assertFalse(self.shown())
        self.assertEqual(self.unchecked(), [])

    def test_a_failing_link_check_does_not_affect_another_owner(self):
        debit = self.link_automatically()
        with self.failing_links("other") as tries:
            self.store.commit_snapshot("other-bank", Snapshot(
                self.now + 10000, (AccountSnapshot("foreign", None, ()),), "2026-01-01", "2026-12-31"))
            for tried in ([0, 1], [0, 1, 6]):
                self.idle(2)
                self.leave_links_unchecked(debit, {**debit, "entry_reference": "twin"})
                self.idle(1)
                # In the first of these rounds the failing check still waits, in the second it fails before this one.
                self.assertEqual(tries, tried)
                self.assertEqual(self.unchecked(), [])
        self.assertEqual(self.saved(), {"TEST/1": ("needs_review", "7.5", "sale", 3)})
        self.assertEqual((self.shown("other"), self.shown()), (True, False))

    def test_a_changed_clock_brings_one_early_link_check(self):
        debit = self.link_automatically()
        with self.failing_links() as tries:
            self.commit_bank(debit)
            self.idle(40)
            self.assertEqual(len(tries), 4)  # The next one follows after an hour.
            for count, hours in enumerate((-1, -24 * 365, 24 * 365), 5):
                self.now += hours * 3600
                self.idle(30)
                self.assertEqual(len(tries), count, hours)

    def test_a_link_check_failure_that_cannot_be_saved_is_not_counted(self):
        debit = self.link_automatically()
        self.leave_links_unchecked(debit)
        mark = self.unchecked()
        busy = OperationalError("BEGIN IMMEDIATE", {}, sqlite3.OperationalError("database is locked"))
        with mock.patch.object(self.store, "transaction", side_effect=busy), \
                self.assertLogs("hestia.budget.store", "WARNING") as captured:
            self.store.check_receipt_links()
        self.assertEqual(captured.output, [POSTPONED % "OperationalError"])
        self.assertEqual(self.unchecked(), mark)
        self.store.check_receipt_links()
        self.assertEqual(self.unchecked(), [])

    def test_a_failed_link_check_keeps_the_mark_of_a_newer_bank_import(self):
        debit = self.link_automatically()

        def import_again(_session, _owner):
            with self.sessions.begin() as session:
                session.merge(db.AppMeta(key="budget_receipt_links_unchecked:owner", value="newer"))
            raise ValueError

        with mock.patch.object(store_module, "outdated_receipt_links", import_again), \
                self.assertLogs("hestia.budget.store", "WARNING"):
            self.commit_bank(debit)
        self.assertEqual(self.unchecked(), ["newer"])

    def test_the_mark_of_an_older_version_counts_no_failures(self):
        with self.sessions.begin() as session:
            session.add(db.AppMeta(key="budget_receipt_links_unchecked:owner",
                                   value="00000000-0000-4000-8000-000000000000"))
        self.assertFalse(self.shown())
        with self.failing_links() as tries:
            self.store.check_receipt_links()
            self.idle(6)
        self.assertEqual(tries, [0, 1, 6])
        self.assertTrue(self.shown())
