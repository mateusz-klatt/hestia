"""Delegated ``budget.edit`` for a household member (#432), over real HTTP and SQLite.

Synthetic accounts only: ``owner`` (provisioned budget owner), ``member`` (the delegate) and ``other``
(a second budget owner). Builds on the #413 fixture in ``tests.test_budget_delegated_access``.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import unittest
from unittest import mock

from sqlalchemy import func, select

from hestia import api_contract, auth, authz, db, mcp_api, store_sql, web
from hestia.budget import (
    analytics_api, analytics_store, analytics_views, device_token, ingress_credential, month_budget, views,
)
from hestia.budget.analytics_core import financial_fingerprint
from hestia.budget.normalize import AccountSnapshot, Snapshot
from hestia.budget.store import BudgetStore
from tests import test_budget_delegated_access as base
from tests.test_budget_store import prepare_selected, transaction

FULL = base.FULL
EDIT = (*FULL, "budget.edit")
EDIT_VERSION = api_contract.DELEGATED_EDIT_VERSION_LABEL
BEFORE_EDIT = "0.{}.0".format(api_contract.DELEGATED_EDIT_VERSION[1] - 1)
READ_VERSION = base.NEW
WRITE = analytics_store.DELEGATED_WRITE
DELEGABLE_WRITES = tuple(operation for operation in analytics_api.WRITES if operation != "inbox-mark")
VERSION_HEADER = "X-Hestia-Contract-Version"
NEGOTIATED = {VERSION_HEADER: api_contract.CONTRACT_VERSION}

_HELPERS = ("asyncSetUp", "grant", "revoke", "cookie", "native", "bearer", "exchange", "get", "post",
            "audit_rows", "capabilities", "set_token")


class DelegatedEditHTTPTests(unittest.IsolatedAsyncioTestCase):
    # -- helpers -------------------------------------------------------------------------------

    def fingerprint(self, reference="owner-entry"):
        with self.sessions() as session:
            row = session.get(db.BudgetTransaction, (self.owner_account, reference))
            return financial_fingerprint(json.loads(row.payload_json))

    async def write(self, operation, body, headers, status=200):
        headers = {**NEGOTIATED, **headers}
        response = await self.post(analytics_api.PREFIX + "/" + operation, body, headers)
        self.assertEqual(response.status, status, f"{operation}: {await response.text()}")
        # The middleware answers 401 as plain text; only handler responses are JSON.
        return await response.json() if response.content_type == "application/json" else None

    async def denied_at_ingress(self, issued, operation="category-create"):
        """The token's scope is refused by the middleware: the handler never reaches its own re-check."""
        with mock.patch.object(analytics_api, "_write", side_effect=AssertionError("reached the handler")) as write:
            body = await self.write(operation, {"name": "Denied"}, self.bearer(issued), status=403)
        write.assert_not_called()
        self.assertEqual(body["error"], "budget_forbidden")

    def counts(self):
        """Every table a budget.edit write may change, plus the owner's private audit."""
        tables = (db.BudgetCategory, db.BudgetCategoryTranslation, db.BudgetAnnotation,
                  db.BudgetAnnotationLabelTranslation, db.BudgetRule, db.BudgetRulePreview,
                  db.BudgetCategoryLimit, db.BudgetMortgageSchedule, db.BudgetMortgagePayment,
                  db.BudgetMonthSettlement,
                  db.BudgetTransferDecision, db.BudgetAnalyticsAudit)
        with self.sessions() as session:
            return {table.__tablename__: session.scalar(select(func.count()).select_from(table)) for table in tables}

    def bodies(self, category_id="unknown", schedule_id="unknown"):
        return {
            "category-create": {"name": "Synthetic groceries"},
            "category-update": {"category_id": category_id, "name": "Synthetic food", "archived": False,
                                "expected_version": 1},
            "category-translation-set": {"category_id": category_id, "lang": "de", "name": "Synthetische"},
            "category-translation-delete": {"category_id": category_id, "lang": "de"},
            "label-translation-set": {"account_id": self.owner_account, "entry_reference": "owner-entry",
                                      "lang": "de", "label": "Synthetisch"},
            "label-translation-delete": {"account_id": self.owner_account, "entry_reference": "owner-entry",
                                         "lang": "de"},
            "translation-import": {"entries": [{"kind": "category", "category_id": category_id, "lang": "fr",
                                                "name": "Synthétique"}]},
            "category-colors-spread": {},
            "annotation": {"account_id": self.owner_account, "entry_reference": "owner-entry", "mode": "manual",
                           "category_id": category_id if category_id != "unknown" else None, "kind": "expense",
                           "expected_version": 0, "expected_fingerprint": self.fingerprint(),
                           "label": "Synthetic label"},
            "rule-preview": self.candidate("Synthetic owner shop"),
            "rule-save": {"preview_id": "unknown"},
            "rule-batch-preview": {"rules": [self.candidate("Synthetic batch shop")]},
            "rule-batch-save": {"preview_id": "unknown"},
            "transfer-decision": {"action": "undo", "decision_id": "unknown", "expected_version": 1},
            "spending-limit-save": {"category_id": category_id, "currency": "PLN", "monthly_limit": "100",
                                    "warning_percent": 80, "enabled": True, "expected_version": 0},
            "mortgage-save": {"schedule_id": None, "label": "Synthetic mortgage", "amount": "2000",
                              "currency": "PLN", "due_day": 15, "start_date": "2026-01-01", "end_date": None,
                              "remind_days_before": 5, "destination_kind": "owner_inbox", "enabled": True,
                              "expected_version": 0},
            "mortgage-payment-set": {"schedule_id": schedule_id, "month": "2026-01", "paid": True,
                                     "expected_version": 1},
            "month-settled": {"period": "2026-01", "currency": "PLN", "amount": None},
            "quarantine-dismiss": {"batch_id": "unknown", "ordinal": 0},
            "quarantine-dismiss-batch": {"batch_id": "unknown"},
        }

    @staticmethod
    def candidate(value):
        return {"rule_id": None, "expected_version": 0, "field": "description", "operator": "contains",
                "value": value, "category_id": None, "kind": "expense", "priority": 10, "enabled": True}

    async def run_every_write(self, headers):
        """Drive all 20 delegable writes; return the operations that committed (the rest find nothing)."""
        committed = []

        async def ok(operation, body):
            committed.append(operation)
            return await self.write(operation, body, headers)

        category = (await ok("category-create", self.bodies()["category-create"]))["category"]
        bodies = self.bodies(category["id"])
        bodies["category-update"]["expected_version"] = category["version"]
        for operation in ("category-update", "category-translation-set", "category-translation-delete",
                          "translation-import", "category-colors-spread", "annotation", "label-translation-set",
                          "label-translation-delete", "spending-limit-save"):
            await ok(operation, bodies[operation])
        preview = (await ok("rule-preview", bodies["rule-preview"]))["preview"]
        await ok("rule-save", {"preview_id": preview["preview_id"]})
        batch = (await ok("rule-batch-preview", bodies["rule-batch-preview"]))["preview"]
        await ok("rule-batch-save", {"preview_id": batch["preview_id"]})
        schedule = (await ok("mortgage-save", bodies["mortgage-save"]))["schedule"]
        await ok("mortgage-payment-set", self.bodies(schedule_id=schedule["id"])["mortgage-payment-set"]
                 | {"expected_version": schedule["version"]})
        await ok("month-settled", bodies["month-settled"])
        pair = await self.transfer_pair()
        decision = (await ok("transfer-decision", pair))["decision"]
        self.assertEqual(decision["status"], "accepted")
        with self.sessions() as session:
            self.assertEqual(session.get(db.BudgetTransferDecision, decision["id"]).owner, "owner")
        self.quarantine()
        dismissed = await ok("quarantine-dismiss", {"batch_id": "synthetic-batch", "ordinal": 0})
        self.assertEqual(dismissed["dismissal"]["dismissed_count"], 1)
        dismissed = await ok("quarantine-dismiss-batch", {"batch_id": "synthetic-batch"})
        self.assertEqual(dismissed["dismissal"]["dismissed_count"], 2)
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(db.BudgetImportUnresolved)), 0)
        self.assertEqual(set(committed), set(DELEGABLE_WRITES))
        return committed

    async def transfer_pair(self):
        """Two matching legs on two accounts of the owner, and the body that accepts them as a transfer."""
        first = replace(self.config.connections[0], accounts=(base.OWNER_HASH, "SYNTHETIC-OWNER-SAVINGS-HASH"))
        config = replace(self.config, connections=(first, *self.config.connections[1:]))
        store = BudgetStore(self.sessions)
        prepare_selected(store, config)
        debit = transaction("pair-debit", amount="10", remittance_information=["Synthetic transfer"])
        credit = transaction("pair-credit", amount="10", credit_debit_indicator="CRDT",
                             remittance_information=["Synthetic transfer"])
        store.commit_snapshot("bank", Snapshot(web._now() + 31536000, (
            AccountSnapshot(base.OWNER_HASH, (), (debit,)),
            AccountSnapshot("SYNTHETIC-OWNER-SAVINGS-HASH", (), (credit,)),
        ), "2026-01-01", "2026-12-31"))
        transfers = await self.get(analytics_api.PREFIX + "/transfers", self.cookie("owner"), {"period": base.PERIOD})
        self.assertEqual(transfers.status, 200, await transfers.text())
        pair = next(item for item in (await transfers.json())["transfers"]
                    if item["debit"]["entry_reference"] == "pair-debit")
        legs = {leg: {key: pair[leg][key] for key in ("account_id", "entry_reference")} for leg in ("debit", "credit")}
        return {**legs, "action": "accept", "expected_version": 0, "source": "manual",
                "expected_debit_fingerprint": pair["debit"]["fingerprint"],
                "expected_credit_fingerprint": pair["credit"]["fingerprint"]}

    def quarantine(self):
        with self.sessions.begin() as session:
            session.add(db.BudgetImportBatch(id="synthetic-batch", fingerprint="f" * 64, account_id=self.owner_account,
                                             fetched_at=1.0, imported_at=1.0, balances_json=None, report_json="{}"))
            session.flush()
            for ordinal in range(3):
                session.add(db.BudgetImportUnresolved(batch_id="synthetic-batch", ordinal=ordinal,
                                                      reason="synthetic", payload_json="{}"))

    # -- catalog and routes --------------------------------------------------------------------

    def test_edit_is_delegable_device_eligible_and_natively_routed(self):
        spec = authz.CATALOG["budget.edit"]
        self.assertEqual((spec.delegation, spec.device_eligible, spec.requires), ("delegable", True, ("budget.view",)))
        self.assertIn("budget.edit", authz.DEVICE_ELIGIBLE_PERMISSIONS)
        self.assertEqual(len(DELEGABLE_WRITES), 20)
        self.assertEqual(device_token.NATIVE_WRITE_ALLOWED,
                         {("POST", analytics_api.PREFIX + "/" + operation) for operation in DELEGABLE_WRITES})
        for route in device_token.NATIVE_WRITE_ALLOWED:
            self.assertEqual(web._ROUTE_REQUIREMENTS[route], "budget.edit")
        self.assertEqual(web._ROUTE_REQUIREMENTS[("POST", analytics_api.PREFIX + "/inbox-mark")], web._OWNER_ONLY)

    async def test_admin_can_grant_edit_to_a_delegate(self):
        selected = [{"permission_id": permission, "target_owner": "owner"} for permission in EDIT]
        result = store_sql.replace_user_grants("member", selected, actor="owner", path=self.path)
        self.assertEqual(result["phase"], authz.POLICY_PHASE_CUSTOM)
        with self.sessions() as session:
            self.assertTrue(authz.authorize(session, "member", "budget.edit", owner="owner"))

    # -- browser: owner, delegate with edit, delegate without edit -----------------------------

    async def test_owner_writes_stay_unattributed_and_unchanged(self):
        committed = await self.run_every_write(self.cookie("owner", origin=True))
        self.assertEqual(len(committed), 20)
        self.assertEqual(self.audit_rows(WRITE), [])
        with self.sessions() as session:
            stored = [json.loads(row.candidate_json) for row in session.scalars(select(db.BudgetRulePreview))]
        self.assertTrue(all("_actor" not in item for item in stored))

    async def test_delegate_with_edit_performs_every_write_audited_as_the_member(self):
        self.grant(*EDIT)
        member = self.cookie("member", origin=True)
        committed = await self.run_every_write(member)
        rows = self.audit_rows(WRITE)
        self.assertEqual([action for _owner, _actor, action, _after in rows], committed)
        for owner, actor, action, after in rows:
            self.assertEqual((owner, actor, after["actor"], after["via"], after["operation"]),
                             ("owner", "member", "member", "browser", action))
            self.assertNotIn("token_id", after)
        create = next(after for *_rest, action, after in rows if action == "category-create")
        self.assertEqual([change[0::2] for change in create["changes"]], [["category", "create"]])
        with self.sessions() as session:
            owners = set(session.scalars(select(db.BudgetCategory.owner)))
        self.assertEqual(owners, {"owner"})  # the member's writes land on the owner's ledger only
        categories = await (await self.get(analytics_api.PREFIX + "/categories", self.cookie("owner"))).json()
        self.assertEqual([item["name"] for item in categories["categories"]], ["Synthetic food"])

    async def test_a_month_that_the_delegate_marks_is_settled_for_both(self):
        self.grant(*EDIT)
        member, owner = self.cookie("member", origin=True), self.cookie("owner", origin=True)
        salary = (await self.write("category-create", {"name": "Synthetic salary"}, owner))["category"]["id"]
        BudgetStore(self.sessions).commit_snapshot("bank", base.snapshot(
            transaction("owner-salary", amount="500", credit_debit_indicator="CRDT", booking_date="2026-11-03"),
            account_hash=base.OWNER_HASH, valid_until=web._now() + 31536000))
        await self.write("annotation", {
            "account_id": self.owner_account, "entry_reference": "owner-salary", "mode": "manual", "category_id": salary,
            "kind": "income", "expected_version": 0, "expected_fingerprint": self.fingerprint("owner-salary")}, owner)

        async def result(headers):
            response = await self.get(analytics_api.PREFIX + "/monthly-budget", headers | NEGOTIATED)
            self.assertEqual(response.status, 200, await response.text())
            return (await response.json())["month_result"]

        now = datetime(2026, 12, 3, 12, tzinfo=timezone.utc).timestamp()
        config = json.dumps({"owner": {"income_category_ids": [salary]}})
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: config}), \
                mock.patch.object(analytics_views.BudgetAnalyticsViews, "_now", return_value=now):
            before = await result(member)
            self.assertEqual((before["period"], before["amount"], before["settled"]), (base.PERIOD, "360", None))
            self.assertEqual((before["move"]["direction"], before["move"]["amount"]), ("to_savings", "360"))
            saved = await self.write("month-settled", {"period": base.PERIOD, "currency": "PLN", "amount": "360"}, member)
            mark = {"on": "2026-12-03", "amount": "360"}
            self.assertEqual(saved["settlement"], {
                "period": base.PERIOD, "currency": "PLN", "changed": True, "settled": mark})
            for reader in (member, owner):
                self.assertEqual(await result(reader), before | {"move": None, "settled": mark})
        self.assertEqual([row[:3] for row in self.audit_rows(WRITE)], [("owner", "member", "month-settled")])

    async def test_a_delegate_with_edit_chooses_the_month_of_an_income_for_both(self):
        self.grant(*FULL)
        member, owner = self.cookie("member", origin=True), self.cookie("owner", origin=True)
        salary = (await self.write("category-create", {"name": "Synthetic salary"}, owner))["category"]["id"]
        days = ("2026-09-28", "2026-10-28", "2026-11-23")
        BudgetStore(self.sessions).commit_snapshot("bank", base.snapshot(*(
            transaction(f"salary-{day}", amount="500", credit_debit_indicator="CRDT", booking_date=day)
            for day in days), account_hash=base.OWNER_HASH, valid_until=web._now() + 31536000))
        for day in days:
            fingerprint = self.fingerprint(f"salary-{day}")
            with self.sessions.begin() as session:
                session.add(db.BudgetTransactionMetadata(
                    account_id=self.owner_account, entry_reference=f"salary-{day}", owner="owner", version=1,
                    ledger_fingerprint=fingerprint, payload_json=json.dumps({"debtor_name": "Synthetic Employer"}),
                    source="api", observed_at=1.0))
            await self.write("annotation", {
                "account_id": self.owner_account, "entry_reference": f"salary-{day}", "mode": "manual",
                "category_id": salary, "kind": "income", "expected_version": 0,
                "expected_fingerprint": fingerprint}, owner)

        async def month(headers):
            response = await self.get(analytics_api.PREFIX + "/monthly-budget", headers | NEGOTIATED)
            self.assertEqual(response.status, 200, await response.text())
            budget = await response.json()
            return budget["summary"]["start_budget"], budget["income_suggestions"]

        config = json.dumps({"owner": {"income_category_ids": [salary], "income_window_start_day": 26}})
        now = datetime(2026, 11, 24, 12, tzinfo=timezone.utc).timestamp()
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: config}), \
                mock.patch.object(analytics_views.BudgetAnalyticsViews, "_now", return_value=now):
            before = await month(owner)
            suggestion, = before[1]
            self.assertEqual((before[0], suggestion["posted_on"], suggestion["suggested_period"]),
                             ("1000", "2026-11-23", "2026-12"))
            annotation = suggestion["annotation"]
            request = {**{key: suggestion[key] for key in ("account_id", "entry_reference")},
                       **{key: annotation[key] for key in ("mode", "category_id", "kind")},
                       "expected_version": annotation["version"], "expected_fingerprint": suggestion["fingerprint"],
                       "budget_period": suggestion["suggested_period"]}
            self.assertEqual(await month(member), before)
            await self.write("annotation", request, member, status=403)
            self.assertEqual(await month(owner), before)
            self.grant("budget.edit")
            saved = await self.write("annotation", request, member)
            self.assertEqual((saved["annotation"]["budget_period"], saved["annotation"]["changed"]), ("2026-12", True))
            for reader in (member, owner):
                self.assertEqual(await month(reader), ("500", []))
        self.assertEqual([row[:3] for row in self.audit_rows(WRITE)], [("owner", "member", "annotation")])

    async def test_delegate_without_edit_gets_403_on_every_write_and_nothing_changes(self):
        self.grant(*FULL, "household.view")
        before = self.counts()
        member = self.cookie("member", origin=True)
        for operation in DELEGABLE_WRITES:
            with self.subTest(operation=operation):
                await self.write(operation, self.bodies()[operation], member, status=403)
        self.assertEqual(self.counts(), before)

    async def test_owner_only_routes_stay_closed_to_an_edit_delegate(self):
        self.grant(*EDIT, "household.view")
        closed = {web._OWNER_ONLY, web._DEVICE_ADMIN, authz.PAYSLIPS_MANAGE, "system.manage_users"}
        routes = sorted(route for route, requirement in web._ROUTE_REQUIREMENTS.items()
                        if requirement in closed and not mcp_api.gated_path(route[1]))
        for expected in (("POST", "/api/budget/refresh"), ("POST", analytics_api.PREFIX + "/inbox-mark"),
                         ("POST", "/api/budget/account-credit-limit"), ("POST", "/api/budget/consent/start")):
            self.assertIn(expected, routes)
        issued = await self.exchange(version=EDIT_VERSION)
        self.assertIn("budget.edit", issued["issued_permissions"])
        for method, path in routes:
            for channel, headers in (("cookie", self.cookie("member", origin=True)), ("device", self.bearer(issued))):
                with self.subTest(method=method, path=path, channel=channel):
                    response = await self.client.request(method, path, json={}, headers=headers)
                    self.assertEqual(response.status, 403, await response.text())

    async def test_store_refuses_inbox_mark_and_edit_without_binding_to_the_owner(self):
        self.grant(*EDIT)
        item = {"kind": "spending_limit_breach", "subject_id": "a" * 64, "milestone": "2026-11"}
        with mock.patch.object(analytics_views.inbox_mod, "validate_mark_items", return_value=[tuple(item.values())]), \
                self.assertRaises(views.BudgetAccessDenied) as caught:
            analytics_api._write("member", "inbox-mark", {"items": [item], "read": True,
                                                          "expected_reads_version": "0" * 64,
                                                          "include_appointments": False}, base.SECRET)
        self.assertEqual(caught.exception.status, 403)
        # An unbound internal caller resolves the delegate's sole target, so the write lands on the owner.
        result = analytics_api._write("member", "category-create", {"name": "Synthetic internal"}, base.SECRET)
        self.assertEqual(result["category"]["name"], "Synthetic internal")
        self.assertEqual([row[:3] for row in self.audit_rows(WRITE)], [("owner", "member", "category-create")])

    # -- preview ownership -----------------------------------------------------------------------

    async def test_rule_previews_are_saved_only_by_the_actor_who_made_them(self):
        self.grant(*EDIT)
        owner, member = self.cookie("owner", origin=True), self.cookie("member", origin=True)
        for maker, saver in ((owner, member), (member, owner)):
            for preview_op, save_op, body in (
                ("rule-preview", "rule-save", self.candidate("Synthetic owner shop")),
                ("rule-batch-preview", "rule-batch-save", {"rules": [self.candidate("Synthetic batch shop")]}),
            ):
                with self.subTest(preview=preview_op, maker=maker is owner):
                    preview = (await self.write(preview_op, body, maker))["preview"]
                    await self.write(save_op, {"preview_id": preview["preview_id"]}, saver, status=404)
                    await self.write(save_op, {"preview_id": preview["preview_id"]}, maker)
                    await self.write(save_op, {"preview_id": preview["preview_id"]}, saver, status=404)
        with self.sessions.begin() as session:
            corrupt = db.BudgetRulePreview(id="corrupt-preview", owner="owner", candidate_json="{",
                                           snapshot_digest="0" * 64, created_at=0, expires_at=0)
            session.add(corrupt)
        await self.write("rule-save", {"preview_id": "corrupt-preview"}, member, status=404)

    # -- native: negotiated exchange, rotation, audit ------------------------------------------

    async def test_exchange_issues_edit_only_when_negotiated_and_rotation_never_widens(self):
        self.grant(*EDIT)
        for version in (None, READ_VERSION, BEFORE_EDIT):
            with self.subTest(version=version):
                issued = await self.exchange(version=version)
                self.assertNotIn("budget.edit", issued["issued_permissions"])
                await self.denied_at_ingress(issued)
        owner_old = await self.exchange("owner", version=BEFORE_EDIT)
        self.assertNotIn("budget.edit", owner_old["issued_permissions"])
        await self.denied_at_ingress(owner_old)
        narrow = await self.exchange(version=READ_VERSION)
        rotated = await self.exchange(prior=narrow["token"], version=EDIT_VERSION)
        self.assertEqual(rotated["token_id"], narrow["token_id"])
        self.assertNotIn("budget.edit", rotated["issued_permissions"])
        await self.denied_at_ingress(rotated)
        fresh = await self.exchange(version=EDIT_VERSION)
        self.assertIn("budget.edit", fresh["issued_permissions"])
        self.assertEqual(fresh["scope"], "device")
        unnegotiated = await self.exchange(prior=fresh["token"], version=READ_VERSION)
        self.assertEqual(unnegotiated["token_id"], fresh["token_id"])
        self.assertNotIn("budget.edit", unnegotiated["issued_permissions"])
        await self.denied_at_ingress(unnegotiated)
        self.assertEqual(self.audit_rows(WRITE), [])

    async def test_native_delegate_and_owner_writes_are_audited_with_the_device(self):
        self.grant(*EDIT)
        member = await self.exchange(version=EDIT_VERSION)
        owner = await self.exchange("owner", version=EDIT_VERSION)
        self.assertIn("budget.edit", owner["issued_permissions"])
        created = await self.write("category-create", {"name": "Synthetic native"}, self.bearer(member))
        await self.write("category-update", {"category_id": created["category"]["id"], "name": "Synthetic phone",
                                             "archived": False, "expected_version": 1}, self.bearer(owner))
        rows = self.audit_rows(WRITE)
        self.assertEqual([(row[1], row[2], row[3]["via"], row[3]["token_id"]) for row in rows], [
            ("member", "category-create", "device", member["token_id"]),
            ("owner", "category-update", "device", owner["token_id"]),
        ])
        inbox = await self.post(analytics_api.PREFIX + "/inbox-mark", {}, self.bearer(owner))
        self.assertEqual(inbox.status, 403)

    async def test_native_write_refuses_a_token_without_edit_or_view(self):
        self.grant(*EDIT)
        issued = await self.exchange(version=EDIT_VERSION)
        self.revoke("budget.edit")
        await self.denied_at_ingress(issued)
        self.grant("budget.edit")
        with self.sessions() as session:
            self.assertNotIn("budget.edit", json.loads(
                session.get(db.BudgetReceiptDeviceToken, issued["token_id"]).issued_permissions))
        await self.denied_at_ingress(issued)

    # -- credentials: revoked, rotated, expired -------------------------------------------------

    async def test_revoked_rotated_and_expired_credentials_get_401(self):
        self.grant(*EDIT)
        before = self.counts()
        revoked = await self.exchange(version=EDIT_VERSION)
        self.set_token(revoked, revoked_at=web._now())
        await self.write("category-create", {"name": "Denied"}, self.bearer(revoked), status=401)
        expired = await self.exchange(version=EDIT_VERSION)
        self.set_token(expired, expires_at=web._now() - 1)
        await self.write("category-create", {"name": "Denied"}, self.bearer(expired), status=401)
        old = await self.exchange(version=EDIT_VERSION)
        await self.exchange(prior=old["token"], version=EDIT_VERSION)
        await self.write("category-create", {"name": "Denied"}, self.bearer(old), status=401)
        stale = self.cookie("member", origin=True)
        with self.sessions.begin() as session:
            session.get(db.User, "member").credential_generation += 1
        await self.write("category-create", {"name": "Denied"}, stale, status=401)
        after = self.counts()
        self.assertEqual({key: value for key, value in after.items() if key != "budget_analytics_audit"},
                         {key: value for key, value in before.items() if key != "budget_analytics_audit"})
        self.assertEqual(self.audit_rows(WRITE), [])

    # -- races: the grant or the credential changes between ingress and the write ---------------

    async def test_grant_or_session_withdrawn_after_ingress_changes_nothing(self):
        real = analytics_store.BudgetAnalyticsStore.bind_writer
        cases = {
            "edit withdrawn": (lambda: self.revoke("budget.edit"), 403),
            # budget.edit implies budget.view (catalog closure), so only losing both takes the view away.
            "view withdrawn": (lambda: (self.revoke("budget.edit"), self.revoke("budget.view")), 403),
            "session revoked": (lambda: self.bump("member"), 401),
            "target moved": (lambda: self.grant("budget.view", owner="other"), 403),
        }
        for channel in ("cookie", "device"):
            for name, (change, status) in cases.items():
                if channel == "device" and name == "target moved":
                    continue  # a device token stays bound to its owner; the cookie re-resolves the target
                with self.subTest(channel=channel, case=name):
                    self.reset_grants()
                    headers = (self.cookie("member", origin=True) if channel == "cookie"
                               else self.bearer(await self.exchange(version=EDIT_VERSION)))
                    before = self.counts()

                    def bind_then_change(store, actor, **kwargs):
                        owner = real(store, actor, **kwargs)
                        change()
                        return owner

                    with mock.patch.object(analytics_store.BudgetAnalyticsStore, "bind_writer", bind_then_change):
                        response = await self.post(analytics_api.PREFIX + "/category-create",
                                                   {"name": "Raced"}, {**NEGOTIATED, **headers})
                    self.assertEqual(response.status, status, await response.text())
                    self.assertEqual(self.counts(), before)

    async def test_every_write_rechecks_the_caller_under_the_write_lock(self):
        """Each of the 19 writes is refused when the caller changes after ingress, before its transaction."""
        real = analytics_store.BudgetAnalyticsStore.bind_writer
        self.grant(*EDIT)
        cookie = self.cookie("member", origin=True)
        envelope = auth.decode_session(cookie["Cookie"].partition("=")[2], now=web._now(), secret=base.SECRET)
        issued = await self.exchange(version=EDIT_VERSION)
        token = issued["token_id"]

        def user(**values):
            return db.User, "member", values

        def device(**values):
            return db.BudgetReceiptDeviceToken, token, values

        def phase(key, value):
            return db.AppMeta, key, {"value": value}

        shared = {
            "account disabled": (user(disabled=True), 401),
            "policy phase unsupported": (phase(authz.POLICY_PHASE_KEY, "future"), 503),
            "session phase unsupported": (phase(store_sql._SESSION_PHASE_KEY, "future"), 503),
        }
        cases = {
            "cookie": (cookie, shared | {
                "logged out everywhere": (user(credential_generation=1), 401),
                "session phase moved": (phase(store_sql._SESSION_PHASE_KEY, store_sql.SESSION_PHASE_LEGACY), 401),
                "policy phase moved": (phase(authz.POLICY_PHASE_KEY, authz.POLICY_PHASE_LEGACY), 403),
            }),
            "device": (self.bearer(issued), shared | {
                "token revoked": (device(revoked_at=web._now()), 401),
                "token expired": (device(expires_at=web._now() - 1), 401),
                "token rotated": (device(token_hmac="0" * 64), 401),
                "token narrowed": (device(issued_permissions='["budget.view"]'), 403),
            }),
        }
        for channel, (headers, changes) in cases.items():
            for name, ((model, key, values), status) in changes.items():
                for operation in DELEGABLE_WRITES:
                    with self.subTest(channel=channel, case=name, operation=operation):
                        await self.refused_after_ingress(
                            real, operation, headers, status,
                            lambda: self.replace_values(model, key, values),
                        )
        # The session itself ends while the write waits: its expiry passes, or this one session logs out.
        for operation in DELEGABLE_WRITES:
            with self.subTest(case="session expired", operation=operation), \
                    mock.patch.object(ingress_credential, "_now", return_value=envelope.expiry):
                await self.refused_after_ingress(real, operation, cookie, 401, lambda: lambda: None)
            with self.subTest(case="session logged out", operation=operation):
                await self.refused_after_ingress(real, operation, cookie, 401, lambda: self.log_out(envelope))
        self.assertEqual(self.audit_rows(WRITE), [])

    async def refused_after_ingress(self, real, operation, headers, status, change):
        """Run one write with ``change`` applied between ingress and its transaction, then undo the change."""
        before, body, undo = self.counts(), self.bodies()[operation], []

        def bind_then_change(store, actor, **kwargs):
            owner = real(store, actor, **kwargs)
            undo.append(change())
            return owner

        with mock.patch.object(analytics_store.BudgetAnalyticsStore, "bind_writer", bind_then_change):
            await self.write(operation, body, headers, status=status)
        self.assertEqual(len(undo), 1)  # the request passed ingress and reached the store
        undo.pop()()
        self.assertEqual(self.counts(), before)

    def replace_values(self, model, key, values):
        with self.sessions.begin() as session:
            row = session.get(model, key)
            old = {name: getattr(row, name) for name in values}
            for name, value in values.items():
                setattr(row, name, value)
        return lambda: self.replace_values(model, key, old)

    def log_out(self, envelope):
        with self.sessions.begin() as session:
            session.add(db.AuthSessionRevocation(jti=envelope.jti, username=envelope.username,
                                                 expires_at=envelope.expiry, revoked_at=web._now()))

        def undo():
            with self.sessions.begin() as session:
                session.delete(session.get(db.AuthSessionRevocation, envelope.jti))
        return undo

    async def test_a_write_waiting_for_the_lock_sees_the_revocation_that_held_it(self):
        real = analytics_store.BudgetAnalyticsStore.bind_writer
        for channel in ("cookie", "device"):
            with self.subTest(channel=channel):
                self.reset_grants()
                headers = (self.cookie("member", origin=True) if channel == "cookie"
                           else self.bearer(await self.exchange(version=EDIT_VERSION)))
                before, timers = self.counts(), []

                def bind_then_hold_the_lock(store, actor, **kwargs):
                    owner = real(store, actor, **kwargs)
                    revoker = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
                    revoker.execute("BEGIN IMMEDIATE")
                    revoker.execute("DELETE FROM permission_grants WHERE username = 'member' "
                                    "AND permission_id = 'budget.edit'")

                    def commit():
                        revoker.execute("COMMIT")
                        revoker.close()

                    timers.append(threading.Timer(0.2, commit))
                    timers[0].start()
                    return owner

                with mock.patch.object(analytics_store.BudgetAnalyticsStore, "bind_writer", bind_then_hold_the_lock):
                    await self.write("category-create", {"name": "Raced"}, headers, status=403)
                timers[0].join()
                self.assertEqual(self.counts(), before)

    async def test_edit_implies_view_so_the_view_row_alone_does_not_matter(self):
        self.grant(*EDIT)
        self.revoke("budget.view")
        with self.sessions() as session:
            self.assertLessEqual(analytics_store.WRITE_PERMISSIONS,
                                 authz.effective_permissions(session, "member", owner="owner"))
        await self.write("category-create", {"name": "Synthetic implied"}, self.cookie("member", origin=True))
        self.assertEqual([row[:3] for row in self.audit_rows(WRITE)], [("owner", "member", "category-create")])

    # -- delegated browser writes: negotiation and a revocable session --------------------------

    async def test_a_delegated_cookie_write_must_negotiate_the_edit_contract(self):
        self.grant(*EDIT)
        before = self.counts()
        member = self.cookie("member", origin=True)
        for operation in DELEGABLE_WRITES:
            for version in (None, READ_VERSION, BEFORE_EDIT, "0.999.0", "bogus"):
                with self.subTest(operation=operation, version=version):
                    headers = member if version is None else {**member, VERSION_HEADER: version}
                    response = await self.post(analytics_api.PREFIX + "/" + operation, self.bodies()[operation], headers)
                    self.assertEqual(response.status, 400, await response.text())
                    self.assertEqual((await response.json())["error"], "budget_analytics_contract_version_invalid")
        self.assertEqual(self.counts(), before)
        # Reads, the read-only POST included, keep working without the header; so do the owner's own writes.
        by_keys = await self.post(analytics_api.PREFIX + "/transactions-by-keys",
                                  {"row_keys": [self.owner_account + "/owner-entry"]}, member)
        self.assertEqual(by_keys.status, 200, await by_keys.text())
        owned = await self.post(analytics_api.PREFIX + "/category-create", {"name": "Synthetic own"},
                                self.cookie("owner", origin=True))
        self.assertEqual(owned.status, 200, await owned.text())
        await self.write("category-create", {"name": "Synthetic shared"}, {**member, VERSION_HEADER: EDIT_VERSION})

    @staticmethod
    def session_without_id(user, purpose):
        """A correctly signed v2 session from before #408: it has no session id, so logout cannot revoke it."""
        with mock.patch.object(auth, "new_session_jti", return_value="dropped"):
            token = auth.make_session(user, now=web._now(), secret=base.SECRET, generation=0, purpose=purpose)
        payload = json.loads(auth._b64u_decode(token.split(".")[1]))
        del payload["jti"]
        body = auth._b64u_encode(json.dumps(payload).encode())
        mac = hmac.new(base.SECRET, auth._V2_MAC_PREFIX + body.encode(), hashlib.sha256).digest()
        return f"v2.{body}.{auth._b64u_encode(mac)}"

    async def test_a_session_logout_cannot_revoke_neither_edits_a_shared_ledger_nor_issues_edit(self):
        self.grant(*EDIT)

        def cookie(user):
            token = self.session_without_id(user, auth.SESSION_PURPOSE_BROWSER)
            return {"Cookie": "hestia_session=" + token, "Origin": base.ORIGIN}

        before = self.counts()
        for operation in DELEGABLE_WRITES:
            with self.subTest(operation=operation):
                refused = await self.write(operation, self.bodies()[operation], cookie("member"), status=401)
                self.assertEqual(refused["error"], "budget_browser_session_upgrade_required")
        self.assertEqual(self.counts(), before)
        # View-only access and the owner's own edits stay as they were.
        listed = await self.get(analytics_api.PREFIX + "/categories", cookie("member"))
        self.assertEqual(listed.status, 200, await listed.text())
        await self.write("category-create", {"name": "Synthetic own"}, cookie("owner"))
        native = {"Authorization": "Bearer " + self.session_without_id("member", auth.SESSION_PURPOSE_NATIVE)}
        response = await self.client.post(device_token.EXCHANGE_PATH, json={"device_name": "Synthetic phone"},
                                          headers={**native, VERSION_HEADER: EDIT_VERSION})
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(set((await response.json())["issued_permissions"]), set(FULL))

    # -- audit detail and response building ------------------------------------------------------

    async def test_translation_changes_are_audited_by_key_and_language_only(self):
        self.grant(*EDIT)
        member = self.cookie("member", origin=True)
        category = (await self.write("category-create", {"name": "Synthetic groceries"}, member))["category"]["id"]
        bodies = self.bodies(category)
        await self.write("annotation", bodies["annotation"], member)
        label = json.dumps([self.owner_account, "owner-entry"], separators=(",", ":"))
        imported = {"entries": [
            {"kind": "category", "category_id": category, "lang": "fr", "name": "Secret french"},
            {"kind": "category", "category_id": "unknown", "lang": "fr", "name": "Secret refused"},
            {"kind": "label", "account_id": self.owner_account, "entry_reference": "owner-entry", "lang": "fr",
             "label": "Secret label"},
        ]}
        steps = (
            ("category-translation-set", bodies["category-translation-set"],
             [["category_translation", category, "set", "de"]]),
            ("category-translation-set", bodies["category-translation-set"], []),  # unchanged
            ("category-translation-delete", bodies["category-translation-delete"],
             [["category_translation", category, "delete", "de"]]),
            ("category-translation-delete", bodies["category-translation-delete"], []),  # already gone
            ("label-translation-set", bodies["label-translation-set"], [["label_translation", label, "set", "de"]]),
            ("label-translation-set", bodies["label-translation-set"], []),
            ("label-translation-delete", bodies["label-translation-delete"],
             [["label_translation", label, "delete", "de"]]),
            ("label-translation-delete", bodies["label-translation-delete"], []),
            ("translation-import", imported,
             [["category_translation", category, "set", "fr"], ["label_translation", label, "set", "fr"]]),
        )
        for operation, body, changes in steps:
            with self.subTest(operation=operation, changes=changes):
                await self.write(operation, body, member)
                _owner, _actor, action, after = self.audit_rows(WRITE)[-1]
                self.assertEqual((action, after["changes"]), (operation, changes))
                text = json.dumps(after)
                for private in ("Secret", bodies["category-translation-set"]["name"], "Synthetisch"):
                    self.assertNotIn(private, text)

    async def test_a_committed_edit_is_never_answered_with_a_late_denial(self):
        self.grant(*EDIT)
        member = self.cookie("member", origin=True)
        late = mock.patch.object(analytics_views.BudgetAnalyticsViews, "_read",
                                 side_effect=views.BudgetAccessDenied(403))
        with late:
            created = (await self.write("category-create", {"name": "Synthetic groceries"}, member))["category"]
            replayed = (await self.write("category-create", {"name": "Synthetic groceries"}, member))["category"]
            bodies = self.bodies(created["id"])
            bodies["category-update"]["expected_version"] = created["version"]
            updated = (await self.write("category-update", bodies["category-update"], member))["category"]
            noted = (await self.write("annotation", bodies["annotation"], member))["annotation"]
        self.assertEqual([item["display_name"] for item in (created, replayed, updated)],
                         ["Synthetic groceries", "Synthetic groceries", "Synthetic food"])
        self.assertEqual(noted["display_label"], "Synthetic label")

    async def test_browser_and_device_ingress_guards_are_not_interchangeable(self):
        self.grant(*EDIT)
        before = self.counts()
        # A cookie write still needs the exact Origin; the device exemption is only for a verified token.
        await self.write("category-create", {"name": "Denied"}, self.cookie("member"), status=403)
        issued = await self.exchange(version=EDIT_VERSION)
        before["budget_analytics_audit"] = self.counts()["budget_analytics_audit"]
        # If the ingress allowlist ever let a device reach these, the handler still requires a browser session.
        accepted = device_token.ALLOWED | {("POST", analytics_api.PREFIX + "/transactions-by-keys"),
                                           ("POST", analytics_api.PREFIX + "/inbox-mark")}
        for user, token in (("member", issued), ("owner", await self.exchange("owner", version=EDIT_VERSION))):
            before["budget_analytics_audit"] = self.counts()["budget_analytics_audit"]
            for operation in ("transactions-by-keys", "inbox-mark"):
                with self.subTest(user=user, operation=operation), \
                        mock.patch.object(device_token, "ALLOWED", accepted):
                    response = await self.post(analytics_api.PREFIX + "/" + operation, {}, self.bearer(token))
                    self.assertEqual(response.status, 403, await response.text())
                    self.assertEqual((await response.json())["error"], "budget_browser_session_required")
        self.assertEqual(self.counts(), before)

    def bump(self, user):
        with self.sessions.begin() as session:
            row = session.get(db.User, user)
            row.credential_generation += 1
            # A native token of a disabled actor is refused too; the generation alone fails the cookie.
            row.disabled = True

    def reset_grants(self):
        with self.sessions.begin() as session:
            row = session.get(db.User, "member")
            row.disabled = False
            row.credential_generation = 0
            session.execute(db.PermissionGrant.__table__.delete().where(db.PermissionGrant.username == "member"))
            for permission in EDIT:
                session.add(db.PermissionGrant(username="member", permission_id=permission, target_owner="owner"))

    def test_binding_rechecks_the_full_write_set(self):
        self.grant(*FULL)
        credential = ingress_credential.IngressCredential(username="member", generation=None, owner="owner")
        with ingress_credential.bound(credential), self.sessions() as session:
            ingress_credential.verify_request_binding(session, "owner", "budget.view")
            with self.assertRaises(views.BudgetAccessDenied) as caught:
                ingress_credential.verify_request_binding(session, "owner", analytics_store.WRITE_PERMISSIONS)
        self.assertEqual(caught.exception.status, 403)

    # -- capabilities and features --------------------------------------------------------------

    async def test_capabilities_expose_edit_only_from_0_95_0_and_older_payloads_are_identical(self):
        self.grant(*FULL)
        baseline = {}
        for version in (None, READ_VERSION, BEFORE_EDIT, "bogus"):
            response = await self.get("/api/me/capabilities", self.cookie("member", version=version))
            baseline[version] = await response.read()
        self.grant("budget.edit")
        for version, body in baseline.items():
            with self.subTest(version=version):
                response = await self.get("/api/me/capabilities", self.cookie("member", version=version))
                self.assertEqual(await response.read(), body)
        current = await self.capabilities(version=EDIT_VERSION)
        api_contract.MeCapabilities.model_validate(current)
        self.assertEqual(current["delegated_budget"]["permissions"], sorted(EDIT))
        self.assertIs(current["delegated_budget"]["can_edit"], True)
        self.assertNotIn('"owner"', json.dumps(current))
        self.assertNotIn("can_edit", (await self.capabilities(version=BEFORE_EDIT))["delegated_budget"])
        self.revoke("budget.edit")
        self.assertIs((await self.capabilities(version=EDIT_VERSION))["delegated_budget"]["can_edit"], False)
        with mock.patch.dict("os.environ", {analytics_api.FLAG: "0"}):
            self.grant("budget.edit")
            self.assertIs((await self.capabilities(version=EDIT_VERSION))["delegated_budget"]["can_edit"], False)
        owner = await self.capabilities("owner", version=EDIT_VERSION)
        self.assertIsNone(owner["delegated_budget"])
        self.assertIn("budget.edit", owner["own_budget"]["permissions"])

    async def test_a_lone_edit_grant_keeps_older_projections_empty(self):
        self.grant("budget.edit")  # implies budget.view from 0.95.0, ignored before it
        self.assertIsNone((await self.capabilities(version=BEFORE_EDIT))["delegated_budget"])
        self.assertIsNone((await self.capabilities(version=None)).get("delegated_budget"))
        current = await self.capabilities(version=EDIT_VERSION)
        self.assertEqual(current["delegated_budget"]["permissions"], ["budget.edit", "budget.view"])
        await self.exchange(version=BEFORE_EDIT, status=403)
        issued = await self.exchange(version=EDIT_VERSION)
        self.assertEqual(issued["issued_permissions"], ["budget.edit", "budget.view"])

    async def test_features_advertise_native_edit_only_when_negotiated(self):
        for version, expected in ((None, None), (BEFORE_EDIT, None), (EDIT_VERSION, True)):
            with self.subTest(version=version):
                headers = {} if version is None else {"X-Hestia-Contract-Version": version}
                with mock.patch.object(web, "_native_auth_available", return_value=True):
                    payload = await (await self.client.get("/api/auth/features", headers=headers)).json()
                api_contract.AuthFeatures.model_validate(payload)
                self.assertEqual(payload.get("budget_native_edit"), expected)
        with mock.patch.dict("os.environ", {analytics_api.FLAG: "0"}), \
                mock.patch.object(web, "_native_auth_available", return_value=True):
            payload = await (await self.client.get(
                "/api/auth/features", headers={"X-Hestia-Contract-Version": EDIT_VERSION})).json()
        self.assertIs(payload["budget_native_edit"], False)


# The #413 fixture and its helpers, shared without re-running the #413 tests.
for _name in _HELPERS:
    setattr(DelegatedEditHTTPTests, _name, base.DelegatedBudgetHTTPTests.__dict__[_name])


if __name__ == "__main__":
    unittest.main()
