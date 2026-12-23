"""The remote MCP ``receipt_add`` tool: it saves one draft receipt and nothing else."""
from __future__ import annotations

import asyncio
import json
import os
import time
import unittest
from unittest import mock

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from hestia import alarm, db, mcp_oauth, mcp_rpc, mcp_tools, store_sql, web
from hestia.api_contract import BudgetReceiptConfirmRequest, BudgetReceiptLineInput
from hestia.budget import receipt_api, receipt_parser, receipt_store
from hestia.budget.receipt_parser import ReceiptError
from tests import test_budget_analytics_api as analytics_fixture
from tests.mcp_fixture import ALL_SCOPES, RESOURCE, McpServiceBase, env, fragment_request, query_value
from tests.test_mcp_rpc import _Rpc

SCOPES = "hestia.receipts.write"
NIP = "1234567009"


def line(name="Synthetic bread", total="4.50", **changes):
    return {"raw_name": name, "net_line_total": total, **changes}


def receipt(**changes):
    values = {"raw_shop_name": "Synthetic Shop", "raw_nip": NIP, "receipt_date": "2026-11-20",
              "receipt_time": "12:30", "total_amount": "10.00", "currency": "PLN", "payment_method": "card",
              "lines": [line(), line("Synthetic tea", "5.50", gross_line_total="6.50", discount_amount="1",
                                     quantity="2", raw_unit="szt", unit_price_raw="3.25", ptu_code="B")]}
    values.update(changes)
    return {key: value for key, value in values.items() if value is not ...}


class ScopeTests(McpServiceBase):
    def test_the_ceiling_is_exactly_adding_receipts(self):
        self.assertEqual(mcp_oauth.scope_ceiling([SCOPES]), {"budget.receipts.add"})
        self.assertIn("Write to Hestia", mcp_oauth.SCOPE_DESCRIPTIONS[SCOPES])

    def test_a_client_registered_before_the_scope_keeps_its_own_scopes(self):
        client_id, secret = self.new_client()
        with self.sessions.begin() as session:
            session.get(db.McpOAuthClient, client_id).scopes = ALL_SCOPES
        wide = f"{ALL_SCOPES} {SCOPES}"
        raw = self.pending(client_id, scope=wide)
        self.assertEqual([scope["scope"] for scope in mcp_oauth.consent_view(raw)["scopes"]], ALL_SCOPES.split())
        self.assertEqual(self.tokens(client_id, secret, scope=wide)[0]["scope"], ALL_SCOPES)
        for refused in (SCOPES, f"{ALL_SCOPES} hestia.admin"):
            location = mcp_oauth.authorize(list(self._params(client_id, refused).items()))
            self.assertEqual((fragment_request(location), query_value(location, "error")), ("", "invalid_scope"))
        new_id, new_secret = self.new_client(allow_receipts=True)
        self.assertEqual(self.tokens(new_id, new_secret, scope=wide)[0]["scope"], wide)

    def test_a_client_registered_before_the_read_scope_may_ask_for_it(self):
        read = mcp_oauth.SCOPE_RECEIPTS_READ
        client_id, secret = self.new_client()
        with self.sessions.begin() as session:
            session.get(db.McpOAuthClient, client_id).scopes = ALL_SCOPES
        before, _ = self.tokens(client_id, secret)
        wide = f"{ALL_SCOPES} {read}"
        self.assertIn({"scope": read, "description": mcp_oauth.SCOPE_DESCRIPTIONS[read]},
                      mcp_oauth.consent_view(self.pending(client_id, scope=wide))["scopes"])
        self.assertEqual(self.tokens(client_id, secret, scope=wide)[0]["scope"], wide)
        # The connection its user approved earlier doesn't get the new scope.
        renewed = mcp_oauth.token({"grant_type": "refresh_token", "refresh_token": before["refresh_token"],
                                   "resource": RESOURCE}, client_id=client_id, secret=secret, method="client_secret_post")
        self.assertEqual(renewed["scope"], ALL_SCOPES)

    def test_writing_is_a_choice_at_registration(self):
        for allow in (False, True):
            client_id, _ = self.new_client(allow_receipts=allow)
            with self.sessions() as session:
                self.assertIs(SCOPES in session.get(db.McpOAuthClient, client_id).scopes.split(), allow)

    def test_a_refresh_cannot_add_the_write_scope(self):
        client_id, secret = self.new_client(allow_receipts=True)
        body, _ = self.tokens(client_id, secret)
        form = {"grant_type": "refresh_token", "refresh_token": body["refresh_token"], "resource": RESOURCE}

        def refresh(**changes):
            return mcp_oauth.token({**form, **changes}, client_id=client_id, secret=secret, method="client_secret_post")

        for scope in (SCOPES, f"{ALL_SCOPES} {SCOPES}"):
            with self.assertRaises(mcp_oauth.OAuthError) as refused:
                refresh(scope=scope)
            self.assertEqual(refused.exception.code, "invalid_scope")
        renewed = refresh()
        self.assertEqual(renewed["scope"], ALL_SCOPES)
        self.assertNotIn(SCOPES, mcp_oauth.authenticate_access(renewed["access_token"]).scopes)

    def test_a_downgrade_and_upgrade_leaves_issued_tokens_read_only(self):
        client_id, secret = self.new_client(allow_receipts=True)
        wide = f"hestia.budget.read {SCOPES} offline_access"
        body, _ = self.tokens(client_id, secret, scope=wide)
        self.assertIn(SCOPES, mcp_oauth.authenticate_access(body["access_token"]).scopes)
        db.downgrade_db(self.path, "0049")
        self.engine, self.sessions = db.init_db(self.path)
        narrow = {"hestia.budget.read", "offline_access"}
        self.assertEqual(mcp_oauth.authenticate_access(body["access_token"]).scopes, narrow)
        form = {"grant_type": "refresh_token", "refresh_token": body["refresh_token"], "resource": RESOURCE}

        def refresh(**changes):
            return mcp_oauth.token({**form, **changes}, client_id=client_id, secret=secret, method="client_secret_post")

        with self.assertRaises(mcp_oauth.OAuthError) as refused:
            refresh(scope=wide)
        self.assertEqual(refused.exception.code, "invalid_scope")
        renewed = refresh()
        self.assertEqual(set(renewed["scope"].split()), narrow)
        self.assertEqual(mcp_oauth.authenticate_access(renewed["access_token"]).scopes, narrow)
        with self.sessions() as session:
            for model in (db.McpOAuthClient, db.McpOAuthGrant, db.McpOAuthToken):
                for scopes in session.scalars(select(model.scopes)):
                    self.assertNotIn(SCOPES, scopes)

    @staticmethod
    def _params(client_id, scope):
        from tests.mcp_fixture import authorize_params

        return authorize_params(client_id, scope=scope)


class SchemaTests(unittest.TestCase):
    def test_the_published_fields_are_the_receipt_forms_fields(self):
        form = set(BudgetReceiptConfirmRequest.model_fields) - {"receipt_id", "expected_version", "link"}
        self.assertEqual(set(mcp_tools._RECEIPT) - {"allow_duplicate", "idempotency_key"}, form)
        self.assertEqual(set(mcp_tools._RECEIPT_LINE["properties"]), set(BudgetReceiptLineInput.model_fields))
        schema = BudgetReceiptConfirmRequest.model_json_schema()
        for name in ("receipt_kind", "payment_method"):
            self.assertEqual(mcp_tools._RECEIPT[name]["enum"], sorted(schema["properties"][name]["enum"]))

    def test_arguments(self):
        values, options = mcp_tools.receipt_arguments({"receipt_date": "2026-11-20", "total_amount": "1", "currency": "PLN",
                                                     "raw_nip": None, "lines": [line(raw_unit=None)]})
        self.assertEqual(options, {"allow_duplicate": False, "idempotency_key": None})
        self.assertNotIn("raw_nip", values)
        self.assertEqual((values["receipt_kind"], values["payment_method"]), ("purchase", "unknown"))
        self.assertEqual(values["lines"][0]["gross_line_total"], "4.50")
        for bad in (None, [], receipt(currency=...), receipt(total_amount=10), receipt(receipt_id="x"),
                    receipt(link=None, expected_version=1), receipt(lines="x"), receipt(lines=["x"]),
                    receipt(lines=[line(extra="x")]), receipt(lines=[{"raw_name": "x"}]),
                    receipt(allow_duplicate="yes"), receipt(idempotency_key=1), receipt(idempotency_key="a b"), receipt(receipt_kind="gift")):
            with self.subTest(bad=bad):
                self.assertIsNone(mcp_tools.receipt_arguments(bad))

    def test_failure_codes(self):
        for code, status, expected in (("budget_receipt_unavailable", 503, "unavailable"),
                                       ("budget_receipt_invalid_request", 400, "invalid_arguments")):
            self.assertEqual(mcp_tools._failure_code(ReceiptError(code, status)), expected)


class ReceiptAddTests(_Rpc, unittest.IsolatedAsyncioTestCase):
    rows = analytics_fixture.BudgetAnalyticsAPITests.rows
    new_client = McpServiceBase.new_client
    pending = McpServiceBase.pending
    code = McpServiceBase.code
    tokens = McpServiceBase.tokens

    async def asyncSetUp(self):
        patch = mock.patch.dict(os.environ, env(**{receipt_api.FLAG: "1"}))
        patch.start()
        self.addCleanup(patch.stop)
        await analytics_fixture.BudgetAnalyticsAPITests.asyncSetUp(self)
        self.addCleanup(alarm.reset_limits)
        self.addCleanup(mcp_rpc.reset_limits)
        self.client_id, self.secret = self.new_client(allow_receipts=True)
        self.access_token = self.sign_in("alice")
        self.wire_audit()

    def sign_in(self, user, scope=SCOPES):
        return self.tokens(self.client_id, self.secret, user=user, scope=scope)[0]["access_token"]

    async def add(self, token=None, **changes):
        return await self.call("receipt_add", receipt(**changes), token=token)

    def assert_error(self, result, code):
        self.assertTrue(result["isError"], result)
        self.assertEqual(result["structuredContent"]["error"]["code"], code)

    async def saved(self, **changes):
        result = await self.add(**changes)
        self.assertFalse(result["isError"], result)
        return result["structuredContent"]

    async def test_it_saves_a_draft_marked_as_the_assistants(self):
        saved = await self.saved()
        self.assertEqual(saved, {
            "receipt_id": saved["receipt_id"], "created": True, "is_draft": True, "total_amount": "10", "currency": "PLN",
            "line_count": 2, "lines_total": "10", "difference": "0", "warnings": [],
            "next_step": saved["next_step"]})
        row, = self.rows(db.BudgetReceipt)
        self.assertEqual((row.id, row.owner, row.submitted_by, row.status, row.source_kind, row.version),
                         (saved["receipt_id"], "alice", "alice", "draft", "cloud_ai", 1))
        self.assertEqual((row.raw_shop_name, row.raw_nip, row.receipt_date, row.receipt_time, row.payment_method),
                         ("Synthetic Shop", NIP, "2026-11-20", "12:30", "card"))
        self.assertIsNone(row.linked_account_id)
        self.assertEqual([(item.raw_name, item.net_line_total) for item in self.rows(db.BudgetReceiptLine)],
                         [("Synthetic bread", "4.5"), ("Synthetic tea", "5.5")])
        self.assertEqual(self.audit_rows()[-1][1:4:2],
                         (store_sql.AUDIT_TOOL_CALL, f"client={self.client_id} tool=receipt_add"))
        audit = [item for item in self.rows(db.BudgetAnalyticsAudit) if item.subject_id == row.id]
        self.assertEqual([item.action for item in audit], ["create"])
        details = json.loads(audit[0].after_json)
        self.assertEqual((details["actor"], details["mcp_client"], details["source_kind"]),
                         ("alice", self.client_id, "cloud_ai"))
        for text in (audit[0].after_json, json.dumps(self.audit_rows())):
            self.assertNotIn("Synthetic", text)
            self.assertNotIn(NIP, text)

    async def test_the_draft_can_be_confirmed_by_the_user(self):
        saved = await self.saved()
        store = receipt_store.BudgetReceiptStore(self.sessions, clock=lambda: 2e9, cursor_secret=b"x", actor="alice")
        with mock.patch.object(receipt_store.BudgetReceiptStore, "_purge"):
            store.confirm("alice", {**{key: value for key, value in receipt().items() if key != "lines"},
                                    "receipt_kind": "purchase", "receipt_id": saved["receipt_id"],
                                    "expected_version": 1, "link": None})
        row, = self.rows(db.BudgetReceipt)
        self.assertEqual((row.status, row.source_kind), ("confirmed", "cloud_ai"))

    async def test_a_difference_is_saved_and_reported(self):
        saved = await self.saved(total_amount="12.00")
        self.assertEqual((saved["created"], saved["lines_total"], saved["difference"]), (True, "10", "-2"))
        self.assertIn("do not add up", saved["warnings"][0])
        bare = await self.saved(lines=..., receipt_date="2026-11-21", raw_nip=..., raw_shop_name=...)
        self.assertEqual((bare["line_count"], bare["lines_total"]), (0, "0"))
        self.assertIn("No lines", bare["warnings"][0])

    async def test_a_repeated_key_returns_the_first_result(self):
        first = await self.saved(idempotency_key="key-1")
        audits = len(self.rows(db.BudgetAnalyticsAudit))
        again = await self.saved(idempotency_key="key-1", allow_duplicate=True)
        self.assertEqual((again["receipt_id"], again["created"], again["is_draft"], again["lines_total"]),
                         (first["receipt_id"], False, True, "10"))
        self.assertIn("nothing new was saved", again["warnings"][-1])
        self.assertEqual(len(self.rows(db.BudgetAnalyticsAudit)), audits)
        self.assert_error(await self.add(idempotency_key="key-1", total_amount="11"), "idempotency_key_reused")
        self.assert_error(await self.add(idempotency_key="key-2"), "possible_duplicate")
        self.assert_error(await self.add(), "possible_duplicate")
        self.assertEqual(len(self.rows(db.BudgetReceipt)), 1)
        submission, = self.rows(db.McpReceiptSubmission)
        self.assertEqual((submission.client_id, submission.actor, submission.owner, submission.receipt_id),
                         (self.client_id, "alice", "alice", first["receipt_id"]))
        self.assertNotIn("key-1", (submission.key_hash, submission.fingerprint))

    async def test_two_identical_purchases_are_two_drafts(self):
        first = await self.saved(idempotency_key="key-1")
        refused = await self.add(allow_duplicate=True)
        self.assert_error(refused, "idempotency_key_required")
        second = await self.saved(idempotency_key="key-2", allow_duplicate=True)
        self.assertTrue(second["created"])
        self.assertNotEqual(first["receipt_id"], second["receipt_id"])
        self.assertTrue((await self.saved(receipt_time="12:31"))["created"])

    async def test_a_retry_after_an_unrecorded_call_is_harmless(self):
        arguments = receipt(idempotency_key="key-1")
        with mock.patch.object(store_sql, "append_audit", side_effect=RuntimeError("synthetic")):
            response = await self.rpc("tools/call", {"name": "receipt_add", "arguments": arguments})
        self.assertEqual((await response.json())["error"]["code"], -32603)
        again = await self.saved(idempotency_key="key-1")
        self.assertEqual((again["created"], again["is_draft"]), (False, True))
        self.assertEqual(len(self.rows(db.BudgetReceipt)), 1)

    async def test_concurrent_calls_save_one_draft(self):
        results = await asyncio.gather(*(self.add(idempotency_key="key-1") for _ in range(4)))
        payloads = [result["structuredContent"] for result in results]
        self.assertEqual(sorted(payload["created"] for payload in payloads), [False, False, False, True])
        self.assertEqual(len({payload["receipt_id"] for payload in payloads}), 1)
        results = await asyncio.gather(*(self.add(total_amount="11") for _ in range(4)))
        self.assertEqual(sorted(result["isError"] for result in results), [False, True, True, True])
        self.assertEqual(len(self.rows(db.BudgetReceipt)), 2)

    def edit(self, receipt_id, **values):
        with self.sessions.begin() as session:
            row = session.get(db.BudgetReceipt, receipt_id)
            for key, value in values.items():
                setattr(row, key, value)

    async def test_a_replay_says_when_the_draft_is_gone(self):
        def confirm(receipt_id):
            self.edit(receipt_id, status="confirmed")

        def expire(receipt_id):
            self.edit(receipt_id, created_at=time.time() - receipt_parser.RECEIPT_DRAFT_TTL_SECONDS)

        def expire_text(receipt_id):
            self.edit(receipt_id, raw_text_expires_at=1.0)

        def remove(receipt_id):
            with self.sessions.begin() as session:
                session.execute(delete(db.BudgetReceiptLine).where(db.BudgetReceiptLine.receipt_id == receipt_id))
                session.delete(session.get(db.BudgetReceipt, receipt_id))

        for number, change in enumerate((confirm, expire, expire_text, remove), 1):
            with self.subTest(change=change.__name__):
                key = {"idempotency_key": f"key-{number}", "total_amount": f"10.{number}"}
                first = await self.saved(**key)
                change(first["receipt_id"])
                before = len(self.rows(db.BudgetReceipt))
                again = await self.saved(**key)
                self.assertEqual((again["receipt_id"], again["created"], again["is_draft"]),
                                 (first["receipt_id"], False, False))
                self.assertIn("no longer a draft", again["next_step"])
                self.assert_error(await self.add(total_amount=key["total_amount"]), "possible_duplicate")
                self.assertEqual(len(self.rows(db.BudgetReceipt)), before)

    async def test_protection_ends_after_seven_days(self):
        await self.saved(idempotency_key="key-1")
        await self.saved(receipt_date="2026-11-19")
        with self.sessions.begin() as session:
            for row in session.scalars(select(db.McpReceiptSubmission)):
                row.created_at -= receipt_store.SUBMISSION_TTL_SECONDS
        self.assertTrue((await self.saved(idempotency_key="key-1"))["created"])
        self.assertEqual(len(self.rows(db.McpReceiptSubmission)), 1)
        receipt_api.retain_expired(self.path)
        self.assertEqual(len(self.rows(db.McpReceiptSubmission)), 1)
        receipt_api.retain_expired(self.path, clock=lambda: time.time() + receipt_store.SUBMISSION_TTL_SECONDS + 1)
        self.assertEqual(self.rows(db.McpReceiptSubmission), [])

    async def test_rotating_the_session_secret_keeps_the_protection(self):
        first = await self.saved(idempotency_key="key-1")
        with mock.patch.object(web, "_SESSION_SECRET", b"rotated-synthetic-session-secret"):
            again = await self.saved(idempotency_key="key-1")
            self.assertEqual((again["receipt_id"], again["created"]), (first["receipt_id"], False))
            self.assert_error(await self.add(), "possible_duplicate")
        with self.sessions() as session:
            key = session.get(db.AppMeta, "mcp_receipt_fingerprint_key").value
        self.assertEqual(len(bytes.fromhex(key)), 32)

    async def test_a_key_does_not_follow_the_actor_to_another_ledger(self):
        token = self.delegate("budget.receipts.add")
        store_sql.provision_budget_owner("bob", path=self.path)
        self.assertFalse((await self.add(token=token, idempotency_key="key-1"))["isError"])
        with self.sessions.begin() as session:
            session.scalars(select(db.PermissionGrant).where(
                db.PermissionGrant.username == "helper", db.PermissionGrant.target_owner == "alice")
            ).one().target_owner = "bob"
        refused = await self.add(token=token, idempotency_key="key-1")
        self.assert_error(refused, "idempotency_key_reused")
        self.assertNotIn("alice", json.dumps(refused))
        self.assertEqual([row.owner for row in self.rows(db.BudgetReceipt)], ["alice"])
        self.assertFalse((await self.add(token=token, idempotency_key="key-2"))["isError"])

    async def test_records_are_bounded(self):
        with mock.patch.object(receipt_store, "MAX_SUBMISSIONS", 1):
            await self.saved()
            self.assert_error(await self.add(total_amount="11"), "too_many_receipts")
        self.assertEqual(len(self.rows(db.BudgetReceipt)), 1)

    async def test_other_receipts_are_neither_disclosed_nor_touched(self):
        """Review #1 and #3: a receipt from anywhere else never changes the answer, and is never purged."""
        first = await self.saved()
        with self.sessions.begin() as session:
            session.execute(delete(db.McpReceiptSubmission))  # as if the draft had come from the phone
        self.edit(first["receipt_id"], created_at=1.0)
        self.assertTrue((await self.saved())["created"])
        self.assertEqual(len(self.rows(db.BudgetReceipt)), 2)
        other_id, other_secret = self.new_client(allow_receipts=True)
        token = self.tokens(other_id, other_secret, user="alice", scope=SCOPES)[0]["access_token"]
        self.assertFalse((await self.add(token=token))["isError"])

    async def test_expired_drafts_do_not_fill_the_quota(self):
        first = await self.saved()
        with mock.patch.object(receipt_store, "MAX_DRAFTS", 1):
            self.assert_error(await self.add(total_amount="11"), "too_many_drafts")
            self.edit(first["receipt_id"], created_at=1.0)
            self.assertTrue((await self.saved(total_amount="11"))["created"])

    async def test_the_largest_receipt_fits_the_request_cap(self):
        money = "123456.12"
        lines = [{"raw_name": f"{number:03d} " + "\U0001d538" * 124, "net_line_total": "0", "line_kind": "item",
                  "quantity": money, "raw_unit": "ł" * 16, "unit_price_raw": money, "gross_line_total": money,
                  "discount_amount": money, "ptu_code": "A"} for number in range(300)]
        arguments = receipt(lines=lines, idempotency_key="k" * 128)
        self.assertGreater(len(json.dumps(arguments)), 5 * mcp_rpc.MAX_BODY)
        result = await self.call("receipt_add", arguments)
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"]["line_count"], 300)
        huge = await self.rpc("tools/call", {"name": "receipt_add", "arguments": {"x": "x" * mcp_rpc.MAX_WRITE_BODY}})
        self.assertEqual(huge.status, 413)
        refused = await self.rpc("ping", {"x": "x" * mcp_rpc.MAX_BODY}, token=self.sign_in("alice", "hestia.budget.read"))
        self.assertEqual(refused.status, 413)

    async def test_large_bodies_need_receipts_and_have_their_own_quota(self):
        padding = {"x": "x" * mcp_rpc.MAX_BODY}
        with mock.patch.dict(os.environ, {receipt_api.FLAG: "0"}):
            self.assertEqual((await self.rpc("ping", padding)).status, 413)
        mcp_rpc.reset_limits()
        auth = {"Authorization": "Bearer " + self.access_token, "Content-Type": "application/json"}

        async def chunks():
            yield b"{}"

        with mock.patch.object(mcp_rpc, "LARGE_LIMIT", 2):
            self.assertEqual((await self.rpc("ping", padding)).status, 200)
            chunked = await self.client.post("/api/mcp", data=chunks(), headers=auth)
            self.assertEqual(chunked.status, 411)
            for large in (lambda: self.rpc("ping", padding),
                          lambda: self.client.post("/api/mcp", data=chunks(), headers=auth)):
                limited = await large()
                self.assertEqual(limited.status, 429)
                self.assertIn("Retry-After", limited.headers)
            self.assertEqual((await self.rpc("ping")).status, 200)

    def delegate(self, *permissions):
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.provision_budget_owner("alice", path=self.path)
        with self.sessions.begin() as session:
            session.add(db.User(username="helper", password_hash="unused", role="viewer"))
            session.flush()
            for permission in permissions:
                session.add(db.PermissionGrant(username="helper", permission_id=permission, target_owner="alice"))
        return self.sign_in("helper")

    async def test_a_delegate_adds_to_the_owners_ledger_and_learns_nothing(self):
        for view in ((), ("budget.receipts.view",)):
            with self.subTest(view=view):
                if not view:
                    token = self.delegate("budget.receipts.add")
                    await self.saved()
                else:
                    with self.sessions.begin() as session:
                        session.add(db.PermissionGrant(username="helper", permission_id=view[0], target_owner="alice"))
                        session.execute(delete(db.McpReceiptSubmission).where(
                            db.McpReceiptSubmission.actor == "helper"))
                self.assertFalse((await self.add(token=token))["isError"])
        mine = [row for row in self.rows(db.BudgetReceipt) if row.submitted_by == "helper"]
        self.assertEqual([row.owner for row in mine], ["alice", "alice"])

    async def test_permission_and_owner_are_checked_in_the_write(self):
        token = self.delegate("budget.receipts.view")
        self.assert_error(await self.add(token=token), "forbidden")
        with mock.patch.object(mcp_tools, "live_permissions", return_value=frozenset({mcp_tools.RECEIPTS_ADD})):
            self.assert_error(await self.add(token=token), "forbidden")
        with mock.patch.object(mcp_tools, "_budget_owner", return_value="bob"):
            self.assert_error(await self.add(), "forbidden")
        original = mcp_tools._budget_owner

        def revoke(username):
            owner = original(username)
            with self.sessions.begin() as session:
                for grant in session.scalars(select(db.McpOAuthGrant)):
                    grant.revoked_at = 1.0
            return owner

        with mock.patch.object(mcp_tools, "_budget_owner", revoke):
            self.assert_error(await self.add(), "unauthorized")
        self.assertEqual(self.rows(db.BudgetReceipt), [])

    async def test_scope_and_flags(self):
        listed = (await (await self.rpc("tools/list")).json())["result"]["tools"]
        self.assertEqual([tool["name"] for tool in listed], ["receipt_add"])
        self.assertEqual(listed[0]["annotations"], {
            "title": "Add a receipt", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False,
            "openWorldHint": False})
        narrow = self.sign_in("alice", "hestia.budget.read")
        self.assert_error(await self.add(token=narrow), "insufficient_scope")
        self.assert_error(await self.call("budget_overview", {"period": "2026-11"}), "insufficient_scope")
        with mock.patch.dict(os.environ, {receipt_api.FLAG: "0"}):
            self.assertEqual((await (await self.rpc("tools/list")).json())["result"]["tools"], [])
            self.assert_error(await self.add(), "unavailable")
        self.assertEqual(self.rows(db.BudgetReceipt), [])

    async def test_bad_values_and_full_quota(self):
        for changes, code in (({"currency": "pln"}, "invalid_arguments"), ({"raw_nip": "1234567890"}, "invalid_nip"),
                              ({"total_amount": "0"}, "invalid_amount"),
                              ({"lines": [line(discount_amount="1")]}, "invalid_amount"),
                              ({"receipt_date": "2026-02-30"}, "invalid_arguments")):
            with self.subTest(changes=changes):
                self.assert_error(await self.add(**changes), code)
        with mock.patch.object(receipt_store, "MAX_DRAFTS", 0):
            self.assert_error(await self.add(), "too_many_drafts")
        self.assertEqual(self.rows(db.BudgetReceipt), [])
        with Session(self.audit_engine) as session:
            outcomes = list(session.scalars(select(db.Audit.result)))
        self.assertIn("too_many_drafts", outcomes)
