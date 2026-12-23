"""Mortgage reference picker, save, and forecast over real HTTP and SQLite."""
import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import unittest
from unittest import mock

from aiohttp import web as aio_web
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from hestia import api_contract, db
from hestia.budget import analytics_api, analytics_views
from hestia.budget.analytics_core import AnalyticsError, counterparty_key_id
from hestia.budget.loan_references import keyed_reference_hash
from tests import test_budget_analytics_api as fixture

_CONTRACT_HEADER = "X-Hestia-Contract-Version"
_CANDIDATES = "mortgage-reference-candidates"
_LOAN = "TESTLOAN4101"
_POLICY = "TESTPOLICY4102"
_FOREIGN = "TESTFOREIGN4103"
_NOW = datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp()


_RULE_KEY = b"synthetic-only-32-byte-rule-key-value"
_KEY_ID = counterparty_key_id(_RULE_KEY)


def _legacy(token):
    return {"hash": sha256(token.encode()).hexdigest(), "last4": token[-4:]}


def _reference(token, owner="alice"):
    legacy = _legacy(token)["hash"]
    return {"hash": keyed_reference_hash(legacy, owner=owner, secret=_RULE_KEY), "last4": token[-4:]}


def _schedule(**changes):
    return {
        "label": "Synthetic home loan and insurance", "amount": "100", "currency": "PLN", "due_day": 5,
        "start_date": "2026-01-01", "remind_days_before": 5, "destination_kind": "owner_inbox",
        "enabled": True, "expected_version": 0, **changes,
    }


class MortgageReferencesAPITests(unittest.IsolatedAsyncioTestCase):
    rows = fixture.BudgetAnalyticsAPITests.rows
    token = fixture.BudgetAnalyticsAPITests.token
    headers = fixture.BudgetAnalyticsAPITests.headers
    assert_private_headers = fixture.BudgetAnalyticsAPITests.assert_private_headers
    get = fixture.BudgetAnalyticsAPITests.get
    post = fixture.BudgetAnalyticsAPITests.post

    async def asyncSetUp(self):
        await fixture.BudgetAnalyticsAPITests.asyncSetUp(self)

    def _headers(self, version="0.64.0", *, user="alice", origin=False):
        headers = self.headers(user, origin=origin)
        if version is not None:
            headers[_CONTRACT_HEADER] = version
        return headers

    def _recurring(self, account_id, key, label, amounts):
        with self.sessions.begin() as session:
            for month, amount in zip((8, 9, 10), amounts, strict=True):
                entry_reference = f"synthetic-{key}-{month}"
                entry = fixture.transaction(
                    entry_reference, amount=amount, booking_date=f"2026-{month:02d}-05",
                    remittance_information=[label],
                )
                session.add(db.BudgetTransaction(account_id=account_id, entry_reference=entry_reference,
                            payload_json=json.dumps(entry), observed_at=_NOW, source="api", uncertain=False))

    async def _success(self, response):
        self.assertEqual(response.status, 200, await response.text())
        self.assert_private_headers(response)
        return await response.json()

    async def _save(self, body, version="0.64.0"):
        response = await self.post("mortgage-save", body, headers=self._headers(version, origin=True))
        result = await self._success(response)
        api_contract.BudgetAnalyticsMortgageScheduleResult.model_validate(result)
        return result["schedule"]

    async def test_picker_requires_contract_and_returns_masked_owner_candidates(self):
        self._recurring(self.alice_id, "loan", f"RATA KREDYTU NR {_LOAN}", ("100", "99.5", "100.5"))
        self._recurring(self.alice_id, "loan-alias", f"KREDYT NR {_LOAN}", ("4", "4", "4"))
        self._recurring(self.alice_id, "insurance", f"Ubezpieczenie polisy nr {_POLICY}", ("7", "7", "7"))
        self._recurring(self.alice_id, "utility", "Synthetic monthly utilities", ("3", "3", "3"))
        self._recurring(self.bob_id, "foreign", f"RATA KREDYTU NR {_FOREIGN}", ("17", "17", "17"))
        for version in (None, "0.62.0", "0.63.0", "0.999.0", "0.064.0"):
            with self.subTest(version=version):
                response = await self.get(_CANDIDATES, headers=self._headers(version))
                self.assertEqual(response.status, 400)
                self.assertEqual((await response.json())["error"], "budget_analytics_contract_version_invalid")
                self.assert_private_headers(response)

        for user, expected in (("viewer", 403), ("disabled", 401)):
            response = await self.get(_CANDIDATES, headers=self._headers(user=user))
            self.assertEqual(response.status, expected)
        self.assertEqual((await self.get(_CANDIDATES, headers={_CONTRACT_HEADER: "0.64.0"})).status, 401)

        for user, tokens in (("alice", (_LOAN, _POLICY)), ("bob", (_FOREIGN,))):
            with self.subTest(user=user):
                body = await self._success(await self.get(_CANDIDATES, headers=self._headers(user=user)))
                api_contract.BudgetAnalyticsMortgageReferenceCandidates.model_validate(body)
                candidates = body["candidates"]
                self.assertCountEqual(
                    [{key: item[key] for key in ("hash", "last4")} for item in candidates],
                    [_reference(token, owner=user) for token in tokens],
                )
                for token in tokens:
                    self.assertNotIn(_legacy(token)["hash"], json.dumps(body))
                for item in candidates:
                    self.assertIn(item["last4"], item["label"])
                for token in (_LOAN, _POLICY, _FOREIGN):
                    self.assertNotIn(token, json.dumps(body))
                self.assertNotIn("utilities", json.dumps(body))
        with self.sessions.begin() as session:
            for row in session.scalars(select(db.BudgetTransaction).where(
                    db.BudgetTransaction.payload_json.contains(_LOAN))):
                payload = json.loads(row.payload_json)
                payload["booking_date"] = payload["booking_date"].replace("2026-", "2025-")
                row.payload_json = json.dumps(payload)
        with mock.patch.object(analytics_views, "MAX_RECURRING_HINTS", 1):
            capped = await self._success(await self.get(_CANDIDATES, headers=self._headers()))
        self.assertEqual([item["last4"] for item in capped["candidates"]], [_POLICY[-4:]])

    async def test_versioned_writes_preserve_links_and_clear_only_when_requested(self):
        references = [_reference(_LOAN), _reference(_POLICY)]
        created = await self._save(_schedule(match_references=references))
        schedule_id = created["id"]
        self.assertEqual((created["version"], created["changed"]), (1, True))
        self.assertCountEqual(created["match_references"], references)

        newest = await self._success(await self.get("mortgages", headers=self._headers()))
        api_contract.BudgetAnalyticsMortgages.model_validate(newest)
        self.assertIs(newest["match_references_supported"], True)
        self.assertCountEqual(newest["schedules"][0]["match_references"], references)
        for version in ("0.62.0", "0.63.0", None):
            old = await self._success(await self.get("mortgages", headers=self._headers(version)))
            self.assertNotIn("match_references_supported", old)
            self.assertNotIn("match_references", old["schedules"][0])

        no_op = await self._save(_schedule(
            schedule_id=schedule_id, expected_version=1, match_references=references[::-1],
        ))
        self.assertEqual((no_op["version"], no_op["changed"]), (1, False))

        other = {"schedule_id": schedule_id, "label": "Edited synthetic loan", "expected_version": 1}
        old = await self._save(_schedule(**other), version="0.62.0")
        self.assertEqual((old["version"], old["changed"]), (2, True))
        self.assertNotIn("match_references", old)
        other["expected_version"] = 2
        unversioned = await self._save(_schedule(**other), version=None)
        self.assertEqual((unversioned["version"], unversioned["changed"]), (2, False))
        self.assertNotIn("match_references", unversioned)
        preserved = await self._save(_schedule(**other))
        self.assertCountEqual(preserved["match_references"], references)

        replaced = await self._save(_schedule(**other, match_references=references[:1]))
        self.assertEqual((replaced["version"], replaced["changed"]), (3, True))
        self.assertEqual(replaced["match_references"], references[:1])
        other["expected_version"] = 3
        cleared = await self._save(_schedule(**other, match_references=[]))
        self.assertEqual((cleared["version"], cleared["changed"], cleared["match_references"]), (4, True, []))
        self.assertEqual(len(self.rows(db.BudgetAnalyticsAudit)), 4)

    async def test_version_and_validation_reject_invalid_link_writes(self):
        reference = _reference(_LOAN)
        for version in (None, "0.62.0", "0.63.0"):
            response = await self.post("mortgage-save", _schedule(match_references=[reference]),
                                       headers=self._headers(version, origin=True))
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())["error"], "budget_analytics_invalid_request")
        for malformed in ([_LOAN], [{**reference, "raw": _LOAN}], [{"hash": _LOAN, "last4": "4101"}],
                          [{**reference, "last4": _LOAN}]):
            with self.subTest(malformed=malformed):
                response = await self.post("mortgage-save", _schedule(match_references=malformed),
                                           headers=self._headers(origin=True))
                self.assertEqual(response.status, 400)
                self.assertEqual((await response.json())["error"], "budget_invalid_request")

        duplicates = [reference, {**reference, "last4": "DEMO"}]
        response = await self.post("mortgage-save", _schedule(match_references=duplicates),
                                   headers=self._headers(origin=True))
        self.assertEqual(response.status, 400)
        self.assertEqual((await response.json())["error"], "budget_analytics_invalid_request")
        store = analytics_views.BudgetAnalyticsViews(self.sessions, cursor_secret=b"synthetic-test")
        with self.assertRaises(AnalyticsError):
            store.save_mortgage_schedule("alice", **_schedule(match_references=[{"raw": _LOAN}]))
        self.assertEqual(self.rows(db.BudgetMortgageSchedule), [])
        self.assertEqual(self.rows(db.BudgetAnalyticsAudit), [])

    async def test_forecast_keeps_schedule_and_gates_linked_audit_fields(self):
        self._recurring(self.alice_id, "loan", f"RATA KREDYTU NR {_LOAN}", ("100", "100.5", "99.5"))
        self._recurring(self.alice_id, "insurance", f"Ubezpieczenie nr {_POLICY}", ("7", "7", "7"))
        created = await self._save(_schedule(match_references=[_reference(_LOAN), _reference(_POLICY)]))

        with mock.patch.object(analytics_views.BudgetAnalyticsViews, "_now", return_value=_NOW):
            for version in ("0.65.0", "0.64.0", "0.63.0", "0.62.0", None):
                with self.subTest(version=version):
                    result = await self._success(await self.get(
                        "forecast", params={"months": "1"}, headers=self._headers(version),
                    ))
                    api_contract.BudgetAnalyticsForecast.model_validate(result)
                    items = result["months"][0]["items"]
                    self.assertEqual([(row["schedule_id"], row["source"], row["amount"]) for row in items],
                                     [(created["id"], "mortgage", "100")])
                    audits = result["deduplications"]
                    self.assertEqual(len(audits), 2)
                    self.assertEqual({row["matched_due_date"] for row in audits}, {"2026-10-05"})
                    if version in ("0.64.0", "0.65.0"):
                        self.assertEqual({row["match_type"] for row in audits}, {"linked"})
                        self.assertEqual({row["amount_delta"] for row in audits}, {"-0.5", "-93"})
                    else:
                        for row in audits:
                            self.assertNotIn("match_type", row)
                            self.assertNotIn("amount_delta", row)
                    for token in (_LOAN, _POLICY):
                        self.assertNotIn(token, json.dumps(result))

    async def test_forecast_pair_keeps_component_amounts_and_supplies_sum_delta_to_inferred_audits(self):
        self._recurring(self.alice_id, "loan", f"RATA KREDYTU NR {_LOAN}", ("79.5", "80", "81"))
        self._recurring(self.alice_id, "insurance", f"SKŁADKA BEZP KREDYT {_POLICY}", ("20.25",) * 3)
        created = await self._save(_schedule())

        with mock.patch.object(analytics_views.BudgetAnalyticsViews, "_now", return_value=_NOW):
            for version in ("0.63.0", "0.64.0", "0.76.0", "0.77.0", "0.78.0"):
                with self.subTest(version=version):
                    result = await self._success(await self.get(
                        "forecast", params={"months": "1"}, headers=self._headers(version),
                    ))
                    api_contract.BudgetAnalyticsForecast.model_validate(result)
                    audits = result["deduplications"]
                    self.assertCountEqual([(audit["schedule_id"], audit["amount"]) for audit in audits],
                                          [(created["id"], "81"), (created["id"], "20.25")])
                    self.assertEqual(result["totals"][0]["total"], "100")
                    for audit in audits:
                        if version == "0.63.0":
                            self.assertNotIn("match_type", audit)
                            self.assertNotIn("amount_delta", audit)
                        else:
                            self.assertEqual((audit["match_type"], audit["amount_delta"]), ("inferred", "1.25"))
                        self.assertEqual("reason" in audit, version == "0.78.0")

    async def test_linked_bank_evidence_marks_schedules_paid_across_mortgages_forecast_inbox_and_household(self):
        from hestia.budget import household_views

        evaluated_now = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc).timestamp()
        with self.sessions.begin() as session:
            for month in (9, 10, 11):
                entry_reference = f"synthetic-linked-{month}"
                entry = fixture.transaction(
                    entry_reference, amount="100.5", booking_date=f"2026-{month:02d}-05",
                    remittance_information=[f"RATA KREDYTU NR {_LOAN}"],
                )
                session.add(db.BudgetTransaction(
                    account_id=self.alice_id, entry_reference=entry_reference,
                    payload_json=json.dumps(entry), observed_at=evaluated_now, source="api", uncertain=False,
                ))
                inferred_ref = f"synthetic-inferred-{month}"
                inferred_entry = fixture.transaction(
                    inferred_ref, amount="200", booking_date=f"2026-{month:02d}-05",
                    remittance_information=["RATA KREDYTU HIPOTECZNEGO"],
                )
                session.add(db.BudgetTransaction(
                    account_id=self.alice_id, entry_reference=inferred_ref,
                    payload_json=json.dumps(inferred_entry), observed_at=evaluated_now, source="api", uncertain=False,
                ))

        linked = await self._save(_schedule(
            label="Synthetic linked mortgage", start_date="2026-09-01", due_day=5, amount="100",
            match_references=[_reference(_LOAN)],
        ))
        unlinked = await self._save(_schedule(
            label="Synthetic unlinked mortgage", start_date="2026-11-01", due_day=5, amount="200",
        ))

        with mock.patch.object(analytics_views.BudgetAnalyticsViews, "_now", return_value=evaluated_now):
            current = await self._success(await self.get("mortgages", headers=self._headers("0.88.0")))
            api_contract.BudgetAnalyticsMortgages.model_validate(current)
            by_id = {row["id"]: row for row in current["schedules"]}
            self.assertEqual(by_id[linked["id"]]["paid_months"], [])
            self.assertEqual(by_id[linked["id"]]["auto_paid_months"], ["2026-09", "2026-10", "2026-11"])
            self.assertEqual(by_id[unlinked["id"]]["auto_paid_months"], [])
            reminders = {row["schedule_id"]: row for row in current["reminders"]}
            self.assertEqual((reminders[linked["id"]]["due_date"], reminders[linked["id"]]["status"]),
                             ("2026-12-05", "upcoming"))
            self.assertEqual((reminders[unlinked["id"]]["due_date"], reminders[unlinked["id"]]["status"]),
                             ("2026-11-05", "overdue"))

            # Pre-0.88.0 responses omit auto_paid_months while keeping reminders accurate.
            for legacy_version in ("0.87.0", "0.64.0", None):
                legacy = await self._success(await self.get("mortgages", headers=self._headers(legacy_version)))
                api_contract.BudgetAnalyticsMortgages.model_validate(legacy)
                for row in legacy["schedules"]:
                    self.assertNotIn("auto_paid_months", row)
                legacy_reminders = {row["schedule_id"]: row for row in legacy["reminders"]}
                self.assertEqual(legacy_reminders[linked["id"]]["status"], "upcoming")

            # Forecast omits the auto-paid schedule for 2026-11 while keeping the inferred-only schedule past_due.
            projected = await self._success(await self.get(
                "forecast", params={"months": "2"}, headers=self._headers("0.88.0"),
            ))
            api_contract.BudgetAnalyticsForecast.model_validate(projected)
            self.assertEqual(projected["summary"]["overdue_mortgage_schedule_count"], 0)
            self.assertEqual(
                [(item["schedule_id"], item["past_due"]) for item in projected["months"][0]["items"]],
                [(unlinked["id"], True)],
            )
            self.assertCountEqual(
                [item["schedule_id"] for item in projected["months"][1]["items"]],
                [linked["id"], unlinked["id"]],
            )

            # Inbox only alerts on the unlinked overdue schedule; inbox-mark exercises uncached reminder evaluation.
            inbox = await self._success(await self.get("inbox", headers=self._headers("0.88.0")))
            mortgage_alerts = [item for item in inbox["items"] if item["kind"] == "mortgage_due"]
            self.assertEqual([item["ref"]["schedule_id"] for item in mortgage_alerts], [unlinked["id"]])
            mark_resp = await self.post("inbox-mark", {
                "items": [{k: mortgage_alerts[0][k] for k in ("kind", "subject_id", "milestone")}],
                "read": True,
                "expected_reads_version": inbox["reads_version"],
            }, headers=self._headers("0.88.0", origin=True))
            self.assertEqual((await self._success(mark_resp))["inbox"]["changed_count"], 1)

            # Household read-only mortgages view includes auto-paid months in paid_months and non-overdue reminder.
            reader = household_views.HouseholdReader(self.sessions, cursor_secret=b"synthetic-household-secret")
            with self.sessions() as session:
                book = reader._book(session, "alice", "a" * 64)
                hh_mortgages = reader._mortgages(session, "alice", book, "a" * 64)
            api_contract.BudgetHouseholdMortgages.model_validate(hh_mortgages)
            hh_by_amount = {row["amount"]: row for row in hh_mortgages["schedules"]}
            self.assertEqual(hh_by_amount["100"]["paid_months"], ["2026-09", "2026-10", "2026-11"])
            self.assertEqual(hh_by_amount["200"]["paid_months"], [])

            # Manual mark and unmark still work for months without evidence (and alongside evidence).
            marked = await self._success(await self.post("mortgage-payment-set", {
                "schedule_id": linked["id"], "month": "2026-12", "paid": True, "expected_version": linked["version"],
            }, headers=self._headers("0.88.0", origin=True)))
            self.assertEqual(marked["payment"]["paid_months"], ["2026-12"])
            after_mark = await self._success(await self.get("mortgages", headers=self._headers("0.88.0")))
            linked_after = next(row for row in after_mark["schedules"] if row["id"] == linked["id"])
            self.assertEqual(linked_after["paid_months"], ["2026-12"])
            self.assertEqual(linked_after["auto_paid_months"], ["2026-09", "2026-10", "2026-11"])
            linked_rem = next(row for row in after_mark["reminders"] if row["schedule_id"] == linked["id"])
            self.assertEqual(linked_rem["due_date"], "2027-01-05")

            unmarked = await self._success(await self.post("mortgage-payment-set", {
                "schedule_id": linked["id"], "month": "2026-12", "paid": False,
                "expected_version": marked["payment"]["version"],
            }, headers=self._headers("0.88.0", origin=True)))
            self.assertEqual(unmarked["payment"]["paid_months"], [])

        # When the account is stale (>7 days since last observation), evidence does not auto-mark paid.
        stale_now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc).timestamp()
        with self.sessions.begin() as session:
            for comp in session.scalars(select(db.BudgetComponent).where(
                db.BudgetComponent.account_id == self.alice_id
            )):
                comp.last_success = None
            for tx in session.scalars(select(db.BudgetTransaction).where(
                db.BudgetTransaction.account_id == self.alice_id
            )):
                tx.observed_at = evaluated_now
        analytics_views.clear_projection_cache()
        with mock.patch.object(analytics_views.BudgetAnalyticsViews, "_now", return_value=stale_now):
            stale_mortgages = await self._success(await self.get("mortgages", headers=self._headers("0.88.0")))
            stale_linked = next(row for row in stale_mortgages["schedules"] if row["id"] == linked["id"])
            self.assertEqual(stale_linked["auto_paid_months"], [])
            stale_rem = next(row for row in stale_mortgages["reminders"] if row["schedule_id"] == linked["id"])
            self.assertEqual((stale_rem["due_date"], stale_rem["status"]), ("2026-09-05", "overdue"))


class MortgageReferenceKeyTests(unittest.IsolatedAsyncioTestCase):
    """Owner-keyed reference HMACs (#373): key gating, legacy conversion and rotated keys."""
    _api = MortgageReferencesAPITests
    rows, get, post, assert_private_headers = _api.rows, _api.get, _api.post, _api.assert_private_headers
    token, headers = _api.token, _api.headers
    asyncSetUp, _headers, _recurring, _success, _save = (
        _api.asyncSetUp, _api._headers, _api._recurring, _api._success, _api._save)

    def _insert(self, schedule_id, references, key_id, *, owner="alice"):
        with self.sessions.begin() as session:
            session.add(db.BudgetMortgageSchedule(
                id=schedule_id, owner=owner, label="Synthetic home loan and insurance", amount="100", currency="PLN",
                due_day=5, start_date="2026-01-01", remind_days_before=5, destination_kind="owner_inbox",
                enabled=True, version=1, created_at=1.0, updated_at=1.0, match_references=references,
                match_references_key_id=key_id))

    def _stored(self, schedule_id):
        with self.sessions() as session:
            row = session.get(db.BudgetMortgageSchedule, schedule_id)
            return row.match_references, row.match_references_key_id, row.version

    def _without_rule_key(self):
        patch = mock.patch.dict(os.environ, {"HESTIA_BUDGET_RULE_KEY_FILE": ""})
        patch.start()
        self.addCleanup(patch.stop)

    async def _linked_forecast(self):
        with mock.patch.object(analytics_views.BudgetAnalyticsViews, "_now", return_value=_NOW):
            result = await self._success(await self.get(
                "forecast", params={"months": "1"}, headers=self._headers("0.78.0")))
        api_contract.BudgetAnalyticsForecast.model_validate(result)
        return result

    async def _schedule_references(self):
        body = await self._success(await self.get("mortgages", headers=self._headers()))
        return {row["id"]: row["match_references"] for row in body["schedules"]}

    async def test_saved_references_store_the_current_key_id_and_clearing_resets_it(self):
        created = await self._save(_schedule(match_references=[_reference(_LOAN)]))
        self.assertEqual(self._stored(created["id"]), ([_reference(_LOAN)], _KEY_ID, 1))
        cleared = await self._save(_schedule(schedule_id=created["id"], expected_version=1, match_references=[]))
        self.assertEqual(cleared["match_references"], [])
        self.assertEqual(self._stored(created["id"]), (None, None, 2))

    async def test_legacy_rows_read_keyed_link_end_to_end_and_convert_once(self):
        self._recurring(self.alice_id, "loan", f"RATA KREDYTU NR {_LOAN}", ("100", "100.5", "99.5"))
        legacy = sorted([_legacy(_LOAN), _legacy(_POLICY)], key=lambda item: item["hash"])
        self._insert("legacy", legacy, None)
        self._insert("empty", None, None)
        keyed = sorted([_reference(_LOAN), _reference(_POLICY)], key=lambda item: item["hash"])

        self.assertEqual(await self._schedule_references(), {"legacy": keyed, "empty": []})
        before = await self._linked_forecast()
        self.assertEqual([(row["schedule_id"], row["match_type"]) for row in before["deduplications"]],
                         [("legacy", "linked")])

        self.assertEqual(analytics_api.convert_mortgage_references(self.path), 1)
        self.assertEqual(self._stored("legacy"), (keyed, _KEY_ID, 1))
        self.assertEqual(self._stored("empty"), (None, None, 1))
        self.assertEqual(analytics_api.convert_mortgage_references(self.path), 0)
        self.assertEqual(self._stored("legacy"), (keyed, _KEY_ID, 1))
        self.assertEqual(self.rows(db.BudgetAnalyticsAudit), [])
        self.assertEqual(await self._schedule_references(), {"legacy": keyed, "empty": []})
        self.assertEqual(await self._linked_forecast(), before)

        no_op = await self._save(_schedule(schedule_id="legacy", expected_version=1, match_references=keyed[::-1]))
        self.assertEqual((no_op["version"], no_op["changed"]), (1, False))

    async def test_a_save_with_references_converts_a_legacy_row_it_replaces(self):
        self._insert("legacy", [_legacy(_LOAN)], None)
        saved = await self._save(_schedule(schedule_id="legacy", expected_version=1,
                                           match_references=[_reference(_LOAN)]))
        self.assertEqual((saved["version"], saved["changed"], saved["match_references"]),
                         (2, True, [_reference(_LOAN)]))
        self.assertEqual(self._stored("legacy"), ([_reference(_LOAN)], _KEY_ID, 2))

    async def test_rotated_key_rows_stay_untouched_and_match_nothing(self):
        self._recurring(self.alice_id, "loan", f"RATA KREDYTU NR {_LOAN}", ("100", "100.5", "99.5"))
        rotated = [_reference(_LOAN)]
        self._insert("rotated", rotated, "0" * 16)
        self.assertEqual(await self._schedule_references(), {"rotated": []})
        self.assertEqual(analytics_api.convert_mortgage_references(self.path), 0)
        self.assertEqual(self._stored("rotated"), (rotated, "0" * 16, 1))
        result = await self._linked_forecast()
        self.assertNotIn("linked", [row.get("match_type") for row in result["deduplications"]])

        kept = await self._save(_schedule(schedule_id="rotated", expected_version=1, label="Edited synthetic loan"))
        self.assertEqual((kept["version"], kept["match_references"]), (2, []))
        self.assertEqual(self._stored("rotated"), (rotated, "0" * 16, 2))

    async def test_without_the_rule_key_reads_hide_references_and_writes_with_references_fail(self):
        self._recurring(self.alice_id, "loan", f"RATA KREDYTU NR {_LOAN}", ("100", "100.5", "99.5"))
        self._insert("legacy", [_legacy(_LOAN)], None)
        self._without_rule_key()

        response = await self.get(_CANDIDATES, headers=self._headers())
        self.assertEqual(response.status, 400)
        self.assertEqual((await response.json())["error"], "budget_analytics_rule_key_unavailable")
        mortgages = await self._success(await self.get("mortgages", headers=self._headers()))
        api_contract.BudgetAnalyticsMortgages.model_validate(mortgages)
        self.assertNotIn("match_references_supported", mortgages)
        self.assertNotIn("match_references", mortgages["schedules"][0])
        result = await self._linked_forecast()
        self.assertNotIn("linked", [row.get("match_type") for row in result["deduplications"]])
        for row in (*result["deduplications"], *result["months"][0]["items"]):
            self.assertNotIn("match_references", row)

        response = await self.post("mortgage-save", _schedule(match_references=[_reference(_LOAN)]),
                                   headers=self._headers(origin=True))
        self.assertEqual(response.status, 400)
        self.assertEqual((await response.json())["error"], "budget_analytics_rule_key_unavailable")
        cleared = await self._save(_schedule(schedule_id="legacy", expected_version=1, match_references=[]))
        self.assertEqual((cleared["version"], cleared["match_references"]), (2, []))
        self.assertEqual(analytics_api.convert_mortgage_references(self.path), 0)
        self.assertEqual(self._stored("legacy"), (None, None, 2))

    async def test_corrupt_or_empty_legacy_references_stay_untouched_and_match_nothing(self):
        self._recurring(self.alice_id, "loan", f"RATA KREDYTU NR {_LOAN}", ("100", "100.5", "99.5"))
        corrupt = {"empty": [], "text": "not-a-list", "object": _legacy(_LOAN),
                   "bad-hash": [{"hash": _LOAN, "last4": "4101"}], "missing-last4": [{"hash": _legacy(_LOAN)["hash"]}]}
        for schedule_id, value in corrupt.items():
            self._insert(schedule_id, value, None)
        self._insert("valid", [_legacy(_LOAN)], None)

        self.assertEqual(await self._schedule_references(),
                         {**{schedule_id: [] for schedule_id in corrupt}, "valid": [_reference(_LOAN)]})
        self.assertEqual(analytics_api.convert_mortgage_references(self.path), 1)
        for schedule_id, value in corrupt.items():
            with self.subTest(schedule_id=schedule_id):
                self.assertEqual(self._stored(schedule_id), (value, None, 1))
        self.assertEqual(self._stored("valid"), ([_reference(_LOAN)], _KEY_ID, 1))
        self.assertEqual(analytics_api.convert_mortgage_references(self.path), 0)

    async def test_key_id_column_rejects_values_that_are_not_a_16_hex_key_id(self):
        for value in ("0123456789ABCDEF", "0123456789abcde", "0123456789abcdef0", "0123456789abcdeg", 12345678):
            with self.subTest(value=value), self.assertRaises(IntegrityError):
                self._insert(f"bad-{value}", [_reference(_LOAN)], value)
        self._insert("good", [_reference(_LOAN)], _KEY_ID)

    async def test_conversion_skips_a_database_that_is_not_the_users_backend(self):
        self._insert("legacy", [_legacy(_LOAN)], None)
        with mock.patch.object(analytics_api.store_sql, "is_users_db_authoritative", return_value=False):
            self.assertEqual(analytics_api.convert_mortgage_references(self.path), 0)
        self.assertEqual(self._stored("legacy"), ([_legacy(_LOAN)], None, 1))


class MortgageReferenceStartupTests(unittest.IsolatedAsyncioTestCase):
    async def _start(self, settled, flag, persist="sqlite"):
        app = aio_web.Application()
        with mock.patch.dict(os.environ, {analytics_api.FLAG: flag, "HESTIA_PERSIST": persist}), \
                mock.patch("hestia.budget.api._settled_thread", settled):
            analytics_api.register(app, lambda *_args, **_kwargs: None, auth_enabled=True, session_secret=None)
            context = app.cleanup_ctx[-1](app).__aiter__()
            await context.__anext__()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            with self.assertRaises(StopAsyncIteration):
                await context.__anext__()

    async def test_startup_converts_once_when_analytics_is_enabled(self):
        calls = []

        async def settled(function):
            calls.append(function)
            return 0

        await self._start(settled, "1")
        self.assertEqual(calls, [analytics_api.convert_mortgage_references])
        await self._start(settled, "0")
        self.assertEqual(len(calls), 1)

    async def test_startup_never_opens_sqlite_under_json_persistence(self):
        async def settled(_function):
            raise AssertionError("conversion must not run")

        with mock.patch.object(analytics_api, "init_db", side_effect=AssertionError("no SQLite")):
            for persist in ("json", "JSON", ""):
                with self.subTest(persist=persist):
                    await self._start(settled, "1", persist)

    async def test_a_failed_startup_conversion_logs_without_details(self):
        async def settled(_function):
            raise RuntimeError("synthetic private detail")

        with self.assertLogs("hestia.budget.analytics_api", "WARNING") as logs:
            await self._start(settled, "1")
        self.assertEqual(logs.output, ["WARNING:hestia.budget.analytics_api:Mortgage match reference conversion failed"])

    async def test_shutdown_cancels_a_running_conversion(self):
        started = asyncio.Event()

        async def settled(_function):
            started.set()
            await asyncio.Event().wait()

        app = aio_web.Application()
        with mock.patch.dict(os.environ, {analytics_api.FLAG: "1", "HESTIA_PERSIST": "sqlite"}), \
                mock.patch("hestia.budget.api._settled_thread", settled):
            analytics_api.register(app, lambda *_args, **_kwargs: None, auth_enabled=True, session_secret=None)
            context = app.cleanup_ctx[-1](app).__aiter__()
            await context.__anext__()
            await asyncio.wait_for(started.wait(), 2)
            with self.assertRaises(StopAsyncIteration):
                await context.__anext__()
