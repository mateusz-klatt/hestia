"""Selection never follows config implicitly; confirmations retain owner identity."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
import unittest
from unittest import mock

from hestia import db
from hestia.budget import runtime
from hestia.budget.scheduler import BudgetScheduler
from hestia.budget.store import ACCOUNT_KINDS, BudgetStore, BudgetStoreError
from tests import test_budget_store as fixtures
from tests.test_budget_runtime import AdvancingTime, SyntheticBank


class BudgetAccountControlTests(AdvancingTime, unittest.TestCase):
    setUp = fixtures.BudgetStoreTests.setUp
    tearDown = fixtures.BudgetStoreTests.tearDown
    rows = fixtures.BudgetStoreTests.rows

    def test_new_accounts_disabled_and_opt_out_survives_every_reconciliation(self):
        config = fixtures.configuration(accounts=("synthetic-hash", "second"))
        self.store.configure(config)
        accounts = self.store.accounts("owner")
        self.assertEqual(len(accounts), 2)
        self.assertTrue(all(row["configured"] and not row["selected"] and not row["active"] for row in accounts))
        self.assertEqual(self.store.selected_hashes("bank", "owner"), set())
        self.assertFalse(self.store.start_attempt("bank"))
        first_id = accounts[0]["id"]
        self.store.set_account_selected("owner", first_id, True, actor="operator:1000")
        self.store.set_account_selected("owner", first_id, False, actor="operator:1000")
        before = self.store.accounts("owner")
        for _ in range(2):
            self.store.configure(config)
        with mock.patch.object(runtime, "credentials") as credentials:
            result = runtime.run_once(config, path=self.path, clock=lambda: self.now, client_factory=mock.Mock(),
                                      monotonic=self.monotonic, sleeper=self.sleep)
        credentials.assert_not_called()
        self.assertEqual(result["results"][0]["state"], "deferred")
        self.assertEqual(self.store.accounts("owner"), before)
        self.assertEqual(len(self.rows(db.BudgetAccountAudit)), 2)

    def test_effective_selection_filters_http_and_rechecks_at_commit(self):
        self.now = datetime(2026, 11, 20, 12, tzinfo=timezone.utc).timestamp()
        config = fixtures.configuration(accounts=("synthetic-hash", "second"))
        self.store.configure(config)
        target = next(row for row in self.rows(db.BudgetAccount) if row.identification_hash == "second")
        self.store.set_account_selected("owner", target.id, True, actor="operator")
        bank = SyntheticBank(config)
        # Preserve a real fake-provider response for both configured accounts,
        # while proving only the second account's endpoint is accessed.
        from tests.test_budget_runtime import SECOND_UID, ACCOUNT_UID
        with mock.patch.object(runtime, "credentials", return_value=(b"fake-key", fixtures.APP)):
            result = runtime.run_once(config, path=self.path, clock=lambda: self.now,
                                      client_factory=mock.Mock(return_value=bank),
                                      monotonic=self.monotonic, sleeper=self.sleep)
        paths = [path for path, _ in bank.calls]
        self.assertIn(f"/accounts/{SECOND_UID}/transactions", paths)
        self.assertNotIn(f"/accounts/{ACCOUNT_UID}/transactions", paths)
        self.assertEqual(result["results"][0]["state"], "updated")
        self.assertEqual(len(self.rows(db.BudgetTransaction)), 1)
        self.store.set_account_selected("owner", target.id, False, actor="operator")
        with self.assertRaisesRegex(BudgetStoreError, "selection changed"):
            self.store.commit_snapshot("bank", fixtures.snapshot(fixtures.transaction(), account_hash="second",
                                                                 valid_until=self.now + 10000))
        self.assertEqual(len(self.rows(db.BudgetTransaction)), 1)

    def test_retirement_preserves_choice_and_requires_allowlist_for_selection(self):
        config = fixtures.configuration()
        fixtures.prepare_selected(self.store, config)
        account_id = self.store.accounts("owner")[0]["id"]
        self.store.configure(replace(config, connections=()))
        retired = self.store.accounts("owner")[0]
        self.assertTrue(retired["selected"])
        self.assertFalse(retired["active"])
        self.assertFalse(retired["configured"])
        self.assertEqual(self.store.selected_hashes("bank", "owner"), set())
        with self.assertRaises(BudgetStoreError):
            self.store.set_account_selected("owner", account_id, True, actor="operator")
        self.store.set_account_selected("owner", account_id, False, actor="operator")
        self.store.configure(config)
        restored = self.store.accounts("owner")[0]
        self.assertEqual(restored["id"], account_id)
        self.assertFalse(restored["selected"])
        self.assertTrue(restored["configured"])
        self.assertFalse(restored["active"])

    def test_closed_account_is_selected_but_never_fetched_until_it_is_reopened(self):
        config = fixtures.configuration()
        fixtures.prepare_selected(self.store, config)
        account_id = self.store.accounts("owner")[0]["id"]
        self.assertTrue(BudgetScheduler(self.store).can_start(config.connections[0]))
        closed = self.store.set_account_closed("owner", account_id, True, actor="operator")
        self.assertTrue(closed["changed"] and closed["closed"] and closed["selected"])
        self.assertFalse(closed["active"])
        self.assertFalse(self.store.set_account_closed("owner", account_id, True, actor="operator")["changed"])
        self.store.configure(config)
        listed, = self.store.accounts("owner")
        self.assertTrue(listed["closed"])
        self.assertEqual(listed["control_version"], closed["control_version"])
        self.assertEqual(self.store.selected_hashes("bank", "owner"), set())
        self.assertFalse(self.store.start_attempt("bank"))
        self.assertFalse(BudgetScheduler(self.store).can_start(config.connections[0]))
        with self.assertRaisesRegex(BudgetStoreError, "selection changed"):
            self.store.start_component_attempt("bank", "synthetic-hash", "balances", attempt_id="attempt")
        with self.assertRaisesRegex(BudgetStoreError, "selection changed"):
            self.store.commit_snapshot("bank", fixtures.snapshot(fixtures.transaction(), valid_until=self.now + 10000))
        status, = self.store.status(owner="owner")
        self.assertEqual((status["configured_accounts"], status["selected_accounts"]), (1, 0))
        for component in status["accounts"][0]["components"].values():
            self.assertEqual((component["state"], component["stale"]), ("blocked", False))
        with self.assertRaisesRegex(BudgetStoreError, "must be a boolean"):
            self.store.set_account_closed("owner", account_id, 1, actor="operator")
        reopened = self.store.set_account_closed("owner", account_id, False, actor="operator")
        self.assertTrue(reopened["active"])
        self.assertEqual(self.store.selected_hashes("bank", "owner"), {"synthetic-hash"})
        audit = [(row.field, row.old_value_json, row.new_value_json) for row in self.rows(db.BudgetAccountAudit)]
        self.assertEqual(audit[-2:], [("closed", "false", "true"), ("closed", "true", "false")])

    def test_kind_confirmation_does_not_change_selection_history_or_quota(self):
        config = fixtures.configuration()
        fixtures.prepare_selected(self.store, config)
        self.store.commit_snapshot("bank", fixtures.snapshot(fixtures.transaction()))
        self.store.start_attempt("bank")
        self.store.record_failure("bank", "rate_limit")
        before = self.store.status()[0]
        account_id = before["accounts"][0]["id"]
        original_payload = self.rows(db.BudgetTransaction)[0].payload_json
        for kind in sorted(ACCOUNT_KINDS):
            self.now += 10
            value = self.store.confirm_account_kind("owner", account_id, kind, actor="operator:1000")
            self.assertTrue(value["changed"])
            self.assertTrue(value["selected"])
            self.assertEqual(value["kind_confirmed_at"], self.now)
            self.assertEqual(value["kind_confirmed_by"], "operator:1000")
            self.assertEqual(value["kind_confirmation_origin"], "operator")
            again = self.store.confirm_account_kind("owner", account_id, kind, actor="second-operator")
            self.assertFalse(again["changed"])
            self.assertEqual(again["kind_confirmed_by"], "operator:1000")
        after = self.store.status()[0]
        for field in ("last_attempt", "last_success", "next_attempt", "last_error", "failures", "transactions", "valid_until"):
            self.assertEqual(after[field], before[field])
        self.assertEqual(self.rows(db.BudgetTransaction)[0].payload_json, original_payload)
        changes = self.rows(db.BudgetAccountAudit)
        self.assertEqual(len(changes), 1 + len(ACCOUNT_KINDS))
        for row in changes:
            self.assertNotIn("synthetic-hash", row.old_value_json + row.new_value_json)
            self.assertNotIn("12345678901234567890", row.old_value_json + row.new_value_json)
        db.reset_engine_cache()
        _, self.sessions = db.init_db(self.path)
        self.store = BudgetStore(self.sessions, clock=lambda: self.now)
        self.assertEqual(self.store.accounts("owner")[0]["kind"], sorted(ACCOUNT_KINDS)[-1])

    def test_owner_actor_origin_kind_and_boolean_boundaries(self):
        config = fixtures.configuration()
        self.store.configure(config)
        account_id = self.store.accounts("owner")[0]["id"]
        for owner in ("missing", "viewer", "disabled"):
            with self.subTest(owner=owner), self.assertRaises(BudgetStoreError):
                self.store.accounts(owner)
        self.assertEqual(self.store.accounts("other"), [])
        for owner, identity in (("other", account_id), ("owner", "unknown-id")):
            with self.assertRaisesRegex(BudgetStoreError, "Unknown bank account"):
                self.store.set_account_selected(owner, identity, True, actor="operator")
        for actor, origin in ((None, "operator"), ("", "operator"), ("a" * 129, "operator"),
                              ("\x00", "operator"), ("\x7f", "operator"), ("actor", "web")):
            with self.subTest(actor=actor, origin=origin), self.assertRaises(BudgetStoreError):
                self.store.set_account_selected("owner", account_id, True, actor=actor, origin=origin)
        for value in (1, None, "true"):
            with self.subTest(value=value), self.assertRaises(BudgetStoreError):
                self.store.set_account_selected("owner", account_id, value, actor="operator")
        for kind in (None, [], "unknown", "foreign_currency"):
            with self.subTest(kind=kind), self.assertRaises(BudgetStoreError):
                self.store.confirm_account_kind("owner", account_id, kind, actor="operator")
        self.assertEqual(self.rows(db.BudgetAccountAudit), [])
        self.assertEqual(self.store.selected_hashes("unknown", "owner"), set())
        self.assertEqual(self.store.selected_hashes("bank", "other"), set())

    def test_unconfirmed_existing_kind_and_mismatched_parent_fail_closed(self):
        config = fixtures.configuration()
        self.store.configure(config)
        account_id = self.store.accounts("owner")[0]["id"]
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, account_id).kind = "current"
        confirmed = self.store.confirm_account_kind("owner", account_id, "current", actor="operator")
        self.assertTrue(confirmed["changed"])
        with self.sessions.begin() as session:
            session.get(db.BudgetConnection, "bank").owner = "other"
        self.assertEqual(self.store.accounts("owner"), [])
        with self.assertRaisesRegex(BudgetStoreError, "Unknown bank account"):
            self.store.set_account_selected("owner", account_id, False, actor="operator")

    def test_audit_failure_rolls_back_control_mutation(self):
        self.store.configure(fixtures.configuration())
        account_id = self.store.accounts("owner")[0]["id"]
        with mock.patch.object(self.store, "_audit", side_effect=RuntimeError("synthetic audit failure")):
            with self.assertRaises(RuntimeError):
                self.store.set_account_selected("owner", account_id, True, actor="operator")
            with self.assertRaises(RuntimeError):
                self.store.confirm_account_kind("owner", account_id, "credit_card", actor="operator")
        account = self.store.accounts("owner")[0]
        self.assertFalse(account["selected"])
        self.assertEqual(account["kind"], "unknown")
        self.assertEqual(self.rows(db.BudgetAccountAudit), [])

    def test_holder_is_a_named_person_or_joint_and_is_audited(self):
        from hestia.budget.account_holder import load_holders

        joint, anna, jan = ({"kind": "joint", "name": None}, {"kind": "person", "name": "Anna"},
                            {"kind": "person", "name": "Jan"})
        self.store.configure(fixtures.configuration())
        account_id = self.store.accounts("owner")[0]["id"]
        with self.sessions.begin() as session:
            self.assertEqual(load_holders(session, []), {})
        for bad in ("joint", {}, {"kind": "joint"}, {"kind": "joint", "name": "owner"}, {"kind": "person", "name": None},
                    {"kind": "person", "name": ""}, {"kind": "other", "name": "owner"},
                    {"kind": "person", "name": " Anna"}, {"kind": "person", "name": "Anna  B"},
                    {"kind": "person", "name": "A\nB"}, {"kind": "person", "name": "a" * 41}):
            with self.subTest(bad=bad), self.assertRaises(BudgetStoreError):
                self.store.set_account_holder("owner", account_id, bad, actor="operator")
        version = self.store.accounts("owner")[0]["control_version"]
        nfd_saved = self.store.set_account_holder(
            "owner", account_id, {"kind": "person", "name": "Jo\u0301zef"}, actor="operator")
        version += 1
        self.assertEqual((nfd_saved["holder"], nfd_saved["control_version"]),
                         ({"kind": "person", "name": "Józef"}, version))
        for value in (joint, anna, jan):
            saved = self.store.set_account_holder("owner", account_id, value, actor="operator")
            version += 1
            self.assertEqual((saved["holder"], saved["changed"], saved["control_version"]), (value, True, version))
        self.assertFalse(self.store.set_account_holder("owner", account_id, jan, actor="operator")["changed"])
        self.assertIsNone(self.store.set_account_holder("owner", account_id, None, actor="operator")["holder"])
        self.assertFalse(self.store.set_account_holder("owner", account_id, None, actor="operator")["changed"])
        audits = [(json.loads(row.old_value_json), json.loads(row.new_value_json))
                  for row in self.rows(db.BudgetAccountAudit) if row.field == "holder"]
        józef = {"kind": "person", "name": "Józef"}
        self.assertEqual(audits, [(None, józef), (józef, joint), (joint, anna), (anna, jan), (jan, None)])

        # A label doesn't outlive its account, and a corrupt one is reported.
        orphan = "budget_account_holder:00000000-0000-4000-8000-000000000099"
        with self.sessions.begin() as session:
            session.add(db.AppMeta(key=orphan, value='{"kind":"joint","name":null}'))
        self.store.configure(fixtures.configuration())
        for corrupt_meta in (
            '{"kind":"joint"}',
            '{"kind":"joint","kind":"joint","name":null}',
            '{"kind":"person","name":NaN}',
            '{"kind":"person","name":"Jo\\u0301zef"}',
            '{"a":' * 1500 + "1" + "}" * 1500,
        ):
            with self.subTest(corrupt_meta=corrupt_meta), self.sessions.begin() as session:
                self.assertIsNone(session.get(db.AppMeta, orphan))
                session.merge(db.AppMeta(key=f"budget_account_holder:{account_id}", value=corrupt_meta))
                session.flush()
                with self.assertRaises(ValueError):
                    load_holders(session, [account_id])

    def test_credit_limit_lifecycle_validation_zero_amount_audit_and_cli_omission(self):
        from hestia.budget.store import load_credit_limits, parse_credit_limit, prune_orphan_credit_limits

        self.store.configure(fixtures.configuration())
        account_id = self.store.accounts("owner")[0]["id"]
        self.assertEqual(load_credit_limits(None, ()), {})
        # Setting or clearing requires a confirmed credit_card account (savings / unconfirmed rejected).
        with self.assertRaises(BudgetStoreError):
            self.store.set_account_credit_limit("owner", account_id, {"amount": "10000", "currency": "PLN"}, actor="operator")
        with self.assertRaises(BudgetStoreError):
            self.store.set_account_credit_limit("owner", account_id, None, actor="operator")
        self.store.confirm_account_kind("owner", account_id, "savings", actor="operator")
        with self.assertRaises(BudgetStoreError):
            self.store.set_account_credit_limit("owner", account_id, None, actor="operator")
        self.store.confirm_account_kind("owner", account_id, "credit_card", actor="operator")

        for bad in (
            None,
            "10000",
            {},
            {"amount": "10000"},
            {"currency": "PLN"},
            {"amount": "10000", "currency": "pln"},
            {"amount": "10000", "currency": "PL"},
            {"amount": "", "currency": "PLN"},
            {"amount": "0", "currency": "PLN"},
            {"amount": "0.00", "currency": "PLN"},
            {"amount": "-10", "currency": "PLN"},
            {"amount": "+10", "currency": "PLN"},
            {"amount": "10000000.01", "currency": "PLN"},
            {"amount": "1e5", "currency": "PLN"},
            {"amount": 10000, "currency": "PLN"},
            {"amount": True, "currency": "PLN"},
            {"amount": "1" * 81, "currency": "PLN"},
        ):
            with self.subTest(bad=bad), self.assertRaises(BudgetStoreError):
                parse_credit_limit(bad)

        created = self.store.set_account_credit_limit(
            "owner", account_id, {"amount": "10000.00", "currency": "PLN"}, actor="operator",
        )
        self.assertEqual(created["credit_limit"], {"amount": "10000", "currency": "PLN"})
        self.assertTrue(created["changed"])
        self.assertNotIn("credit_limit", self.store.accounts("owner")[0])

        repeated = self.store.set_account_credit_limit(
            "owner", account_id, {"amount": "10000", "currency": "PLN"}, actor="operator",
        )
        self.assertFalse(repeated["changed"])

        updated = self.store.set_account_credit_limit(
            "owner", account_id, {"amount": "12500.50", "currency": "EUR"}, actor="operator",
        )
        self.assertTrue(updated["changed"])
        self.assertEqual(updated["credit_limit"], {"amount": "12500.5", "currency": "EUR"})

        cleared = self.store.set_account_credit_limit("owner", account_id, None, actor="operator")
        self.assertTrue(cleared["changed"])
        self.assertIsNone(cleared["credit_limit"])
        self.assertFalse(self.store.set_account_credit_limit("owner", account_id, None, actor="operator")["changed"])

        # Switching a confirmed credit card with a limit to savings removes its AppMeta limit.
        self.store.set_account_credit_limit("owner", account_id, {"amount": "5000", "currency": "PLN"}, actor="operator")
        self.store.confirm_account_kind("owner", account_id, "savings", actor="operator")
        with self.sessions.begin() as session:
            self.assertEqual(load_credit_limits(session, [account_id]), {})
        self.store.confirm_account_kind("owner", account_id, "credit_card", actor="operator")

        # Orphan credit limit entries for deleted valid UUID accounts are cleaned up on configure/prune,
        # without touching wildcard-like hyphens, non-UUID custom suffixes, empty suffixes, or active accounts.
        deleted_uuid = "00000000-0000-4000-8000-000000000099"
        deleted_key = f"budget_account_credit_limit:{deleted_uuid}"
        hyphen_key = f"budget-account-credit-limit:{deleted_uuid}"
        custom_hyphen_key = "budget-account-credit-limit:custom"
        non_uuid_key = "budget_account_credit_limit:custom"
        empty_suffix_key = "budget_account_credit_limit:"
        with self.sessions.begin() as session:
            session.add_all([
                db.AppMeta(key=deleted_key, value='{"amount":"100","currency":"PLN"}'),
                db.AppMeta(key=hyphen_key, value='{"amount":"100","currency":"PLN"}'),
                db.AppMeta(key=custom_hyphen_key, value="unrelated"),
                db.AppMeta(key=non_uuid_key, value="unrelated"),
                db.AppMeta(key=empty_suffix_key, value="unrelated"),
                db.AppMeta(key=f"budget_account_credit_limit:{account_id}", value='{"amount":"100","currency":"PLN"}'),
            ])
        self.store.configure(fixtures.configuration())
        with self.sessions.begin() as session:
            self.assertIsNone(session.get(db.AppMeta, deleted_key))
            for preserved in (hyphen_key, custom_hyphen_key, non_uuid_key, empty_suffix_key,
                              f"budget_account_credit_limit:{account_id}"):
                self.assertIsNotNone(session.get(db.AppMeta, preserved))
            self.assertEqual(prune_orphan_credit_limits(session), 0)

        # Observed balance currencies restrict set_account_credit_limit inside the write transaction;
        # clearing stays allowed, and multi-currency cards accept any observed currency.
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, account_id).balances_json = json.dumps([
                {"name": "Available", "balance_type": "ITAV", "balance_amount": {"amount": "900", "currency": "PLN"},
                 "reference_date": "2026-11-22"},
            ])
        with self.assertRaises(BudgetStoreError):
            self.store.set_account_credit_limit(
                "owner", account_id, {"amount": "1000", "currency": "EUR"}, actor="operator",
            )
        pln_ok = self.store.set_account_credit_limit(
            "owner", account_id, {"amount": "1000", "currency": "PLN"}, actor="operator",
        )
        self.assertEqual(pln_ok["credit_limit"], {"amount": "1000", "currency": "PLN"})
        self.assertIsNone(self.store.set_account_credit_limit("owner", account_id, None, actor="operator")["credit_limit"])
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, account_id).balances_json = json.dumps([
                {"name": "PLN", "balance_type": "ITAV", "balance_amount": {"amount": "900", "currency": "PLN"},
                 "reference_date": "2026-11-22"},
                {"name": "EUR", "balance_type": "ITAV", "balance_amount": {"amount": "200", "currency": "EUR"},
                 "reference_date": "2026-11-22"},
            ])
        self.assertEqual(
            self.store.set_account_credit_limit(
                "owner", account_id, {"amount": "1000", "currency": "EUR"}, actor="operator",
            )["credit_limit"],
            {"amount": "1000", "currency": "EUR"},
        )
        with self.assertRaises(BudgetStoreError):
            self.store.set_account_credit_limit(
                "owner", account_id, {"amount": "1000", "currency": "USD"}, actor="operator",
            )
        self.assertIsNone(self.store.set_account_credit_limit("owner", account_id, None, actor="operator")["credit_limit"])

        # ITAV currencies alone govern validation when ITAV balances exist (ITBD in EUR cannot unlock EUR limit).
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, account_id).balances_json = json.dumps([
                {"name": "Available", "balance_type": "ITAV", "balance_amount": {"amount": "900", "currency": "PLN"},
                 "reference_date": "2026-11-22"},
                {"name": "Booked", "balance_type": "ITBD", "balance_amount": {"amount": "5000", "currency": "EUR"},
                 "reference_date": "2026-11-22"},
            ])
        with self.assertRaises(BudgetStoreError):
            self.store.set_account_credit_limit(
                "owner", account_id, {"amount": "1000", "currency": "EUR"}, actor="operator",
            )
        self.assertEqual(
            self.store.set_account_credit_limit(
                "owner", account_id, {"amount": "1000", "currency": "PLN"}, actor="operator",
            )["credit_limit"],
            {"amount": "1000", "currency": "PLN"},
        )
        self.assertIsNone(self.store.set_account_credit_limit("owner", account_id, None, actor="operator")["credit_limit"])

        # Without ITAV balances, validation falls back to any observed balance currency.
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, account_id).balances_json = json.dumps([
                {"name": "Booked", "balance_type": "ITBD", "balance_amount": {"amount": "5000", "currency": "EUR"},
                 "reference_date": "2026-11-22"},
            ])
        with self.assertRaises(BudgetStoreError):
            self.store.set_account_credit_limit(
                "owner", account_id, {"amount": "1000", "currency": "PLN"}, actor="operator",
            )
        self.assertEqual(
            self.store.set_account_credit_limit(
                "owner", account_id, {"amount": "1000", "currency": "EUR"}, actor="operator",
            )["credit_limit"],
            {"amount": "1000", "currency": "EUR"},
        )
        self.assertIsNone(self.store.set_account_credit_limit("owner", account_id, None, actor="operator")["credit_limit"])

        audits = [row for row in self.rows(db.BudgetAccountAudit) if row.field == "credit_limit"]
        self.assertEqual(len(audits), 12)
        for row in audits:
            self.assertNotIn("10000", row.old_value_json + row.new_value_json)
            self.assertNotIn("12500", row.old_value_json + row.new_value_json)
            self.assertNotIn("5000", row.old_value_json + row.new_value_json)
            self.assertEqual(set(json.loads(row.old_value_json)), {"configured"})
            self.assertEqual(set(json.loads(row.new_value_json)), {"configured"})

        # Corrupted AppMeta value fails closed.
        key = f"budget_account_credit_limit:{account_id}"
        for raw_bad in ("{bad", json.dumps({"amount": "100"}), json.dumps({"amount": "0", "currency": "PLN"})):
            with self.sessions.begin() as session:
                row = session.get(db.AppMeta, key)
                if row is None:
                    session.add(db.AppMeta(key=key, value=raw_bad))
                else:
                    row.value = raw_bad
            with self.assertRaises(BudgetStoreError):
                with self.sessions.begin() as session:
                    load_credit_limits(session, [account_id])


if __name__ == "__main__":
    unittest.main()
