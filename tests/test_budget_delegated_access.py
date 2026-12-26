"""Delegated full budget access for a household member (#413), over real HTTP and SQLite.

Synthetic accounts only: ``owner`` (provisioned budget owner), ``member`` (the delegate) and ``other``
(a second budget owner whose ledger must never leak).
"""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import delete, func, select

from hestia import alarm, api_contract, auth, authz, db, mcp_api, store_sql, web
from hestia.budget import (analytics_api, analytics_store, api, delegated_audit, device_token, ingress_credential,
                           payslip_api, receipt_api, receipt_bulk, receipt_reconcile, receipt_store,
                           receipt_transaction_search, views)
from hestia.budget.scheduler import BudgetScheduler
from hestia.budget.store import BudgetStore
from tests import test_budget_receipts as receipt_tests
from tests.app_startup import quiet_startup
from tests.test_budget_receipts import receipt_text
from tests.test_budget_store import configuration, prepare_selected, snapshot, transaction

SECRET = b"synthetic-delegated-budget-secret"
ORIGIN = "https://hestia.example"
OWNER_HASH = "SYNTHETIC-OWNER-ACCOUNT-HASH"
OTHER_HASH = "SYNTHETIC-OTHER-ACCOUNT-HASH"
FULL = ("budget.view", "budget.receipts.add", "budget.receipts.view", "budget.receipts.edit",
        "budget.receipts.match")
NEW = ".".join(str(part) for part in api_contract.DELEGATED_BUDGET_VERSION)
PREVIOUS = "0.{}.0".format(api_contract.DELEGATED_BUDGET_VERSION[1] - 1)
IDLE = api_contract.ALARM_IDLE_VERSION_LABEL
PRESENCE_ONLY = [alarm.PERMISSION_REPORT]
PERIOD = "2026-11"


class DelegatedBudgetHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "delegated.db"
        key = Path(temporary.name) / "rule.key"
        key.write_bytes(bytes(range(32)))
        key.chmod(0o600)
        for patch in (
            mock.patch.dict(os.environ, {
                "HESTIA_DB": str(self.path), "HESTIA_PERSIST": "sqlite", "HESTIA_BUDGET_HTTP_ENABLED": "1",
                "HESTIA_BUDGET_PUBLIC_ORIGIN": ORIGIN, "HESTIA_PUBLIC_ORIGIN": ORIGIN,
                device_token.FLAG: "1", analytics_api.FLAG: "1", payslip_api.FLAG: "1",
                device_token._RULE_KEY_FILE: str(key), "HESTIA_BUDGET_JOBS_ENABLED": "0",
                "HESTIA_BUDGET_POLLER_ENABLED": "0", "HESTIA_BUDGET_CONSENT_ENABLED": "0",
            }),
            mock.patch.object(web, "_AUTH_ENABLED", True), mock.patch.object(web, "_SESSION_SECRET", SECRET),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(db.reset_engine_cache)
        engine, self.sessions = db.init_db(self.path)
        store_sql.cutover_users(engine, {"owner": auth.hash_password("owner password"), "other": "unused"})
        store_sql.add_user("member", auth.hash_password("member password"), "operator", path=self.path)
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.activate_sessions_v2(path=self.path)
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
        config = configuration(accounts=(OWNER_HASH,), owner="owner")
        other = replace(config.connections[0], id="other-bank", owner="other", accounts=(OTHER_HASH,))
        config = replace(config, connections=(*config.connections, other))
        self.config = config
        store = BudgetStore(self.sessions)
        prepare_selected(store, config)
        far = web._now() + 31536000
        store.commit_snapshot("bank", snapshot(
            transaction("owner-entry", amount="100", remittance_information=["Synthetic owner shop"]),
            transaction("owner-older", amount="40", booking_date="2026-11-10"),
            account_hash=OWNER_HASH, valid_until=far))
        store.commit_snapshot("other-bank", snapshot(
            transaction("other-entry", amount="7", remittance_information=["Synthetic other shop"]),
            account_hash=OTHER_HASH, valid_until=far))
        with self.sessions() as session:
            accounts = list(session.scalars(select(db.BudgetAccount)))
        self.owner_account = next(row.id for row in accounts if row.owner == "owner")
        self.other_account = next(row.id for row in accounts if row.owner == "other")
        self.client = TestClient(TestServer(web.make_app(SimpleNamespace(audit_engine=None))))
        with quiet_startup():
            await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    # -- helpers -------------------------------------------------------------------------------

    def grant(self, *permissions, actor="member", owner="owner"):
        with self.sessions.begin() as session:
            for permission in permissions:
                session.add(db.PermissionGrant(username=actor, permission_id=permission, target_owner=owner))

    def revoke(self, permission, actor="member"):
        with self.sessions.begin() as session:
            session.execute(delete(db.PermissionGrant).where(
                db.PermissionGrant.username == actor, db.PermissionGrant.permission_id == permission))

    @staticmethod
    def cookie(user, *, version=None, origin=False):
        token = auth.make_session(user, now=web._now(), secret=SECRET, generation=0,
                                  purpose=auth.SESSION_PURPOSE_BROWSER)
        headers = {"Cookie": "hestia_session=" + token}
        if version is not None:
            headers["X-Hestia-Contract-Version"] = version
        if origin:
            headers["Origin"] = ORIGIN
        return headers

    @staticmethod
    def native(user):
        token = auth.make_session(user, now=web._now(), secret=SECRET, generation=0,
                                  purpose=auth.SESSION_PURPOSE_NATIVE)
        return {"Authorization": "Bearer " + token}

    @staticmethod
    def bearer(issued, version=None):
        headers = {"Authorization": "Bearer " + issued["token"]}
        if version is not None:
            headers["X-Hestia-Contract-Version"] = version
        return headers

    async def exchange(self, user="member", prior=None, status=200, version=NEW, presence_opt_in=None):
        body = {"device_name": "Vesta " + user} | ({} if prior is None else {"prior_token": prior})
        if presence_opt_in is not None:
            body["presence_opt_in"] = presence_opt_in
        headers = self.native(user) | ({} if version is None else {"X-Hestia-Contract-Version": version})
        response = await self.client.post(device_token.EXCHANGE_PATH, json=body, headers=headers)
        self.assertEqual(response.status, status, await response.text())
        return await response.json()

    async def get(self, path, headers, params=None):
        return await self.client.get(path, params=params, headers=headers)

    async def post(self, path, body, headers):
        return await self.client.post(path, json=body, headers=headers)

    def audit_rows(self, subject_type=delegated_audit.DELEGATED_READ):
        with self.sessions() as session:
            return [(row.owner, row.subject_id, row.action, json.loads(row.after_json))
                    for row in session.scalars(select(db.BudgetAnalyticsAudit).where(
                        db.BudgetAnalyticsAudit.subject_type == subject_type).order_by(db.BudgetAnalyticsAudit.id))]

    async def capabilities(self, user="member", version=NEW):
        response = await self.get("/api/me/capabilities", self.cookie(user, version=version))
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    # -- ADR section 6: a member without a grant sees nothing ----------------------------------

    async def test_member_without_grant_sees_nothing(self):
        member = self.cookie("member")
        for operation in ("connections", "accounts", "status", "balances", "transactions"):
            params = {"account_id": self.owner_account} if operation in ("balances", "transactions") else None
            response = await self.get(api.PREFIX + "/" + operation, member, params)
            self.assertEqual(response.status, 403, operation)
        response = await self.get(analytics_api.PREFIX + "/overview", member, {"period": PERIOD})
        self.assertEqual(response.status, 403)
        payload = await self.capabilities()
        self.assertIsNone(payload["delegated_budget"])
        self.assertIsNone(payload["delegated_receipts"])
        await self.exchange(status=403)
        self.assertEqual(self.audit_rows(), [])

    # -- positive: browser ledger, analytics and audit -----------------------------------------

    async def test_browser_delegate_reads_owner_ledger_masked_and_audited(self):
        self.grant(*FULL)
        member = self.cookie("member", version=api_contract.CONTRACT_VERSION)
        connections = await self.get(api.PREFIX + "/connections", member)
        self.assertEqual(connections.status, 200, await connections.text())
        body = await connections.json()
        api_contract.BudgetConnections.model_validate(body)
        self.assertEqual([item["id"] for item in body["connections"]], ["bank"])
        for flag in ("account_controls", "background_selection", "consent", "refresh"):
            self.assertIs(body["capabilities"][flag], False)
        self.assertIs(body["capabilities"]["stored_reads"], True)
        owner_view = await (await self.get(api.PREFIX + "/connections", self.cookie("owner"))).json()
        self.assertIs(owner_view["capabilities"]["account_controls"], True)
        BudgetStore(self.sessions).set_account_holder(
            "owner", self.owner_account, {"kind": "person", "name": "Anna"}, actor="operator")
        accounts = await (await self.get(api.PREFIX + "/accounts", member)).json()
        self.assertEqual([item["id"] for item in accounts["accounts"]], [self.owner_account])
        self.assertIsNone(accounts["accounts"][0]["kind_confirmed_by"])
        self.assertEqual(accounts["accounts"][0]["holder"], {"kind": "person", "name": "Anna"})
        status = await self.get(api.PREFIX + "/status", member)
        self.assertEqual(status.status, 200)
        balances = await self.get(api.PREFIX + "/balances", member, {"account_id": self.owner_account})
        self.assertEqual(balances.status, 200)
        listing = await self.get(api.PREFIX + "/transactions", member, {"account_id": self.owner_account})
        self.assertEqual(listing.status, 200)
        text = json.dumps(await listing.json())
        self.assertIn("Synthetic owner shop", text)
        self.assertNotIn("Synthetic other shop", text)
        # No cross-owner leak: the other owner's account is not reachable through the delegate.
        foreign = await self.get(api.PREFIX + "/transactions", member, {"account_id": self.other_account})
        self.assertEqual(foreign.status, 404)

        reads = {"overview": {"period": PERIOD}, "transactions": {"period": PERIOD}, "categories": None,
                 "rules": None, "transfers": {"period": PERIOD}, "recurring": None,
                 "spending-limits": {"period": PERIOD}, "mortgages": None,
                 "mortgage-reference-candidates": None, "quarantine": None, "forecast": None,
                 "monthly-budget": None, "monthly-budget/charts": None, "money": None, "money-flow": None,
                 "uncategorised": None}
        for operation, params in reads.items():
            response = await self.get(analytics_api.PREFIX + "/" + operation, member, params)
            self.assertEqual(response.status, 200, f"{operation}: {await response.text()}")
        flow = await (await self.get(analytics_api.PREFIX + "/money-flow", member, {"period": PERIOD})).json()
        self.assertEqual([item["account_id"] for item in flow["accounts"]], [self.owner_account])
        by_keys = await self.post(analytics_api.PREFIX + "/transactions-by-keys", {
            "row_keys": [self.owner_account + "/owner-entry"],
        }, {**member, "Origin": ORIGIN})
        self.assertEqual(by_keys.status, 200, await by_keys.text())

        rows = self.audit_rows()
        self.assertTrue(rows)
        self.assertEqual({(owner, actor) for owner, actor, _action, _after in rows}, {("owner", "member")})
        self.assertEqual({json.dumps(after, sort_keys=True) for *_rest, after in rows},
                         {json.dumps({"actor": "member", "via": "browser"}, sort_keys=True)})
        self.assertIn("connections", {action for _o, _a, action, _after in rows})
        self.assertIn("analytics/transactions", {action for _o, _a, action, _after in rows})
        self.assertIn("analytics/money", {action for _o, _a, action, _after in rows})
        self.assertIn("analytics/money-flow", {action for _o, _a, action, _after in rows})
        count = len(rows)
        await self.get(api.PREFIX + "/connections", member)
        self.assertEqual(len(self.audit_rows()), count)  # throttled inside the 60-second window
        await self.get(api.PREFIX + "/connections", self.cookie("owner"))
        self.assertEqual(len(self.audit_rows()), count)  # the owner's own reads are never audited

    async def test_browser_delegate_money_holder_requires_account_holder_contract(self):
        self.grant("budget.view")
        holder = {"kind": "person", "name": "Example person"}
        BudgetStore(self.sessions).set_account_holder("owner", self.owner_account, holder, actor="operator")
        for version in (None, api_contract.MONEY_VERSION_LABEL, api_contract.ACCOUNT_HOLDER_VERSION_LABEL):
            with self.subTest(version=version):
                member = self.cookie("member", version=version)
                listed = await self.get(api.PREFIX + "/accounts", member)
                self.assertEqual(listed.status, 200, await listed.text())
                listed_account, = (await listed.json())["accounts"]
                self.assertEqual(listed_account["id"], self.owner_account)

                response = await self.get(analytics_api.PREFIX + "/money", member)
                self.assertEqual(response.status, 200, await response.text())
                money = await response.json()
                api_contract.BudgetAnalyticsMoney.model_validate(money)
                money_account, = money["accounts"]
                self.assertEqual(money_account["account_id"], self.owner_account)
                if version == api_contract.ACCOUNT_HOLDER_VERSION_LABEL:
                    self.assertEqual(listed_account["holder"], holder)
                    self.assertEqual(money_account["holder"], holder)
                    self.assertEqual([group["holder"] for group in money["holders"]], [holder])
                else:
                    self.assertNotIn("holder", listed_account)
                    self.assertNotIn("holder", money_account)
                    self.assertNotIn("holders", money)

    async def test_display_resolver_uses_the_delegate_language(self):
        self.grant(*FULL)
        with self.sessions.begin() as session:
            session.add(db.UserSetting(username="member", locale="pl"))
        seen = []
        real = analytics_api.DisplayResolver

        def capture(session, owner, viewer):
            seen.append((owner, viewer))
            return real(session, owner, viewer)

        with mock.patch.object(analytics_api, "DisplayResolver", side_effect=capture):
            response = await self.get(analytics_api.PREFIX + "/categories", self.cookie("member"))
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(seen, [("owner", "member")])

    # -- ADR section 6: owner-only surfaces stay closed with every delegable grant ------------

    async def test_owner_only_routes_are_unreachable_for_a_full_delegate(self):
        self.grant(*FULL, "household.view")  # no budget.edit: every bookkeeping write stays closed too
        closed = {web._OWNER_ONLY, web._DEVICE_ADMIN, authz.PAYSLIPS_MANAGE, "budget.edit", "system.manage_users"}
        routes = sorted(route for route, requirement in web._ROUTE_REQUIREMENTS.items()
                        if requirement in closed and not mcp_api.gated_path(route[1]))
        self.assertIn(("GET", "/api/budget/limits"), routes)
        self.assertEqual(len([route for route in routes if route[1].startswith(analytics_api.PREFIX + "/")
                              and web._ROUTE_REQUIREMENTS[route] == "budget.edit"]), 20)
        with mock.patch.object(payslip_api, "parse_payslip_text", side_effect=AssertionError("parsed")):
            for method, path in routes:
                with self.subTest(method=method, path=path):
                    response = await self.client.request(method, path, json={},
                                                         headers=self.cookie("member", origin=True))
                    self.assertEqual(response.status, 403, await response.text())
        pair = await self.post(device_token.PAIR_PATH, {}, self.cookie("member", origin=True))
        self.assertEqual(pair.status, 403)
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(db.BudgetReceiptPairCode)), 0)
        payload = await self.capabilities()
        self.assertIsNone(payload["own_budget"])
        self.assertNotIn('"owner"', json.dumps(payload))
        self.assertEqual(payload["delegated_budget"]["permissions"], sorted(FULL))

    async def test_store_level_owner_only_reads_refuse_a_delegate(self):
        self.grant(*FULL)
        for operation in ("limits", "jobs"):
            with self.assertRaises(views.BudgetAccessDenied) as caught:
                api._read("member", operation, {}, SECRET, None)
            self.assertEqual(caught.exception.status, 403)
        with self.assertRaises(views.BudgetAccessDenied):
            analytics_api._read("member", "inbox", {"include_appointments": False}, SECRET)

    # -- ADR section 6: no ambiguity and no cross-owner leak ----------------------------------

    async def test_dual_targets_fail_closed(self):
        self.grant(*FULL)
        self.grant("budget.view", owner="other")  # out-of-band second target
        await self.assert_ambiguous()

    async def test_budget_owner_with_foreign_grant_fails_closed(self):
        self.grant(*FULL)
        with self.sessions.begin() as session:
            session.get(db.User, "member").budget_owner = True
        await self.assert_ambiguous()

    async def assert_ambiguous(self):
        response = await self.get(api.PREFIX + "/status", self.cookie("member"))
        self.assertEqual(response.status, 403)
        response = await self.get(analytics_api.PREFIX + "/categories", self.cookie("member"))
        self.assertEqual(response.status, 403)
        await self.exchange(status=403)
        self.assertIsNone((await self.capabilities())["delegated_budget"])
        with self.sessions() as session:
            self.assertIsNone(authz.resolve_budget_target(session, "member"))

    async def test_target_change_between_binding_and_read_fails_closed(self):
        self.grant(*FULL)
        real = views.BudgetHTTPStore.bind_viewer

        def bind_then_add_target(store, actor, **kwargs):
            owner = real(store, actor, **kwargs)
            self.grant("budget.view", owner="other")
            return owner

        with mock.patch.object(views.BudgetHTTPStore, "bind_viewer", bind_then_add_target):
            response = await self.get(api.PREFIX + "/status", self.cookie("member"))
        self.assertEqual(response.status, 403)

    # -- ADR section 6: cursors never cross actors ---------------------------------------------

    async def test_cursors_are_bound_to_the_actor(self):
        self.grant(*FULL)
        owner, member = self.cookie("owner"), self.cookie("member")
        ledger = {"account_id": self.owner_account, "limit": "1"}
        analytics = {"period": PERIOD, "limit": "1"}
        for path, params in ((api.PREFIX + "/transactions", ledger),
                             (analytics_api.PREFIX + "/transactions", analytics)):
            for minted_by, replayed_by in ((owner, member), (member, owner)):
                with self.subTest(path=path, minted_by=minted_by is owner):
                    first = await self.get(path, minted_by, params)
                    self.assertEqual(first.status, 200, await first.text())
                    cursor = (await first.json())["next_cursor"]
                    self.assertIsNotNone(cursor)
                    same = await self.get(path, minted_by, {**params, "cursor": cursor})
                    self.assertEqual(same.status, 200)
                    replay = await self.get(path, replayed_by, {**params, "cursor": cursor})
                    self.assertEqual(replay.status, 400)

    # -- native: exchange, reads, audit, masking, receipt links --------------------------------

    async def test_native_delegate_reads_are_audited_as_the_member(self):
        self.grant(*FULL)
        issued = await self.exchange()
        self.assertEqual((issued["scope"], issued["owner"], issued["actor"]), ("device", "owner", "member"))
        self.assertEqual(issued["owner_key"], device_token.owner_key(SECRET, "owner"))
        self.assertTrue({"budget.view", "budget.receipts.match"} <= set(issued["issued_permissions"]))
        token = self.bearer(issued, api_contract.CONTRACT_VERSION)
        for method, path in sorted(device_token.NATIVE_READ_ALLOWED):
            params = ({"period": PERIOD} if path.startswith(analytics_api.PREFIX)
                      and not path.endswith(("/categories", "/money")) else None)
            response = await self.client.request(method, path, params=params, headers=token)
            self.assertEqual(response.status, 200, f"{path}: {await response.text()}")
        page = await (await self.get(analytics_api.PREFIX + "/transactions", token,
                                     {"period": PERIOD, "limit": "1"})).json()
        self.assertIn("receipt", page["transactions"][0])
        replay = await self.get(analytics_api.PREFIX + "/transactions", self.bearer(await self.exchange("owner")),
                                {"period": PERIOD, "limit": "1", "cursor": page["next_cursor"]})
        self.assertEqual(replay.status, 400)
        rows = self.audit_rows()
        self.assertIn(("owner", "member", "analytics/transactions",
                       {"actor": "member", "via": "device", "token_id": issued["token_id"]}), rows)
        self.assertIn("status", {action for _o, _a, action, _after in rows})
        with self.sessions() as session:
            alert = session.scalar(select(db.BudgetAnalyticsAudit).where(
                db.BudgetAnalyticsAudit.subject_id == issued["token_id"],
                db.BudgetAnalyticsAudit.action == device_token.NEW_DEVICE_LOGIN))
            self.assertEqual((alert.owner, json.loads(alert.after_json)["actor"]), ("owner", "member"))

    async def test_view_only_delegate_gets_no_receipt_links(self):
        self.grant("budget.view", "budget.receipts.view")
        issued = await self.exchange()
        self.assertNotIn("budget.receipts.match", issued["issued_permissions"])
        params = {"period": PERIOD}
        for headers in (self.cookie("member", version=api_contract.CONTRACT_VERSION),
                        self.bearer(issued, api_contract.CONTRACT_VERSION)):
            response = await self.get(analytics_api.PREFIX + "/transactions", headers, params)
            self.assertEqual(response.status, 200, await response.text())
            self.assertTrue(all("receipt" not in item for item in (await response.json())["transactions"]))
        self.grant("budget.receipts.match")
        response = await self.get(analytics_api.PREFIX + "/transactions",
                                  self.cookie("member", version=api_contract.CONTRACT_VERSION), params)
        self.assertTrue(all("receipt" in item for item in (await response.json())["transactions"]))

    async def test_narrowed_grant_takes_effect_for_existing_tokens_and_browser(self):
        self.grant(*FULL)
        issued = await self.exchange()
        token = self.bearer(issued)
        self.assertEqual((await self.get(api.PREFIX + "/status", token)).status, 200)
        self.revoke("budget.view")
        self.assertEqual((await self.get(api.PREFIX + "/status", token)).status, 403)
        self.assertEqual((await self.get(api.PREFIX + "/status", self.cookie("member"))).status, 403)
        listing = await self.post(device_token.LIST_RECEIPTS_PATH, {}, token)
        self.assertEqual(listing.status, 200, await listing.text())
        with self.sessions() as session:
            row = session.get(db.BudgetReceiptDeviceToken, issued["token_id"])
            self.assertIsNone(row.revoked_at)
            self.assertNotIn("budget.view", json.loads(row.issued_permissions))

    async def test_in_transaction_device_recheck_after_ingress(self):
        self.grant(*FULL)
        issued = await self.exchange()
        real = views.BudgetHTTPStore.bind_viewer
        cases = {
            "narrowed": (lambda: self.revoke("budget.view"), 403),
            "revoked": (lambda: self.set_token(issued, revoked_at=web._now()), 401),
            "expired": (lambda: self.set_token(issued, expires_at=web._now() - 1), 401),
        }
        for name, (change, status) in cases.items():
            with self.subTest(case=name):
                def bind_then_change(store, actor, **kwargs):
                    owner = real(store, actor, **kwargs)
                    change()
                    return owner

                with mock.patch.object(views.BudgetHTTPStore, "bind_viewer", bind_then_change):
                    response = await self.get(api.PREFIX + "/status", self.bearer(issued))
                self.assertEqual(response.status, status, await response.text())
                if name == "narrowed":
                    self.grant("budget.view")
                self.set_token(issued, revoked_at=None, expires_at=web._now() + 3600,
                               issued_permissions=json.dumps(sorted(FULL)))

    def set_token(self, issued, **values):
        with self.sessions.begin() as session:
            row = session.get(db.BudgetReceiptDeviceToken, issued["token_id"])
            for key, value in values.items():
                setattr(row, key, value)

    def test_viewer_checks_refuse_foreign_or_mismatched_bindings(self):
        self.grant(*FULL)
        store = views.BudgetHTTPStore(self.sessions, cursor_secret=SECRET)
        store.bind_viewer("member", device_id="00000000-0000-4000-8000-000000000000", owner="owner")
        with self.assertRaises(views.BudgetAccessDenied) as missing, store._read("owner"):
            pass
        self.assertEqual(missing.exception.status, 401)
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_LEGACY
        legacy = views.BudgetHTTPStore(self.sessions, cursor_secret=SECRET)
        self.assertEqual(legacy.bind_viewer("member"), "member")
        legacy._viewer = "member"
        with self.assertRaises(views.BudgetAccessDenied) as foreign, legacy._read("owner"):
            pass
        self.assertEqual(foreign.exception.status, 403)

    # -- ADR section 3: rotation never widens; a fresh exchange does, with one owner notice ----

    async def test_rotation_never_widens_and_fresh_exchange_alerts_once(self):
        self.grant("budget.receipts.add", "budget.receipts.view", "budget.receipts.edit")
        narrow = await self.exchange()
        self.assertEqual(narrow["scope"], "receipts")
        self.grant("budget.view", "budget.receipts.match")
        rotated = await self.exchange(prior=narrow["token"])
        self.assertEqual(rotated["token_id"], narrow["token_id"])
        self.assertEqual(rotated["scope"], "receipts")
        self.assertNotIn("budget.view", rotated["issued_permissions"])
        self.assertEqual((await self.get(api.PREFIX + "/status", self.bearer(rotated))).status, 403)
        fresh = await self.exchange()
        self.assertEqual(fresh["scope"], "device")
        self.assertIn("budget.view", fresh["issued_permissions"])
        with self.sessions() as session:
            alerts = list(session.scalars(select(db.BudgetAnalyticsAudit).where(
                db.BudgetAnalyticsAudit.action == device_token.NEW_DEVICE_LOGIN)))
        self.assertEqual([(row.owner, row.subject_id) for row in alerts],
                         [("owner", narrow["token_id"]), ("owner", fresh["token_id"])])

    async def test_member_token_cannot_touch_the_owner_devices(self):
        self.grant(*FULL)
        owner_token = await self.exchange("owner")
        member_token = await self.exchange()
        revoke = await self.post(device_token.REVOKE_PATH, {"token_id": owner_token["token_id"]},
                                 self.bearer(member_token))
        self.assertEqual(revoke.status, 403)
        browser_revoke = await self.post(device_token.REVOKE_PATH, {"token_id": owner_token["token_id"]},
                                         self.cookie("member", origin=True))
        self.assertEqual(browser_revoke.status, 403)
        response = await self.client.post(device_token.EXCHANGE_PATH, json={
            "device_name": "Vesta", "prior_token": owner_token["token"],
        }, headers=self.native("member"))
        self.assertEqual(response.status, 409)
        self.assertEqual(await response.json(), {"error": {"code": "device_token_prior_invalid"}})
        login = await self.client.post(device_token.LOGIN_PATH, json={
            "username": "member", "password": "member password", "device_name": "Legacy",
        })
        self.assertEqual(login.status, 401)
        self.assertEqual((await login.json())["error"], "device_token_rejected")
        with self.sessions() as session:
            self.assertIsNone(session.get(db.BudgetReceiptDeviceToken, owner_token["token_id"]).revoked_at)
        users = await self.get("/api/users", self.cookie("member"))
        self.assertEqual(users.status, 403)
        store_sql.set_user_db("member", auth.hash_password("member new password"), path=self.path)
        self.assertEqual((await self.get(api.PREFIX + "/status", self.bearer(member_token))).status, 401)
        self.assertEqual((await self.get(api.PREFIX + "/status", self.bearer(owner_token))).status, 200)

    # -- positive: receipt matching as the delegate --------------------------------------------

    async def test_browser_and_native_delegate_match_receipts_with_human_audit(self):
        self.grant(*FULL)
        browser = {**self.cookie("member", version=api_contract.CONTRACT_VERSION, origin=True)}
        parsed = await self.post(device_token.PARSE_PATH, {"text": receipt_text()}, browser)
        self.assertEqual(parsed.status, 200, await parsed.text())
        draft = await parsed.json()
        search = await self.post(receipt_api.PREFIX + "/transaction-search", {"receipt_id": draft["receipt_id"]},
                                 browser)
        self.assertEqual(search.status, 200, await search.text())
        self.assertIn("items", await search.json())
        preview = await self.post(receipt_api.PREFIX + "/bulk-preview", {}, browser)
        self.assertEqual(preview.status, 200, await preview.text())
        match_rows = self.audit_rows(delegated_audit.MATCH_READ)
        self.assertEqual(match_rows, [("owner", "member", "transaction_search",
                                       {"actor": "member", "via": "browser"})])

        issued = await self.exchange()
        device = self.bearer(issued, api_contract.CONTRACT_VERSION)
        native = await self.post(device_token.PARSE_PATH, {"text": receipt_text(total="40")}, device)
        self.assertEqual(native.status, 200, await native.text())
        native_draft = await native.json()
        found = await self.post(device_token.TRANSACTION_SEARCH_PATH, {"receipt_id": native_draft["receipt_id"]},
                                device)
        self.assertEqual(found.status, 200, await found.text())
        with self.sessions() as session:
            create = session.scalar(select(db.BudgetAnalyticsAudit).where(
                db.BudgetAnalyticsAudit.subject_id == native_draft["receipt_id"],
                db.BudgetAnalyticsAudit.action == "create"))
            self.assertEqual(json.loads(create.after_json)["actor"], "member")
            self.assertEqual(json.loads(create.after_json)["token_id"], issued["token_id"])
            searched = session.scalar(select(db.BudgetAnalyticsAudit).where(
                db.BudgetAnalyticsAudit.action == "receipt_transaction_search"))
            self.assertEqual((searched.owner, json.loads(searched.after_json)),
                             ("owner", {"actor": "member", "device_name": None, "token_id": issued["token_id"]}))
            browser_create = session.scalar(select(db.BudgetAnalyticsAudit).where(
                db.BudgetAnalyticsAudit.subject_id == draft["receipt_id"],
                db.BudgetAnalyticsAudit.action == "create"))
            self.assertEqual(json.loads(browser_create.after_json)["actor"], "member")
            self.assertNotIn("token_id", json.loads(browser_create.after_json))

    async def test_reading_the_banks_texts_of_a_suggestion_is_audited(self):
        self.grant(*FULL)
        BudgetStore(self.sessions).commit_snapshot("bank", snapshot(
            transaction("owner-shop", amount="100", booking_date="2026-11-30",
                        remittance_information=[receipt_tests.PRIVATE_SHOP]),
            account_hash=OWNER_HASH, valid_until=web._now() + 31536000))
        current = api_contract.CONTRACT_VERSION

        def browser(user, version=current):
            return self.cookie(user, version=version, origin=True)

        async def parse(total, headers):
            response = await self.post(device_token.PARSE_PATH, {"text": receipt_text(total=total)}, headers)
            self.assertEqual(response.status, 200, await response.text())
            return await response.json()

        async def suggested(headers):
            return (await parse("100", headers))["candidates"]

        async def detail(receipt_id, headers):
            response = await self.get(receipt_api.PREFIX + "/detail", headers, {"receipt_id": receipt_id})
            self.assertEqual(response.status, 200, await response.text())
            return (await response.json())["candidates"]

        async def preview(headers):
            response = await self.post(receipt_api.PREFIX + "/bulk-preview", {}, headers)
            self.assertEqual(response.status, 200, await response.text())
            return (await response.json())["rows"]

        # Nothing of the bank is shown, or the owner reads it in their own browser.
        self.assertEqual(await preview(browser("member")), [])
        unmatched = await parse("77", browser("member"))
        self.assertEqual(unmatched["candidates"], [])
        older = await parse("100", browser("member", "0.113.0"))
        self.assertTrue(older["candidates"])
        unmatched, matched = unmatched["receipt_id"], older["receipt_id"]
        self.assertEqual(await detail(unmatched, browser("member")), [])
        self.assertTrue(await detail(matched, browser("member", "0.113.0")))
        self.assertTrue(await detail(matched, browser("owner")))
        self.assertTrue(await preview(browser("owner")))
        self.assertEqual(self.audit_rows(delegated_audit.MATCH_READ), [])

        issued, own = await self.exchange(), await self.exchange("owner")
        expected = []
        for read, actor, operation, details in (
            (lambda: detail(matched, browser("member")), "member", "detail", {"via": "browser"}),
            (lambda: preview(browser("member")), "member", "bulk_preview", {"via": "browser"}),
            (lambda: detail(matched, self.bearer(issued, current)), "member", "detail",
             {"via": "device", "token_id": issued["token_id"]}),
            (lambda: detail(matched, self.bearer(own, current)), "owner", "detail",
             {"via": "device", "token_id": own["token_id"]}),
            # These come last: a second draft with the same amount makes the bulk preview ambiguous.
            (lambda: suggested(browser("member")), "member", "parse_text", {"via": "browser"}),
            (lambda: suggested(self.bearer(issued, current)), "member", "parse_text",
             {"via": "device", "token_id": issued["token_id"]}),
        ):
            expected.append(("owner", actor, operation, {"actor": actor, **details}))
            for _ in range(2):  # the second read within a minute adds nothing
                self.assertTrue(await read())
                self.assertEqual(self.audit_rows(delegated_audit.MATCH_READ), expected)
        self.assertTrue(await suggested(browser("owner")))
        self.assertEqual(self.audit_rows(delegated_audit.MATCH_READ), expected)

    async def test_bulk_preview_counts_only_the_delegate_drafts_as_its_own(self):
        self.grant(*FULL)
        store = receipt_bulk.ReceiptBulkPreview(self.sessions, clock=web._now, cursor_secret=SECRET, actor="member")
        self.assertEqual(store.bulk_preview("member"), {"rows": [], "truncated": False})
        self.assertEqual(store._session_actor, "member")

    # -- ADR section 4: negotiated wire additions; old clients see nothing new -----------------

    async def test_capabilities_and_features_are_negotiated(self):
        self.grant(*FULL)
        for version in (None, PREVIOUS, "garbage", "9.0.0"):
            with self.subTest(version=version):
                payload = await self.capabilities(version=version)
                self.assertNotIn("delegated_budget", payload)
                api_contract.MeCapabilities.model_validate(payload)
        payload = await self.capabilities()
        self.assertEqual(payload["delegated_budget"], {
            "permissions": sorted(FULL), "can_view": True, "can_use_receipts": True,
        })
        self.assertEqual(payload["delegated_receipts"]["permissions"], sorted(set(FULL) - {"budget.view"}))
        api_contract.MeCapabilities.model_validate(payload)
        self.assertIsNone((await self.capabilities("owner"))["delegated_budget"])
        with mock.patch.dict(os.environ, {"HESTIA_BUDGET_HTTP_ENABLED": "0"}):
            disabled = (await self.capabilities())["delegated_budget"]
        self.assertEqual((disabled["can_view"], disabled["can_use_receipts"]), (False, False))
        self.revoke("budget.view")
        self.assertEqual((await self.capabilities())["delegated_budget"]["can_view"], False)
        for version, expected in ((None, None), (PREVIOUS, None), (NEW, True)):
            headers = {} if version is None else {"X-Hestia-Contract-Version": version}
            features = await (await self.client.get("/api/auth/features", headers=headers)).json()
            self.assertEqual(features.get("budget_delegated_read"), expected)
            api_contract.AuthFeatures.model_validate(features)

    async def test_anonymous_capabilities_carry_a_null_delegated_budget_when_negotiated(self):
        with mock.patch.object(web, "_AUTH_ENABLED", False):
            plain = await (await self.client.get("/api/me/capabilities")).json()
            negotiated = await (await self.client.get(
                "/api/me/capabilities", headers={"X-Hestia-Contract-Version": NEW})).json()
        self.assertNotIn("delegated_budget", plain)
        self.assertIsNone(negotiated["delegated_budget"])

    async def test_owner_device_list_names_the_actor_only_when_negotiated(self):
        self.grant(*FULL)
        member_token = await self.exchange()
        owner_token = await self.exchange("owner")
        for version, expected in ((None, None), (PREVIOUS, None), ("garbage", None),
                                  (NEW, {member_token["token_id"]: "member", owner_token["token_id"]: "owner"})):
            with self.subTest(version=version):
                response = await self.post(device_token.LIST_PATH, {}, self.cookie("owner", version=version,
                                                                                    origin=True))
                self.assertEqual(response.status, 200, await response.text())
                listed = await response.json()
                for item in listed:
                    api_contract.BudgetReceiptDeviceToken.model_validate(item)
                if expected is None:
                    self.assertTrue(all("actor" not in item for item in listed))
                else:
                    self.assertEqual({item["token_id"]: item["actor"] for item in listed}, expected)
        member_list = await self.post(device_token.LIST_PATH, {}, self.cookie("member", version=NEW, origin=True))
        self.assertEqual(member_list.status, 403)

    # -- Codex r1: one request-binding choke point (#413) --------------------------------------

    async def test_exchange_refuses_a_session_logged_out_under_the_issuance_lock(self):
        self.grant(*FULL)
        headers = self.native("member")
        envelope = auth.decode_session(headers["Authorization"][len("Bearer "):], now=web._now(), secret=SECRET)
        real = web._session_credential_current

        def current_then_logged_out(ctx):
            result = real(ctx)  # the ingress check passes; the logout lands before the issuance lock
            store_sql.revoke_sessions([(envelope.jti, "member", web._now() + 3600)], now=web._now(), path=self.path)
            return result

        with mock.patch.object(web, "_session_credential_current", side_effect=current_then_logged_out):
            response = await self.client.post(device_token.EXCHANGE_PATH, json={"device_name": "Vesta"},
                                               headers=headers)
        self.assertEqual(response.status, 401, await response.text())
        self.assertEqual(await response.json(), {"error": {"code": "native_session_required"}})
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(db.BudgetReceiptDeviceToken)), 0)

    async def test_status_omits_request_limits_and_their_freshness_effect_for_delegates(self):
        self.grant(*FULL)
        with self.sessions.begin() as session:
            connection = session.get(db.BudgetConnection, "bank")
            session.add(db.BudgetRequestLimit(scope="connection", key=connection.id, next_attempt=web._now() + 7200,
                                              retry_at=web._now() + 7200, suspended=True))
        owner = await (await self.get(api.PREFIX + "/status", self.cookie("owner"))).json()
        self.assertIs(owner["status"][0]["request_limits"]["suspended"], True)
        owner_component = owner["status"][0]["accounts"][0]["components"]["transactions"]
        self.assertEqual((owner_component["state"], owner_component["suspended"]), ("blocked", True))
        issued = await self.exchange()
        for headers in (self.cookie("member"), self.bearer(issued)):
            response = await self.get(api.PREFIX + "/status", headers)
            self.assertEqual(response.status, 200, await response.text())
            body = await response.json()
            api_contract.BudgetStatus.model_validate(body)
            connection = body["status"][0]
            self.assertNotIn("request_limits", connection)
            for component in connection["accounts"][0]["components"].values():
                self.assertEqual((component["suspended"], component["retry_at"]), (False, None))
                self.assertNotEqual(component["state"], "blocked")
                self.assertLess(component["next_attempt"], web._now() + 3600)
            overview = await (await self.get(analytics_api.PREFIX + "/overview", headers, {"period": PERIOD})).json()
            self.assertNotIn('"suspended": true', json.dumps(overview))
        member = self.cookie("member")  # native tokens never read accounts or balances
        accounts = await (await self.get(api.PREFIX + "/accounts", member)).json()
        self.assertIs(accounts["accounts"][0]["components"]["balances"]["suspended"], False)
        balances = await (await self.get(api.PREFIX + "/balances", member, {"account_id": self.owner_account})).json()
        self.assertIsNone(balances["freshness"]["retry_at"])
        owner_balances = await (await self.get(api.PREFIX + "/balances", self.cookie("owner"),
                                               {"account_id": self.owner_account})).json()
        self.assertIsNotNone(owner_balances["freshness"]["retry_at"])
        limits = await self.get(api.PREFIX + "/limits", self.cookie("member"))
        self.assertEqual(limits.status, 403)

    async def test_rotated_device_token_is_refused_in_flight(self):
        self.grant(*FULL)
        issued = await self.exchange()
        real_bind, real_run = views.BudgetHTTPStore.bind_viewer, receipt_api._run
        rotated = []

        def rotate(token):
            rotated.append(device_token.open_store(session_secret=SECRET).exchange(
                "member", "Vesta member", token, generation=0, delegated=True))

        def bind_then_rotate(store, actor, **kwargs):
            owner = real_bind(store, actor, **kwargs)
            rotate(issued["token"])
            return owner

        with mock.patch.object(views.BudgetHTTPStore, "bind_viewer", bind_then_rotate):
            response = await self.get(api.PREFIX + "/status", self.bearer(issued))
        self.assertEqual(response.status, 401, await response.text())
        self.assertEqual((await response.json())["error"], "device_token_invalid")
        self.assertEqual(rotated[0]["token_id"], issued["token_id"])  # same row, new HMAC

        current = rotated[0]

        def rotate_then_run(*args, **kwargs):  # after ingress, before the store transaction
            rotate(current["token"])
            return real_run(*args, **kwargs)

        with mock.patch.object(receipt_api, "_run", side_effect=rotate_then_run):
            response = await self.post(device_token.LIST_RECEIPTS_PATH, {}, self.bearer(current))
        self.assertEqual(response.status, 401, await response.text())
        self.assertEqual((await self.get(api.PREFIX + "/status", self.bearer(rotated[1]))).status, 200)

    def replace_target(self):
        """Move the member's sole grant from ``owner`` to ``other`` (a sole-target replacement)."""
        with self.sessions.begin() as session:
            session.execute(delete(db.PermissionGrant).where(db.PermissionGrant.username == "member"))
            for permission in FULL:
                session.add(db.PermissionGrant(username="member", permission_id=permission, target_owner="other"))

    async def test_browser_target_replaced_after_ingress_never_switches_ledgers(self):
        self.grant(*FULL)
        member = self.cookie("member", origin=True)
        parsed = await self.post(device_token.PARSE_PATH, {"text": receipt_text()}, member)
        self.assertEqual(parsed.status, 200, await parsed.text())
        real_bind, real_run = views.BudgetHTTPStore.bind_viewer, receipt_api._run

        def replace_then_bind(store, actor, **kwargs):
            self.replace_target()
            return real_bind(store, actor, **kwargs)

        def replace_then_run(*args, **kwargs):
            self.replace_target()
            return real_run(*args, **kwargs)

        cases = (
            (views.BudgetHTTPStore, "bind_viewer", replace_then_bind,
             lambda: self.get(api.PREFIX + "/transactions", member, {"account_id": self.other_account})),
            (views.BudgetHTTPStore, "bind_viewer", replace_then_bind,
             lambda: self.get(analytics_api.PREFIX + "/transactions", member, {"period": PERIOD})),
            (receipt_api, "_run", replace_then_run,
             lambda: self.post(device_token.LIST_RECEIPTS_PATH, {}, member)),
        )
        for owner_class, name, patched, request in cases:
            with self.subTest(route=name), mock.patch.object(owner_class, name, patched):
                response = await request()
                self.assertEqual(response.status, 403, await response.text())
                self.assertEqual(await response.json(), {"ok": False, "error": "budget_forbidden"})
            with self.sessions.begin() as session:
                session.execute(delete(db.PermissionGrant).where(db.PermissionGrant.username == "member"))
            self.grant(*FULL)
        # Without the race, the replaced grant reads the new ledger and only that one.
        self.replace_target()
        listing = await self.get(api.PREFIX + "/transactions", member, {"account_id": self.other_account})
        self.assertEqual(listing.status, 200, await listing.text())
        self.assertNotIn("Synthetic owner shop", await listing.text())

    async def test_delegated_audit_rechecks_the_binding_before_release(self):
        self.grant(*FULL)
        member = self.cookie("member")
        real = api.record_delegated_read
        changes = {
            "grant revoked": (lambda: self.revoke("budget.view"), 403, lambda: self.grant("budget.view")),
            "session revoked": (lambda: store_sql.set_user_db("member", auth.hash_password("rotated password"),
                                                              path=self.path), 401, None),
        }
        for throttled in (False, True):
            for name, (change, status, restore) in changes.items():
                if throttled:  # warm the SAME operation: a row from the last minute exists, the throttle hit
                    warm = await self.get(api.PREFIX + "/transactions", self.cookie("member"),
                                          {"account_id": self.owner_account})
                    self.assertEqual(warm.status, 200)
                before = self.audit_rows()
                self.assertEqual(bool(before), throttled)
                if throttled:
                    self.assertEqual([action for _o, _a, action, _after in before], ["transactions"])

                def change_then_record(*args, change=change, **kwargs):
                    change()
                    return real(*args, **kwargs)

                with self.subTest(throttled=throttled, change=name), \
                        mock.patch.object(api, "record_delegated_read", side_effect=change_then_record):
                    response = await self.get(api.PREFIX + "/transactions", self.cookie("member"),
                                              {"account_id": self.owner_account})
                    self.assertEqual(response.status, status, await response.text())
                    self.assertNotIn("Synthetic owner shop", await response.text())
                    self.assertEqual(self.audit_rows(), before)
                if restore is not None:
                    restore()
                else:
                    with self.sessions.begin() as session:
                        session.get(db.User, "member").credential_generation = 0
                with self.sessions.begin() as session:
                    session.execute(delete(db.BudgetAnalyticsAudit))
        del member
        issued = await self.exchange()
        device = self.bearer(issued, api_contract.CONTRACT_VERSION)
        draft = await (await self.post(device_token.PARSE_PATH, {"text": receipt_text()}, device)).json()

        real_transaction = receipt_api.ReceiptTransactionSearch.transaction

        def revoke_then_audit(store, *args, **kwargs):  # the search read is done; the audit opens next
            self.revoke("budget.receipts.match")
            return real_transaction(store, *args, **kwargs)

        with mock.patch.object(receipt_api.ReceiptTransactionSearch, "transaction", revoke_then_audit):
            response = await self.post(device_token.TRANSACTION_SEARCH_PATH, {"receipt_id": draft["receipt_id"]},
                                       device)
        self.assertIn(response.status, (401, 403), await response.text())
        self.assertNotIn("items", await response.json())

    async def test_receipt_search_cursors_never_replay_across_actors(self):
        self.grant(*FULL)
        with self.sessions.begin() as session:
            session.get(db.User, "member").budget_owner = False
        owner_issued, member_issued = await self.exchange("owner"), await self.exchange()
        owner_browser = self.cookie("owner", version=api_contract.CONTRACT_VERSION, origin=True)
        member_browser = self.cookie("member", version=api_contract.CONTRACT_VERSION, origin=True)
        parsed = await self.post(device_token.PARSE_PATH, {"text": receipt_text(total="70")}, owner_browser)
        search = {"receipt_id": (await parsed.json())["receipt_id"], "amount_min": "1", "amount_max": "1000",
                  "wide": True}
        routes = (
            (receipt_api.PREFIX + "/transaction-search", owner_browser, member_browser),
            (device_token.TRANSACTION_SEARCH_PATH, self.bearer(owner_issued, api_contract.CONTRACT_VERSION),
             self.bearer(member_issued, api_contract.CONTRACT_VERSION)),
        )
        for path, minted_by, replayed_by in routes:
            for first, second in ((minted_by, replayed_by), (replayed_by, minted_by)):
                with self.subTest(path=path, minted_by_owner=first is minted_by):
                    page = await self.post(path, {**search, "limit": 1}, first)
                    self.assertEqual(page.status, 200, await page.text())
                    cursor = (await page.json())["next_cursor"]
                    self.assertIsNotNone(cursor)
                    same = await self.post(path, {**search, "limit": 1, "cursor": cursor}, first)
                    self.assertEqual(same.status, 200, await same.text())
                    replay = await self.post(path, {**search, "limit": 1, "cursor": cursor}, second)
                    self.assertEqual(replay.status, 400, await replay.text())

    async def test_expected_actor_header_applies_to_browser_sessions_only(self):
        self.grant(*FULL)
        issued = await self.exchange()
        member_tag = {"X-Hestia-Expected-Actor": api.actor_digest("member")}
        native = await self.get(api.PREFIX + "/status", {**self.bearer(issued), **member_tag})
        self.assertEqual(native.status, 200, await native.text())
        receipts = await self.post(device_token.LIST_RECEIPTS_PATH, {}, {**self.bearer(issued), **member_tag})
        self.assertEqual(receipts.status, 200, await receipts.text())
        browser = await self.get(api.PREFIX + "/status", {**self.cookie("member"), **member_tag})
        self.assertEqual(browser.status, 200)
        stale = await self.get(api.PREFIX + "/status",
                               {**self.cookie("member"), "X-Hestia-Expected-Actor": api.actor_digest("owner")})
        self.assertEqual(stale.status, 409)
        with mock.patch.object(api, "expected_actor_matches", side_effect=[True, False]):  # ingress, then handler
            changed = await self.get(api.PREFIX + "/status", self.cookie("member"))
        self.assertEqual((changed.status, (await changed.json())["error"]), (409, "budget_actor_changed"))

    async def test_browser_receipt_writes_name_the_human_and_delegate_deletes_leave_an_event(self):
        self.grant(*FULL)
        owner = self.cookie("owner", origin=True)
        parsed = await (await self.post(device_token.PARSE_PATH, {"text": receipt_text()}, owner)).json()
        confirmed = await self.post(device_token.CONFIRM_PATH, receipt_tests.confirm_values(parsed), owner)
        self.assertEqual(confirmed.status, 200, await confirmed.text())
        with self.sessions() as session:
            actions = {row.action: json.loads(row.after_json) for row in session.scalars(
                select(db.BudgetAnalyticsAudit).where(db.BudgetAnalyticsAudit.subject_id == parsed["receipt_id"]))}
        self.assertEqual((actions["create"]["actor"], actions["confirm"]["actor"]), ("owner", "owner"))
        self.assertNotIn("token_id", actions["confirm"])

        member = self.cookie("member", origin=True)
        draft = await (await self.post(device_token.PARSE_PATH, {"text": receipt_text(total="12")}, member)).json()
        deleted = await self.post(device_token.DELETE_PATH, {
            "receipt_id": draft["receipt_id"], "expected_version": draft["version"]}, member)
        self.assertEqual(deleted.status, 200, await deleted.text())
        events = self.audit_rows(receipt_store.DELEGATED_DELETE)
        self.assertEqual(events, [("owner", "member", "receipt_delete", {"actor": "member", "via": "browser"})])
        self.assertNotIn(draft["receipt_id"], json.dumps(events))
        own = await (await self.post(device_token.PARSE_PATH, {"text": receipt_text(total="13")}, owner)).json()
        await self.post(device_token.DELETE_PATH, {"receipt_id": own["receipt_id"],
                                                   "expected_version": own["version"]}, owner)
        self.assertEqual(len(self.audit_rows(receipt_store.DELEGATED_DELETE)), 1)  # the owner's own delete adds none

    async def test_unnegotiated_capabilities_are_byte_identical_with_the_new_grants(self):
        async def raw(version):
            response = await self.get("/api/me/capabilities", self.cookie("member", version=version))
            return await response.read()

        self.grant("budget.receipts.add", "budget.receipts.view")
        before = {version: await raw(version) for version in (None, PREVIOUS)}
        self.grant("budget.view", "budget.receipts.match")
        for version, body in before.items():
            with self.subTest(version=version):
                self.assertEqual(await raw(version), body)
        self.assertEqual(json.loads(before[None])["delegated_receipts"]["permissions"],
                         ["budget.receipts.add", "budget.receipts.view"])
        self.assertEqual((await self.capabilities())["delegated_receipts"]["permissions"],
                         ["budget.receipts.add", "budget.receipts.match", "budget.receipts.view"])
        with self.sessions.begin() as session:
            session.execute(delete(db.PermissionGrant).where(db.PermissionGrant.username == "member"))
        self.grant("budget.receipts.match")  # match alone was self-only, so no legacy target at all
        self.assertIsNone(json.loads(await raw(PREVIOUS))["delegated_receipts"])
        self.assertEqual((await self.capabilities())["delegated_receipts"]["permissions"],
                         ["budget.receipts.match", "budget.receipts.view"])

    # -- ADR section 6, independent of production route classification ----------------------

    ADR_OWNER_ONLY = (
        ("GET", "/api/budget/consent/status"), ("GET", "/api/budget/consent/pending"),
        ("GET", "/api/budget/consent/reconcile"), ("GET", "/api/budget/consent/renewal-reminders"),
        ("POST", "/api/budget/consent/start"), ("POST", "/api/budget/consent/complete"),
        ("POST", "/api/budget/consent/cancel"),
        ("POST", "/api/budget/connection-state"), ("POST", "/api/budget/account-selection"),
        ("POST", "/api/budget/background-selection"), ("POST", "/api/budget/account-kind"),
        ("POST", "/api/budget/account-holder"),
        ("POST", "/api/budget/account-credit-limit"), ("POST", "/api/budget/refresh"),
        ("GET", "/api/budget/jobs"), ("GET", "/api/budget/limits"),
        ("GET", "/api/budget/receipts/gmail-status"), ("POST", "/api/budget/receipts/gmail-grant"),
        ("POST", "/api/budget/receipts/gmail-revoke"), ("POST", "/api/budget/receipts/gmail-sync"),
        ("POST", "/api/budget/payslips/list"), ("GET", "/api/budget/payslips/detail"),
        ("POST", "/api/budget/payslips/parse-text"), ("POST", "/api/budget/payslips/parse-pdf"),
        ("POST", "/api/budget/payslips/confirm"), ("POST", "/api/budget/payslips/delete"),
        ("POST", "/api/budget/payslips/link"), ("POST", "/api/budget/payslips/unlink"),
        ("POST", "/api/budget/payslips/link-candidates"),
        ("POST", "/api/budget/receipts/device-token/pair-code"),
        ("POST", "/api/budget/receipts/device-token/pair-code-cancel"),
        ("POST", "/api/budget/receipts/device-token/list"),
        ("POST", "/api/budget/receipts/device-token/revoke"),
        ("GET", "/api/budget/analytics/inbox"), ("POST", "/api/budget/analytics/inbox-mark"),
        ("GET", "/api/users"), ("POST", "/api/users"), ("POST", "/api/users/role"),
        ("POST", "/api/users/disabled"), ("POST", "/api/users/reset-password"),
        ("GET", "/api/users/grants"), ("POST", "/api/users/grants"),
    )

    async def test_adr_owner_only_list_is_closed_to_cookies_and_real_member_device_tokens(self):
        self.grant(*FULL, "household.view")
        issued = await self.exchange()
        self.assertIn("budget.view", issued["issued_permissions"])
        registered = {(route.method, route.resource.canonical) for route in self.client.app.router.routes()
                      if route.resource is not None}
        for route in self.ADR_OWNER_ONLY:
            self.assertIn(route, registered)
        version = {"X-Hestia-Contract-Version": api_contract.CONTRACT_VERSION}
        with mock.patch.object(payslip_api, "parse_payslip_text", side_effect=AssertionError("parsed")):
            for method, path in self.ADR_OWNER_ONLY:
                for carrier, headers in (("cookie", self.cookie("member", origin=True)),
                                         ("device", self.bearer(issued))):
                    with self.subTest(method=method, path=path, carrier=carrier):
                        response = await self.client.request(method, path, json={}, headers=headers | version)
                        self.assertIn(response.status, (401, 403), await response.text())
                        self.assertNotIn("Synthetic", await response.text())
        with self.sessions() as session:
            token = session.get(db.BudgetReceiptDeviceToken, issued["token_id"])
            self.assertIsNone(token.revoked_at)  # a refused device stays the member's own, unrevoked
            self.assertEqual(session.scalar(select(func.count()).select_from(db.BudgetReceiptPairCode)), 0)


    async def test_legacy_policy_phase_binding_keeps_the_self_owner_rules(self):
        issued = await self.exchange("owner")
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_LEGACY
        session_credential = ingress_credential.IngressCredential(username="owner", generation=0, owner="owner")
        device_credential = ingress_credential.IngressCredential(
            username="owner", generation=None, owner="owner", device_id=issued["token_id"],
            credential_hmac=device_token._session_mac(SECRET, device_token._DEVICE_TOKEN_DOMAIN, issued["token"]))
        with self.sessions() as session:
            for credential in (session_credential, device_credential):
                with self.subTest(device=credential.device_id is not None), ingress_credential.bound(credential):
                    ingress_credential.verify_request_binding(session, "owner", "budget.receipts.add")
            row = session.get(db.BudgetReceiptDeviceToken, issued["token_id"])
            self.assertTrue(authz.LEGACY_RECEIPT_PERMISSIONS <= device_token.live_permissions(session, row))
            with ingress_credential.bound(replace(session_credential, username="member")):
                ingress_credential.verify_request_binding(session, "owner")  # no permission asked
                with self.assertRaises(views.BudgetAccessDenied) as denied:  # legacy: no foreign ledger at all
                    ingress_credential.verify_request_binding(session, "owner", "budget.view")
                self.assertEqual(denied.exception.status, 403)
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
        self.replace_target()  # bound to owner at ingress; the snapshot now resolves to other
        with self.sessions() as session, ingress_credential.bound(replace(session_credential, username="member")):
            with self.assertRaises(views.BudgetAccessDenied) as moved:
                ingress_credential.verify_request_binding(session, "owner", "budget.view")
            self.assertEqual(moved.exception.status, 403)

    # -- Codex r2 (#413) ----------------------------------------------------------------------

    async def test_old_exchanges_do_not_enroll_for_presence(self):
        self.grant(*FULL)
        for actor, version in (("owner", None), ("member", NEW), ("member", api_contract.CONTRACT_VERSION)):
            with self.subTest(actor=actor, version=version):
                issued = await self.exchange(actor, version=version)
                self.assertNotIn(alarm.PERMISSION_REPORT, issued["issued_permissions"])
                with self.sessions() as session:
                    self.assertIsNone(session.get(db.AlarmPresence, issued["token_id"]))

    async def _presence_scoped_device(self):
        self.grant(*FULL)
        issued = await self.exchange()
        # Seed an already enrolled credential, independent of how opt-in is negotiated.
        with self.sessions.begin() as session:
            row = session.get(db.BudgetReceiptDeviceToken, issued["token_id"])
            row.issued_permissions = json.dumps(sorted((*FULL, alarm.PERMISSION_REPORT)))
            alarm.enroll_device(session, "member", row.id)
        return issued

    async def test_receipt_write_preserves_presence_scope(self):
        issued = await self._presence_scoped_device()
        device = self.bearer(issued, api_contract.CONTRACT_VERSION)
        parsed = await self.post(device_token.PARSE_PATH, {"text": receipt_text()}, device)
        self.assertEqual(parsed.status, 200, await parsed.text())
        reported = await self.post(alarm.PATH_PRESENCE, {"state": "away"}, device)
        self.assertEqual(reported.status, 200, await reported.text())
        with self.sessions() as session:
            presence = session.get(db.AlarmPresence, issued["token_id"])
            self.assertEqual((presence.username, presence.state), ("member", "away"))

    async def test_receipt_write_unenrolls_presence_withdrawn_after_ingress(self):
        issued = await self._presence_scoped_device()
        parse_text = receipt_store.BudgetReceiptStore.parse_text

        def withdraw_then_parse(store, *args, **kwargs):
            self.revoke(alarm.PERMISSION_REPORT)
            return parse_text(store, *args, **kwargs)

        with mock.patch.object(receipt_store.BudgetReceiptStore, "parse_text", withdraw_then_parse):
            parsed = await self.post(device_token.PARSE_PATH, {"text": receipt_text()}, self.bearer(issued))
        self.assertEqual(parsed.status, 200, await parsed.text())
        with self.sessions() as session:
            row = session.get(db.BudgetReceiptDeviceToken, issued["token_id"])
            self.assertEqual(json.loads(row.issued_permissions), sorted(FULL))
            self.assertIsNone(session.get(db.AlarmPresence, row.id))
            self.assertEqual(session.scalars(select(db.Audit.detail).where(
                db.Audit.action == alarm.AUDIT_AUTO_IDLE)).all(), ["no_device"])

    async def test_unnegotiated_rotation_withdraws_scope_and_enrollment(self):
        issued = await self._presence_scoped_device()
        narrowed = await self.exchange(prior=issued["token"], version=None)
        self.assertEqual(narrowed["token_id"], issued["token_id"])
        self.assertNotIn(alarm.PERMISSION_REPORT, narrowed["issued_permissions"])
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmPresence, narrowed["token_id"]))

    # -- an owner's revoke and the member's presence (#457) -------------------------------------

    async def _revoke(self, issued, user="owner", version=IDLE):
        response = await self.post(device_token.REVOKE_PATH, {"token_id": issued["token_id"]},
                                   self.cookie(user, version=version, origin=True))
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    def _device_state(self, issued):
        """(issued permissions, revoked, enrolled)"""
        with self.sessions() as session:
            row = session.get(db.BudgetReceiptDeviceToken, issued["token_id"])
            return (json.loads(row.issued_permissions), row.revoked_at is not None,
                    session.get(db.AlarmPresence, row.id) is not None)

    def _sign_in_again(self, issued):
        """As a sign-in after the owner's revoke would, let the member have a new device (#470)."""
        self.set_token(issued, owner_revoked_at=None)

    async def _listed(self, user="owner"):
        response = await self.post(device_token.LIST_PATH, {}, self.cookie(user, origin=True))
        self.assertEqual(response.status, 200, await response.text())
        return [row["token_id"] for row in await response.json()]

    async def _kept_presence_device(self):
        self.revoke(alarm.PERMISSION_CONTROL, actor="owner")
        self.grant(*FULL, device_token.EDIT_PERMISSION)
        issued = await self.exchange(version=IDLE, presence_opt_in=True)
        self.assertEqual(issued["issued_permissions"], sorted((*FULL, device_token.EDIT_PERMISSION, *PRESENCE_ONLY)))
        self.assertEqual(await self._revoke(issued), {"ok": True, "presence_kept": True})
        self.assertEqual(self._device_state(issued), (PRESENCE_ONLY, False, True))
        return issued

    async def test_the_owner_sees_which_token_ended_and_that_a_newer_one_still_works(self):
        current = api_contract.DEVICE_ENDED_VERSION_LABEL
        self.grant(*FULL)

        async def listed(version=current):
            response = await self.post(device_token.LIST_PATH, {}, self.cookie("owner", version=version, origin=True))
            rows = await response.json()
            for row in rows:
                api_contract.BudgetReceiptDeviceToken.model_validate(row)
            return {row["token_id"]: row.get("ended") for row in rows}

        async def replaced(issued):
            outcome = await self._revoke(issued, version=current)
            api_contract.BudgetReceiptDeviceRevokeResult.model_validate(outcome)
            self._sign_in_again(issued)
            return outcome["replacement_active"]

        async def renewed(issued):
            self.set_token(issued, expires_at=web._now() - 1)
            return await self.exchange(prior=issued["token"], version=current, presence_opt_in=True)

        phone = await self.exchange(version=current, presence_opt_in=True)
        newer = await renewed(phone)
        self.assertEqual(await listed(), {phone["token_id"]: True, newer["token_id"]: False})
        self.assertEqual(await listed("0.135.0"), {phone["token_id"]: None, newer["token_id"]: None})
        # The page was read before the phone renewed: revoking the old token must not look like the end of its access.
        self.assertIs(await replaced(phone), True)
        self.assertNotIn("replacement_active", await self._revoke(phone, version="0.135.0"))
        self._sign_in_again(phone)
        self.assertEqual(await listed(), {newer["token_id"]: False})
        # After a second renewal the first token still leads to the one that works.
        third = await renewed(newer)
        self.assertIs(await replaced(phone), True)
        self.assertIs(await replaced(third), False)
        self.assertIs(await replaced(phone), False)
        unknown = {"token_id": "22222222-2222-4222-8222-222222222222"}
        self.assertIs((await self._revoke(unknown, version=current))["replacement_active"], False)

    async def test_owner_without_alarm_rights_cuts_the_budget_and_leaves_presence(self):
        self.grant(*FULL)
        for right in (alarm.PERMISSION_CONTROL, "system.manage_users"):
            with self.subTest(missing=right):
                issued = await self.exchange()
                self.set_token(issued, issued_permissions=json.dumps(sorted((*FULL, *PRESENCE_ONLY))))
                with self.sessions.begin() as session:
                    alarm.enroll_device(session, "member", issued["token_id"])
                self.assertIn(issued["token_id"], await self._listed())
                self.revoke(right, actor="owner")
                for version in (None, "garbage", api_contract.ALARM_DEVICES_VERSION_LABEL):  # cut off, old shape
                    self.assertEqual(await self._revoke(issued, version=version), {"ok": True})
                    self.assertEqual(self._device_state(issued), (PRESENCE_ONLY, False, True))
                outcome = await self._revoke(issued)
                self.assertEqual(outcome, {"ok": True, "presence_kept": True})
                api_contract.BudgetReceiptDeviceRevokeResult.model_validate(outcome)
                self.assertNotIn(issued["token_id"], await self._listed())
                device = self.bearer(issued)
                reported = await self.post(alarm.PATH_PRESENCE, {"state": "away"}, device)
                self.assertEqual(reported.status, 200, await reported.text())
                for refused in (await self.get(api.PREFIX + "/status", device),
                                await self.post(device_token.PARSE_PATH, {"text": receipt_text()}, device)):
                    self.assertEqual((refused.status, (await refused.json())["error"]), (403, "budget_forbidden"))
                # An alarm manager may finish the job, from the budget or from the alarm.
                with self.sessions.begin() as session:
                    session.add(db.PermissionGrant(username="owner", permission_id=right))
                self.assertEqual(await self._revoke(issued), {"ok": True, "presence_kept": False})
                self.assertEqual(self._device_state(issued)[1:], (True, False))
                self._sign_in_again(issued)

    async def test_a_revoke_that_concerns_no_other_presence_is_complete(self):
        self.grant(*FULL)
        with_presence = {"issued_permissions": json.dumps(sorted((*FULL, *PRESENCE_ONLY)))}
        for name, user, rights, fields, enrolled in (
            ("by an alarm manager", "member", True, with_presence, True),
            ("without the presence scope", "member", False, {"issued_permissions": json.dumps(sorted(FULL))}, True),
            ("without an enrollment", "member", False, with_presence, False),
            ("of an expired device", "member", False, {**with_presence, "expires_at": web._now() - 1}, True),
            ("of the owner's own device", "owner", False, with_presence, True),
        ):
            with self.subTest(name):
                issued = await self.exchange(user)
                self.set_token(issued, **fields)
                with self.sessions.begin() as session:
                    if enrolled:
                        alarm.enroll_device(session, user, issued["token_id"])
                if not rights:
                    self.revoke(alarm.PERMISSION_CONTROL, actor="owner")
                self.assertEqual(await self._revoke(issued, user="other"), {"ok": True, "presence_kept": False})
                self.assertEqual(self._device_state(issued)[1:], (False, enrolled))  # another owner: no effect
                self.assertEqual(await self._revoke(issued), {"ok": True, "presence_kept": False})
                self.assertEqual(self._device_state(issued)[1:], (True, False))
                self.assertEqual((await self.get(api.PREFIX + "/status", self.bearer(issued))).status, 401)
                self._sign_in_again(issued)

    async def test_alarm_rights_are_read_in_the_revoke_transaction(self):
        real = device_token.DeviceTokenStore.revoke
        for held in (True, False):
            with self.subTest(held_at_ingress=held):
                issued = await self._presence_scoped_device()
                if not held:
                    self.revoke(alarm.PERMISSION_CONTROL, actor="owner")

                def change_then_revoke(store, *args, **kwargs):
                    if held:
                        self.revoke(alarm.PERMISSION_CONTROL, actor="owner")
                    else:
                        with self.sessions.begin() as session:
                            session.add(db.PermissionGrant(username="owner",
                                                           permission_id=alarm.PERMISSION_CONTROL))
                    return real(store, *args, **kwargs)

                with mock.patch.object(device_token.DeviceTokenStore, "revoke", change_then_revoke):
                    self.assertEqual(await self._revoke(issued), {"ok": True, "presence_kept": held})
                self.assertEqual(self._device_state(issued)[1:], (not held, held))
                self._sign_in_again(issued)
                self.revoke("budget.view")
                with self.sessions.begin() as session:
                    session.execute(delete(db.PermissionGrant).where(db.PermissionGrant.username == "member"))

    async def test_kept_presence_reaches_no_budget_route(self):
        issued = await self._kept_presence_device()
        routes = {(route.method, route.resource.canonical) for route in self.client.app.router.routes()
                  if route.resource is not None and route.resource.canonical.startswith("/api/budget/")}
        self.assertLess(device_token.NATIVE_READ_ALLOWED | device_token.NATIVE_WRITE_ALLOWED, routes)
        for phase in (authz.POLICY_PHASE_CUSTOM, authz.POLICY_PHASE_LEGACY):
            with self.sessions.begin() as session:
                session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = phase
            self.set_token(issued, sliding_written_at=0)  # due for renewal, which no refused request may do
            for method, path in sorted(routes - {("POST", device_token.REVOKE_PATH)}):
                with self.subTest(phase=phase, method=method, path=path):
                    response = await self.client.request(method, path, headers=self.bearer(issued))
                    self.assertEqual(response.status, 403)
            with self.sessions() as session:
                row = session.get(db.BudgetReceiptDeviceToken, issued["token_id"])
                self.assertEqual(device_token.live_permissions(session, row), frozenset(PRESENCE_ONLY))
                self.assertEqual(row.sliding_written_at, 0)

    async def test_kept_presence_is_never_widened_again(self):
        signed_in = self.native("member")
        issued = await self._kept_presence_device()
        with self.sessions() as session:
            self.assertIsNotNone(session.get(db.BudgetReceiptDeviceToken, issued["token_id"]).owner_revoked_at)
        # The sign-in behind it yields no new device (#470), and rotating the old one gains nothing.
        fresh = await self.post(device_token.EXCHANGE_PATH, {"device_name": "Vesta member", "presence_opt_in": True},
                                signed_in | {"X-Hestia-Contract-Version": IDLE})
        self.assertEqual((fresh.status, (await fresh.json())["error"]), (401, {"code": "native_session_required"}))
        rotated = await self.exchange(prior=issued["token"], version=IDLE, presence_opt_in=True)
        self.assertEqual((rotated["token_id"], rotated["issued_permissions"]), (issued["token_id"], PRESENCE_ONLY))
        with self.sessions.begin() as session:  # the household grant is taken away and given again
            session.execute(delete(db.PermissionGrant).where(
                db.PermissionGrant.username == "member", db.PermissionGrant.target_owner == "owner"))
        reported = await self.post(alarm.PATH_PRESENCE, {"state": "home"}, self.bearer(rotated))
        self.assertEqual(reported.status, 200, await reported.text())
        self.grant(*FULL, device_token.EDIT_PERMISSION)
        rotated = await self.exchange(prior=rotated["token"], version=IDLE, presence_opt_in=True)
        self.assertEqual(rotated["issued_permissions"], PRESENCE_ONLY)
        self.assertEqual((await self.get(api.PREFIX + "/status", self.bearer(rotated))).status, 403)
        await self.exchange(prior=rotated["token"], version=IDLE, status=403)  # nothing left without presence
        self.assertEqual(self._device_state(issued), (PRESENCE_ONLY, False, True))
        # Its own member still withdraws it completely, whoever manages the alarm.
        own = await self.post(device_token.REVOKE_PATH, {"token_id": rotated["token_id"]}, self.bearer(rotated, IDLE))
        self.assertEqual((own.status, await own.json()), (200, {"ok": True, "presence_kept": False}))
        self.assertEqual(self._device_state(issued)[1:], (True, False))

    async def test_security_revocations_end_kept_presence_too(self):
        issued = await self._kept_presence_device()
        store_sql.set_user_db("member", auth.hash_password("member new password"), path=self.path)
        self.assertEqual(self._device_state(issued)[1:], (True, False))

    async def test_presence_only_devices_are_listed_to_their_own_member_alone(self):
        members = await self._kept_presence_device()
        own = await self.exchange("owner")
        self.set_token(own, issued_permissions=json.dumps(PRESENCE_ONLY))
        self.assertEqual(await self._listed(), [own["token_id"]])
        self.assertNotEqual(own["token_id"], members["token_id"])

    async def test_a_device_narrowed_after_ingress_writes_nothing(self):
        self.grant(*FULL, device_token.EDIT_PERMISSION)
        for phase, user in ((authz.POLICY_PHASE_CUSTOM, "member"), (authz.POLICY_PHASE_LEGACY, "owner")):
            for store, method, path, body, table in (
                (receipt_store.BudgetReceiptStore, "parse_text", device_token.PARSE_PATH,
                 {"text": receipt_text()}, db.BudgetReceipt),
                (analytics_store.BudgetAnalyticsStore, "bind_writer", analytics_api.PREFIX + "/category-create",
                 {"name": "Synthetic groceries"}, db.BudgetCategory),
            ):
                with self.subTest(phase=phase, path=path):
                    with self.sessions.begin() as session:
                        session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
                    issued = await self.exchange(user, version=IDLE)
                    self.assertIn(device_token.EDIT_PERMISSION, issued["issued_permissions"])
                    with self.sessions.begin() as session:
                        session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = phase
                    real, before = getattr(store, method), self._count(table)

                    def narrow_then_write(*args, **kwargs):
                        result = real(*args, **kwargs) if method == "bind_writer" else None
                        self.set_token(issued, issued_permissions=json.dumps(PRESENCE_ONLY))
                        return real(*args, **kwargs) if result is None else result

                    with mock.patch.object(store, method, narrow_then_write):
                        refused = await self.post(path, body, self.bearer(issued, IDLE))
                    self.assertEqual((refused.status, (await refused.json())["error"]), (403, "budget_forbidden"))
                    self.assertEqual(self._count(table), before)

    def _count(self, table):
        with self.sessions() as session:
            return session.scalar(select(func.count()).select_from(table))

    async def test_presence_exchange_requires_current_version_and_explicit_boolean(self):
        self.grant(*FULL)
        current = api_contract.CONTRACT_VERSION
        await self.exchange(version=NEW, presence_opt_in=True, status=400)
        await self.exchange(version=current, presence_opt_in=1, status=400)
        issued = await self.exchange(version=current, presence_opt_in=True)
        self.assertIn(alarm.PERMISSION_REPORT, issued["issued_permissions"])
        with self.sessions() as session:
            row = session.get(db.AlarmPresence, issued["token_id"])
            self.assertEqual((row.username, row.state), ("member", None))
        rotated = await self.exchange(prior=issued["token"], version=current, presence_opt_in=True)
        self.assertEqual(rotated["token_id"], issued["token_id"])
        self.assertIn(alarm.PERMISSION_REPORT, rotated["issued_permissions"])
        report = await self.post(alarm.PATH_PRESENCE, {"state": "away"}, self.bearer(rotated))
        self.assertEqual(report.status, 200, await report.text())
        withdrawn = await self.exchange(prior=rotated["token"], version=current, presence_opt_in=False)
        self.assertEqual(withdrawn["token_id"], issued["token_id"])
        self.assertNotIn(alarm.PERMISSION_REPORT, withdrawn["issued_permissions"])
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmPresence, issued["token_id"]))
        self.revoke(alarm.PERMISSION_REPORT)
        ungranted = await self.exchange(version=current, presence_opt_in=True)
        self.assertNotIn(alarm.PERMISSION_REPORT, ungranted["issued_permissions"])

    async def test_exchange_issues_delegated_permissions_only_when_negotiated(self):
        self.grant(*FULL)
        legacy = ["budget.receipts.add", "budget.receipts.edit", "budget.receipts.view"]
        unversioned = (await self.capabilities(version=None))["delegated_receipts"]["permissions"]
        for version in (None, PREVIOUS, "garbage"):
            with self.subTest(version=version):
                issued = await self.exchange(version=version)
                self.assertEqual((issued["scope"], issued["issued_permissions"]), ("receipts", legacy))
                # An older client requires every issued permission in its unversioned capabilities.
                self.assertLessEqual(set(issued["issued_permissions"]), set(unversioned))
        negotiated = await self.exchange()
        self.assertEqual(
            (negotiated["scope"], negotiated["issued_permissions"]),
            ("device", sorted(FULL)),
        )
        narrowed = await self.exchange(prior=negotiated["token"], version=None)  # rotation without negotiation
        self.assertEqual((narrowed["token_id"], narrowed["issued_permissions"]), (negotiated["token_id"], legacy))
        kept = await self.exchange(prior=narrowed["token"])  # negotiated rotation never widens
        self.assertEqual(kept["issued_permissions"], legacy)
        owner = await self.exchange("owner", version=None)  # the owner's own token is unchanged
        self.assertEqual(owner["scope"], "device")
        with self.sessions.begin() as session:
            session.execute(delete(db.PermissionGrant).where(db.PermissionGrant.username == "member"))
        self.grant("budget.view", "budget.receipts.match")  # both self-only before 0.87.0: no old target
        await self.exchange(version=None, status=403)
        self.assertEqual((await self.exchange())["issued_permissions"],
                         ["budget.receipts.match", "budget.receipts.view", "budget.view"])

    async def test_texts_of_a_suggested_payment_need_the_permission_of_the_search(self):
        """Someone who may only add and view receipts doesn't learn what the bank calls a payment (#568)."""
        # The name fits the shop on the receipt: otherwise the search finds nothing.
        texts = {"counterparty": "BIEDRONKA Centre", "title": "Purchase 4711"}
        with self.sessions.begin() as session:
            session.add(db.BudgetTransaction(
                account_id=self.owner_account, entry_reference="suggested", observed_at=1.0, uncertain=False,
                payload_json=json.dumps(transaction(
                    "suggested", amount="100", booking_date="2026-11-30", creditor_name=texts["counterparty"],
                    remittance_information=[texts["title"]]))))
        self.grant(*FULL)
        version = api_contract.RECEIPT_CANDIDATE_TEXT_VERSION_LABEL
        callers = []
        for user in ("member", "owner"):
            callers += (
                (user, self.cookie(user, version=version, origin=True), receipt_api.PREFIX + "/transaction-search"),
                (user, self.bearer(await self.exchange(user), version), device_token.TRANSACTION_SEARCH_PATH))

        def suggested(answer):
            return [{name: candidate.get(name) for name in texts} for candidate in answer.get("candidates", [])]

        async def ask(headers, search):
            parsed = await self.post(device_token.PARSE_PATH, {"text": receipt_text()}, headers)
            self.assertEqual(parsed.status, 200, await parsed.text())
            identifier = {"receipt_id": (await parsed.json())["receipt_id"]}
            return (parsed, await self.get(device_token.DETAIL_PATH, headers, identifier),
                    await self.post(search, identifier, headers),
                    await self.post(receipt_api.PREFIX + "/bulk-preview", {}, headers))

        for user, headers, search in callers:
            with self.subTest(user=user, device="Authorization" in headers, match=True):
                parsed, detail, found, _preview = await ask(headers, search)
                self.assertEqual(suggested(await parsed.json()), [texts])
                self.assertEqual(suggested(await detail.json()), [texts])
                item, = (await found.json())["items"]
                self.assertEqual({name: item[name] for name in texts}, texts)
        for user, headers, search in callers:
            self.revoke("budget.receipts.match", actor=user)
            device = "Authorization" in headers
            with self.subTest(user=user, device=device, match=False):
                parsed, detail, found, preview = await ask(headers, search)
                self.assertEqual((await parsed.json())["candidates"], [])
                self.assertEqual((detail.status, found.status, preview.status), (403 if device else 200, 403, 403))
                for response in (parsed, detail, found, preview):
                    for text in texts.values():
                        self.assertNotIn(text, await response.text())

    async def test_withdrawn_match_refuses_projections_that_depended_on_it(self):
        self.grant(*FULL)
        BudgetStore(self.sessions).commit_snapshot("bank", snapshot(
            transaction("owner-shop", amount="100", booking_date="2026-11-30",
                        remittance_information=[receipt_tests.PRIVATE_SHOP]),
            transaction("owner-older", amount="40", booking_date="2026-11-10"),
            account_hash=OWNER_HASH, valid_until=web._now() + 31536000))
        browser = self.cookie("member", version=NEW, origin=True)
        draft = await (await self.post(device_token.PARSE_PATH, {"text": receipt_text()}, browser)).json()
        detail_path = receipt_api.PREFIX + "/detail"
        detail = await self.get(detail_path, browser, {"receipt_id": draft["receipt_id"]})
        self.assertEqual(detail.status, 200, await detail.text())
        self.assertTrue((await detail.json())["candidates"])
        preview = await (await self.post(receipt_api.PREFIX + "/bulk-preview", {}, browser)).json()
        self.assertTrue(any(row["candidate"] for row in preview["rows"]))
        linked = await self.get(analytics_api.PREFIX + "/transactions", browser, {"period": PERIOD})
        self.assertTrue(all("receipt" in item for item in (await linked.json())["transactions"]))
        real_labels, real_final = receipt_api.verify_request_binding, analytics_api.require_request_binding

        def withdraw_then_labels(*args, **kwargs):  # after the store read, before the label snapshot
            self.revoke("budget.receipts.match")
            return real_labels(*args, **kwargs)

        def withdraw_then_final(*args, **kwargs):  # after the projection, before release
            self.revoke("budget.receipts.match")
            return real_final(*args, **kwargs)

        issued = await self.exchange()
        cases = (
            ("detail", receipt_api, "verify_request_binding", withdraw_then_labels,
             lambda: self.get(detail_path, browser, {"receipt_id": draft["receipt_id"]})),
            ("bulk-preview", receipt_api, "verify_request_binding", withdraw_then_labels,
             lambda: self.post(receipt_api.PREFIX + "/bulk-preview", {}, browser)),
            ("analytics browser", analytics_api, "require_request_binding", withdraw_then_final,
             lambda: self.get(analytics_api.PREFIX + "/transactions", browser, {"period": PERIOD})),
            ("analytics device", analytics_api, "require_request_binding", withdraw_then_final,
             lambda: self.get(analytics_api.PREFIX + "/transactions", self.bearer(issued, NEW), {"period": PERIOD})),
        )
        for name, module, attribute, patched, request in cases:
            with self.subTest(path=name), mock.patch.object(module, attribute, side_effect=patched):
                response = await request()
                self.assertEqual(response.status, 403, await response.text())
                self.assertNotIn("candidate", await response.text())
                self.assertNotIn("receipt", (await response.json()).get("error", ""))
            self.grant("budget.receipts.match")
            self.set_token(issued, issued_permissions=json.dumps(sorted(FULL)))
        # A view-only projection never depended on match, so its withdrawal leaves it readable.
        self.revoke("budget.receipts.match")
        plain = await self.get(analytics_api.PREFIX + "/transactions", browser, {"period": PERIOD})
        self.assertEqual(plain.status, 200)
        self.assertTrue(all("receipt" not in item for item in (await plain.json())["transactions"]))

    async def test_delegated_status_hides_a_recorded_429_deadline(self):
        self.grant(*FULL)
        scheduler = BudgetScheduler(BudgetStore(self.sessions))
        retry_at = web._now() + 7200
        scheduler.record_rate_limit(self.config.connections[0], primary=None, operation="transactions",
                                    error=SimpleNamespace(status=429, retry_at=retry_at))
        with self.sessions.begin() as session:
            component = session.get(db.BudgetComponent, (self.owner_account, "balances"))
            component.backoff_until, component.retry_at = retry_at, retry_at
        owner = (await (await self.get(api.PREFIX + "/status", self.cookie("owner"))).json())["status"][0]
        self.assertGreaterEqual(owner["next_attempt"], retry_at)
        self.assertGreaterEqual(owner["accounts"][0]["components"]["balances"]["next_attempt"], retry_at)
        issued = await self.exchange()
        for headers in (self.cookie("member"), self.bearer(issued)):
            body = await (await self.get(api.PREFIX + "/status", headers)).json()
            api_contract.BudgetStatus.model_validate(body)
            connection = body["status"][0]
            self.assertNotIn("request_limits", connection)
            self.assertEqual(connection["next_attempt"], 0)
            self.assertNotIn(str(int(retry_at)), json.dumps(body))
            for component in connection["accounts"][0]["components"].values():
                self.assertEqual((component["next_attempt"], component["retry_at"], component["suspended"]),
                                 (0, None, False))
                self.assertNotIn(component["state"], ("deferred", "blocked"))

    async def _assert_recorded_error_hidden(self, issued, code, retry_at, hidden, *, consent):
        """Owner sees ``code``; cookie and device delegates see null on the routes they can read."""
        owner_headers = self.cookie("owner")
        owner = (await (await self.get(api.PREFIX + "/status", owner_headers)).json())["status"][0]
        self.assertEqual(owner["last_error"], code)
        self.assertGreaterEqual(owner["next_attempt"], retry_at)
        self.assertGreaterEqual(owner["request_limits"]["retry_at"], retry_at)
        account = owner["accounts"][0]
        self.assertEqual(account["last_error"], "transactions_rate_limit")
        self.assertEqual(account["components"]["transactions"]["last_error"], "rate_limit")
        owner_connections = await (await self.get(api.PREFIX + "/connections", owner_headers)).json()
        listed = owner_connections["connections"][0]
        self.assertEqual(listed["last_error"], code)
        self.assertEqual(listed["attention"], code if consent else None)
        if consent:
            self.assertEqual(account["components"]["transactions"]["state"], "blocked")
            owner_balances = await (await self.get(api.PREFIX + "/balances", owner_headers,
                                                   {"account_id": self.owner_account})).json()
            self.assertEqual(owner_balances["freshness"]["state"], "blocked")

        cases = (("browser", self.cookie("member"), True), ("device", self.bearer(issued), False))
        for name, headers, browser in cases:
            with self.subTest(code=code, caller=name):
                status = await (await self.get(api.PREFIX + "/status", headers)).json()
                api_contract.BudgetStatus.model_validate(status)
                connection = status["status"][0]
                self.assertIsNone(connection["last_error"])
                self.assertEqual(connection["next_attempt"], 0)
                self.assertNotIn("request_limits", connection)
                account = connection["accounts"][0]
                self.assertIsNone(account["last_error"])
                for component in account["components"].values():
                    self.assertIsNone(component["last_error"])
                    self.assertNotIn(component["state"], ("deferred", "blocked"))
                    self.assertEqual((component["next_attempt"], component["retry_at"], component["suspended"]),
                                     (0, None, False))
                overview = await (await self.get(analytics_api.PREFIX + "/overview", headers,
                                                 {"period": PERIOD})).json()
                api_contract.BudgetAnalyticsOverview.model_validate(overview)
                bodies = [status, overview]
                if browser:
                    accounts = await (await self.get(api.PREFIX + "/accounts", headers)).json()
                    api_contract.BudgetAccounts.model_validate(accounts)
                    for component in accounts["accounts"][0]["components"].values():
                        self.assertIsNone(component["last_error"])
                    balances = await (await self.get(api.PREFIX + "/balances", headers,
                                                     {"account_id": self.owner_account})).json()
                    api_contract.BudgetBalances.model_validate(balances)
                    self.assertIsNone(balances["freshness"]["last_error"])
                    self.assertNotEqual(balances["freshness"]["state"], "blocked")
                    connections = await (await self.get(api.PREFIX + "/connections", headers)).json()
                    api_contract.BudgetConnections.model_validate(connections)
                    listed = connections["connections"][0]
                    self.assertIsNone(listed["last_error"])
                    self.assertIsNone(listed["attention"])
                    bodies.extend((accounts, balances, connections))
                rendered = json.dumps(bodies)
                for token in hidden:
                    self.assertNotIn(token, rendered, token)

    async def test_a_delegate_does_not_see_the_owners_failing_receipt_link_check(self):
        self.grant(*FULL)
        with mock.patch.object(views, "link_check_failing", return_value=True):
            for user, sees_it in (("owner", True), ("member", False)):
                headers = self.cookie(user, version=api_contract.CONTRACT_VERSION)
                response = await self.get(api.PREFIX + "/connections", headers)
                self.assertEqual(response.status, 200, await response.text())
                self.assertEqual("receipt_link_check_failing" in await response.json(), sees_it, user)

    async def test_delegated_reads_hide_rate_limit_and_consent_error_codes(self):
        self.grant(*FULL)
        store = BudgetStore(self.sessions)
        retry_at = web._now() + 7200
        BudgetScheduler(store).record_rate_limit(
            self.config.connections[0], primary=None, operation="transactions",
            error=SimpleNamespace(status=429, retry_at=retry_at))
        with self.sessions.begin() as session:
            session.get(db.BudgetComponent, (self.owner_account, "transactions")).attempt_id = "rate-limited-round"
            session.get(db.BudgetAccount, self.owner_account).last_error = "transactions_rate_limit"
            balances = session.get(db.BudgetComponent, (self.owner_account, "balances"))
            balances.attempt_id, balances.lease_until = "expired-round", web._now() - 1
        issued = await self.exchange()
        hidden = ("expired_session", "rate_limit", "interrupted", str(int(retry_at)))
        # Read after each recorded failure. The consent error overwrites the connection 429 code.
        store.record_failure("bank", "rate_limit", attempt_id="rate-limited-round")
        await self._assert_recorded_error_hidden(issued, "rate_limit", retry_at, hidden, consent=False)
        store.record_failure("bank", "expired_session")
        await self._assert_recorded_error_hidden(issued, "expired_session", retry_at, hidden, consent=True)
        with self.sessions() as session:
            row = session.get(db.BudgetConnection, "bank")
            self.assertEqual((row.last_error, row.attention), ("expired_session", "expired_session"))
            self.assertEqual(session.get(db.BudgetComponent, (self.owner_account, "transactions")).last_error,
                             "rate_limit")

    async def test_device_token_expiring_between_read_and_audit_is_refused(self):
        self.grant(*FULL)
        issued = await self.exchange()
        real = api.record_delegated_read

        def expire_then_record(*args, **kwargs):
            self.set_token(issued, expires_at=web._now() - 1)
            return real(*args, **kwargs)

        with mock.patch.object(api, "record_delegated_read", side_effect=expire_then_record):
            response = await self.get(api.PREFIX + "/status", self.bearer(issued))
        self.assertEqual((response.status, (await response.json())["error"]), (401, "device_token_expired"))
        self.assertEqual(self.audit_rows(), [])

    async def test_owner_with_a_foreign_grant_loses_its_own_ledger_fail_closed(self):
        self.grant("budget.view", actor="owner", owner="other")  # documented ADR behaviour, not a bug
        for path in ("/status", "/connections"):
            response = await self.get(api.PREFIX + path, self.cookie("owner"))
            self.assertEqual(response.status, 403, path)
        await self.exchange("owner", status=403)
        with self.sessions() as session:
            self.assertIsNone(authz.resolve_budget_target(session, "owner"))
        self.revoke("budget.view", actor="owner")
        self.assertEqual((await self.get(api.PREFIX + "/status", self.cookie("owner"))).status, 200)


class DelegatedReadAuditTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.addCleanup(db.reset_engine_cache)
        engine, self.sessions = db.init_db(Path(temporary.name) / "audit.db")
        store_sql.cutover_users(engine, {"owner": "unused"})

    def record(self, now, **changes):
        values = {"owner": "owner", "actor": "member", "operation": "status", "now": now} | changes
        return delegated_audit.record_delegated_read(self.sessions, **values)

    def rows(self):
        with self.sessions() as session:
            return [(row.action, row.changed_at, json.loads(row.after_json))
                    for row in session.scalars(select(db.BudgetAnalyticsAudit).order_by(db.BudgetAnalyticsAudit.id))]

    def test_throttle_channels_and_retention(self):
        start = 1_800_000_000.0
        self.assertTrue(self.record(start - delegated_audit.RETENTION - 1))
        self.assertTrue(self.record(start))
        self.assertEqual([row[1] for row in self.rows()], [start])  # the stale row was pruned
        self.assertFalse(self.record(start + 59))
        self.assertTrue(self.record(start + 59, device_id="token-1"))
        self.assertFalse(self.record(start + 59, device_id="token-1"))
        self.assertTrue(self.record(start + 61))
        self.assertTrue(self.record(start + 61, operation="balances"))
        self.assertEqual(self.rows()[1][2], {"actor": "member", "token_id": "token-1", "via": "device"})

    def test_receipt_audit_payloads_name_the_human_and_the_device(self):
        group = SimpleNamespace(id="group-1", status="linked", version=3, evidence_receipt_id=None)
        self.assertEqual(receipt_reconcile.group_audit_payload(group, "group_unlinked", 2, "member", token_id="t-1"), {
            "group_id": "group-1", "action": "group_unlinked", "status": "linked", "version": 3,
            "member_count": 2, "evidence_receipt_id": None, "actor": "member", "token_id": "t-1",
        })
        self.assertNotIn("token_id", receipt_reconcile.group_audit_payload(group, "group_link", 2, "member"))
        row = SimpleNamespace(id="receipt-1", status="confirmed", version=2, linked_account_id=None,
                              source_kind="live_text")
        self.assertEqual(receipt_reconcile.audit_payload(row, "confirm", "member", token_id="t-1")["token_id"], "t-1")

    def test_concurrent_writer_is_detected_under_the_write_lock(self):
        real = delegated_audit._recent
        calls = []

        def stale_snapshot(*args):
            calls.append(args)
            return False if len(calls) == 1 else real(*args)

        self.assertTrue(self.record(1_800_000_000.0))
        with mock.patch.object(delegated_audit, "_recent", side_effect=stale_snapshot):
            self.assertFalse(self.record(1_800_000_001.0))
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.rows()), 1)


if __name__ == "__main__":
    unittest.main()
