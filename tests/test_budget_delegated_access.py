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

from hestia import api_contract, auth, authz, db, store_sql, web
from hestia.budget import (analytics_api, api, delegated_audit, device_token, payslip_api, receipt_api,
                           receipt_bulk, receipt_reconcile, views)
from hestia.budget.store import BudgetStore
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

    async def exchange(self, user="member", prior=None, status=200):
        body = {"device_name": "Vesta " + user} | ({} if prior is None else {"prior_token": prior})
        response = await self.client.post(device_token.EXCHANGE_PATH, json=body, headers=self.native(user))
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
        accounts = await (await self.get(api.PREFIX + "/accounts", member)).json()
        self.assertEqual([item["id"] for item in accounts["accounts"]], [self.owner_account])
        self.assertIsNone(accounts["accounts"][0]["kind_confirmed_by"])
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
                 "monthly-budget": None, "monthly-budget/charts": None, "uncategorised": None}
        for operation, params in reads.items():
            response = await self.get(analytics_api.PREFIX + "/" + operation, member, params)
            self.assertEqual(response.status, 200, f"{operation}: {await response.text()}")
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
        count = len(rows)
        await self.get(api.PREFIX + "/connections", member)
        self.assertEqual(len(self.audit_rows()), count)  # throttled inside the 60-second window
        await self.get(api.PREFIX + "/connections", self.cookie("owner"))
        self.assertEqual(len(self.audit_rows()), count)  # the owner's own reads are never audited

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
        self.grant(*FULL, "household.view")
        with self.sessions.begin() as session:  # a raw self-only row stays ignored
            session.add(db.PermissionGrant(username="member", permission_id="budget.edit", target_owner="owner"))
        closed = {web._OWNER_ONLY, web._DEVICE_ADMIN, authz.PAYSLIPS_MANAGE, "budget.edit", "system.manage_users"}
        routes = sorted(route for route, requirement in web._ROUTE_REQUIREMENTS.items() if requirement in closed)
        self.assertIn(("GET", "/api/budget/limits"), routes)
        self.assertEqual(len([route for route in routes if route[1].startswith(analytics_api.PREFIX + "/")
                              and web._ROUTE_REQUIREMENTS[route] == "budget.edit"]), 19)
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
                      and not path.endswith("/categories") else None)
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
