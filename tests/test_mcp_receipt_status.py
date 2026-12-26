"""The read-only tools ``list_receipts`` and ``get_receipt_status`` through ``/api/mcp`` (#597). Synthetic data only."""
from __future__ import annotations

import json
import os
import sqlite3
import unittest
from unittest import mock

from hestia import alarm, api_contract, db, mcp_oauth, mcp_rpc, mcp_tools, store_sql, web
from hestia.budget import receipt_api, receipt_mcp, receipt_store
from tests import test_budget_analytics_api as analytics_fixture
from tests.mcp_fixture import McpServiceBase, env
from tests.test_mcp_receipt_add import NIP, receipt
from tests.test_mcp_rpc import _Rpc

LISTED = {"receipt_id", "status", "document_kind", "receipt_kind", "raw_shop_name", "display_shop_name", "raw_nip",
          "receipt_date", "receipt_time", "total_amount", "currency", "payment_method", "invoice_number", "due_date",
          "linked", "line_count", "difference", "date_assumed"}


def identifier(number):
    return f"{number:08d}-1111-4111-8111-111111111111"


BAKERY, MARKET, INVOICE, DRAFT, MAIL, ATTACHMENT, OTHERS = map(identifier, range(1, 8))


class ReceiptReadTests(_Rpc, unittest.IsolatedAsyncioTestCase):
    rows = analytics_fixture.BudgetAnalyticsAPITests.rows
    headers = analytics_fixture.BudgetAnalyticsAPITests.headers
    token = analytics_fixture.BudgetAnalyticsAPITests.token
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

    def sign_in(self, user, scope=mcp_oauth.SCOPE_RECEIPTS_READ):
        return self.tokens(self.client_id, self.secret, user=user, scope=scope)[0]["access_token"]

    def assert_error(self, result, code):
        self.assertTrue(result["isError"], result)
        self.assertEqual(result["structuredContent"]["error"]["code"], code)

    async def read(self, name, arguments=None, **options):
        result = await self.call(name, arguments, **options)
        self.assertFalse(result["isError"], result)
        return result["structuredContent"]

    async def ids(self, arguments=None):
        return [row["receipt_id"] for row in (await self.read("list_receipts", arguments))["receipts"]]

    async def tool_names(self, token=None):
        return [tool["name"] for tool in (await (await self.rpc("tools/list", token=token)).json())["result"]["tools"]]

    def save(self, receipt_id, *, items=(), **columns):
        now = web._now()
        values = {"id": receipt_id, "owner": "alice", "status": "confirmed", "source_kind": "photo",
                  "document_kind": "receipt", "raw_shop_name": "Synthetic Shop", "receipt_date": "2026-11-20",
                  "total_amount": "10.00", "currency": "PLN", "payment_method": "card", "version": 1,
                  "created_at": now, "updated_at": now, **columns}
        with self.sessions.begin() as session:
            session.add(db.BudgetReceipt(**values))
            session.flush()
            for number, (name, amount) in enumerate(items, 1):
                session.add(db.BudgetReceiptLine(
                    receipt_id=receipt_id, owner=values["owner"], line_no=number, line_kind="item", raw_name=name,
                    raw_name_key=name.lower(), quantity="1", gross_line_total=amount, net_line_total=amount))

    def save_all(self):
        """One receipt of each sort. Newest first: INVOICE, DRAFT, BAKERY, MARKET; the others must never show up."""
        with self.sessions.begin() as session:
            session.add(db.BudgetTransaction(
                account_id=self.alice_id, entry_reference="bakery", payload_json="{}", observed_at=1.0, source="api",
                uncertain=False))
        self.save(BAKERY, raw_shop_name="Alpha Bakery", linked_account_id=self.alice_id, linked_entry_ref="bakery",
                  linked_fingerprint="0" * 64, linked_evidence="{}", raw_nip=NIP, receipt_time="08:15",
                  raw_ocr_text="PRIVATE RAW TEXT", raw_text_expires_at=web._now() + 3600, card_last4="4242",
                  items=[("Synthetic bread", "4.50"), ("Synthetic milk", "5.00")])
        self.save(MARKET, raw_shop_name="Beta Market", status="needs_review", receipt_date="2026-10-31",
                  items=[("Synthetic cheese", "10.00")])
        self.save(INVOICE, raw_shop_name="Gamma Repairs", document_kind="invoice", source_kind="paste",
                  receipt_date="2026-12-01", invoice_number="FV 1/12/2026", due_date="2026-12-15")
        # The same tax number as the bakery, misread name.
        self.save(DRAFT, raw_shop_name="Delta Garden", status="draft", receipt_date="2026-11-21", raw_nip=NIP)
        self.save(MAIL, raw_shop_name="Mail Clinic", status="imported", document_kind="invoice", source_kind="email")
        self.save(ATTACHMENT, raw_shop_name="Mail Lab", status="needs_review", source_kind="attachment")
        self.save(OTHERS, raw_shop_name="Bob Pharmacy", owner="bob")

    async def test_each_filter_and_the_search(self):
        self.save_all()
        everything = [INVOICE, DRAFT, BAKERY, MARKET]
        for arguments, expected in (
            (None, everything), ({}, everything), ({"linked": "all"}, everything),
            ({"month": "2026-11"}, [DRAFT, BAKERY]), ({"month": "2026-10"}, [MARKET]), ({"month": "2026-09"}, []),
            ({"status": "draft"}, [DRAFT]), ({"status": "confirmed"}, [INVOICE, BAKERY]),
            ({"status": "needs_review"}, [MARKET]),
            ({"document_kind": "invoice"}, [INVOICE]), ({"document_kind": "receipt"}, [DRAFT, BAKERY, MARKET]),
            ({"linked": "linked"}, [BAKERY]), ({"linked": "unlinked"}, [INVOICE, DRAFT, MARKET]),
            ({"month": "2026-11", "status": "confirmed", "document_kind": "receipt", "linked": "linked"}, [BAKERY]),
            ({"month": "2026-11", "status": "confirmed", "document_kind": "receipt", "linked": "unlinked"}, []),
            ({"query": "beta"}, [MARKET]), ({"query": "milk"}, [BAKERY]), ({"query": NIP}, [DRAFT, BAKERY]),
            ({"query": "delta"}, [DRAFT]), ({"query": "alpha"}, [DRAFT, BAKERY]),
            ({"query": "synthetic", "linked": "all"}, [BAKERY, MARKET]),
            # Nothing that came from Gmail, nothing of another ledger.
            ({"query": "mail"}, []), ({"query": "pharmacy"}, []),
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(await self.ids(arguments), expected)
        for refused in (
            {"query": "milk", "month": "2026-11"}, {"query": "milk", "status": "draft"},
            {"query": "milk", "document_kind": "receipt"}, {"query": "milk", "linked": "linked"},
            {"query": ""}, {"query": " "}, {"query": " \u0301"}, {"query": "shop\ud800"},
            {"month": "2026-13"}, {"status": "imported"}, {"linked": True},
            {"document_kind": "payment_confirmation"}, {"limit": 0}, {"limit": 51}, {"limit": "5"}, {"cursor": "x"},
            {"owner": "bob"},
        ):
            with self.subTest(refused=refused):
                self.assert_error(await self.call("list_receipts", refused), "invalid_arguments")

    async def test_a_search_finds_words_but_never_confirms_a_number_that_the_answer_hides(self):
        self.save(BAKERY, raw_shop_name="Alpha 400000123456", items=[("Synthetic bread", "10.00")])
        self.save(MARKET, raw_shop_name="Beta Market", receipt_date="2026-11-19",
                  items=[("Synthetic card 500000123456", "4.00"), ("Synthetic milk", "6.00")])
        self.assertNotIn("4000", (await self.read("list_receipts"))["receipts"][0]["raw_shop_name"])
        for query, expected in (("4000", []), ("alpha 4", []), ("\u0664\u0660\u0660", []), ("5000", []), ("card 5", []),
                                ("alpha", [BAKERY]), ("card", [MARKET]), ("milk", [MARKET]),
                                ("synthetic", [BAKERY, MARKET])):
            with self.subTest(query=query):
                self.assertEqual(await self.ids({"query": query}), expected)

    async def test_pages_of_the_list_and_of_the_search(self):
        for number in range(1, 24):
            self.save(identifier(number), receipt_date=f"2026-11-{number:02d}")
        newest_first = [identifier(number) for number in range(23, 0, -1)]
        for arguments in ({}, {"query": "shop"}):
            with self.subTest(arguments=arguments):
                first = await self.read("list_receipts", arguments)
                rest = await self.read("list_receipts", {**arguments, "cursor": first["next_cursor"]})
                self.assertEqual([len(first["receipts"]), len(rest["receipts"])], [20, 3])
                self.assertEqual([row["receipt_id"] for row in first["receipts"] + rest["receipts"]], newest_first)
                self.assertIsNone(rest["next_cursor"])
                self.assertEqual(await self.ids({**arguments, "limit": 2}), newest_first[:2])
                self.assertEqual(await self.ids({**arguments, "limit": 50}), newest_first)
                other = await self.call("list_receipts", {"month": "2026-11", "cursor": first["next_cursor"]})
                self.assert_error(other, "invalid_arguments")

    async def test_an_assistant_gets_these_fields_and_no_others(self):
        self.save_all()
        listed = {row["receipt_id"]: row for row in (await self.read("list_receipts"))["receipts"]}
        bakery = await self.read("get_receipt_status", {"receipt_id": BAKERY})
        self.assertEqual({frozenset(row) for row in listed.values()}, {frozenset(LISTED)})
        self.assertEqual(bakery, {**listed[BAKERY], "lines_total": "9.5"})
        # A draft without lines says so, because its difference is the whole total.
        self.assertEqual({key: (row["line_count"], row["difference"]) for key, row in listed.items()},
                         {INVOICE: (0, "-10"), DRAFT: (0, "-10"), BAKERY: (2, "-0.5"), MARKET: (1, "0")})
        self.assertEqual(bakery, {
            "receipt_id": BAKERY, "status": "confirmed", "document_kind": "receipt", "receipt_kind": "purchase",
            "raw_shop_name": "Alpha Bakery", "display_shop_name": "Alpha Bakery", "raw_nip": NIP,
            "receipt_date": "2026-11-20", "receipt_time": "08:15", "total_amount": "10.00", "currency": "PLN",
            "payment_method": "card", "invoice_number": None, "due_date": None, "linked": True, "difference": "-0.5",
            "line_count": 2, "lines_total": "9.5", "date_assumed": False,
        })
        self.assertEqual([listed[INVOICE][name] for name in ("invoice_number", "due_date", "display_shop_name")],
                         ["FV 1/12/2026", "2026-12-15", None])
        # The scope doesn't cover matching, so nobody looks for a bank transaction, not even for the owner.
        with mock.patch.object(receipt_store.BudgetReceiptStore, "_candidates", side_effect=AssertionError):
            draft = await self.read("get_receipt_status", {"receipt_id": DRAFT})
        self.assertEqual((draft["raw_shop_name"], draft["display_shop_name"]), ("Delta Garden", "Alpha Bakery"))
        self.assertEqual((draft["line_count"], draft["lines_total"], draft["difference"]), (0, "0", "-10"))
        for hidden in (MAIL, ATTACHMENT, OTHERS, identifier(99)):
            with self.subTest(hidden=hidden):
                self.assert_error(await self.call("get_receipt_status", {"receipt_id": hidden}), "not_found")
        for refused in (None, {}, {"receipt_id": "1"}, {"receipt_id": BAKERY.replace("1", "A")},
                        {"receipt_id": BAKERY, "lines": True}):
            with self.subTest(refused=refused):
                self.assert_error(await self.call("get_receipt_status", refused), "invalid_arguments")

    async def test_a_filled_in_date_is_marked_as_one(self):
        self.save(DRAFT, status="draft", date_assumed=True)
        listed, = (await self.read("list_receipts"))["receipts"]
        status = await self.read("get_receipt_status", {"receipt_id": DRAFT})
        self.assertEqual([listed["date_assumed"], status["date_assumed"]], [True, True])

    async def test_an_assistant_never_reads_what_the_bank_calls_a_suggested_payment(self):
        texts = {"counterparty": "Synthetic Shop Centre", "title": "Purchase 4711"}
        with self.sessions.begin() as session:
            session.add(db.BudgetTransaction(
                account_id=self.alice_id, entry_reference="suggested", observed_at=1.0, source="api", uncertain=False,
                payload_json=json.dumps({
                    "amount": "10.00", "currency": "PLN", "credit_debit_indicator": "DBIT", "status": "BOOK",
                    "booking_date": "2026-11-20", "value_date": None, "transaction_date": None,
                    "creditor_name": texts["counterparty"], "remittance_information": [texts["title"]],
                })))
        added = await self.call("receipt_add", receipt(), token=self.sign_in("alice", mcp_oauth.SCOPE_RECEIPTS))
        identifier = added["structuredContent"]["receipt_id"]
        listed = await self.call("list_receipts")
        status = await self.call("get_receipt_status", {"receipt_id": identifier})
        self.assertEqual(set(added["structuredContent"]), {
            "receipt_id", "created", "is_draft", "total_amount", "currency", "line_count", "lines_total", "difference",
            "warnings", "next_step"})
        self.assertEqual([set(row) for row in listed["structuredContent"]["receipts"]], [LISTED])
        self.assertEqual(set(status["structuredContent"]), LISTED | {"line_count", "lines_total"})
        for text in texts.values():
            self.assertNotIn(text, json.dumps([added, listed, status]))
        # The user does see them for the same receipt.
        page = await self.client.get(receipt_api.PREFIX + "/detail", params={"receipt_id": identifier}, headers={
            **self.headers("alice"), "X-Hestia-Contract-Version": api_contract.RECEIPT_CANDIDATE_TEXT_VERSION_LABEL})
        self.assertIn(texts, [{name: candidate.get(name) for name in texts}
                              for candidate in (await page.json())["candidates"]])
        # Even if a scope allowed matching one day, the tools' own store wouldn't give them.
        store = receipt_api._store(web._SESSION_SECRET, actor="alice", store_type=receipt_mcp.AssistantReceiptStore)
        candidates = store.detail("alice", identifier)["candidates"]
        self.assertTrue(candidates)
        self.assertFalse(any(name in candidate for candidate in candidates for name in texts))

    async def test_a_draft_from_receipt_add_can_be_read_back(self):
        added = await self.read("receipt_add", receipt(total_amount="12.00"),
                                token=self.sign_in("alice", mcp_oauth.SCOPE_RECEIPTS))
        self.assertEqual(await self.ids({"status": "draft"}), [added["receipt_id"]])
        status = await self.read("get_receipt_status", {"receipt_id": added["receipt_id"]})
        self.assertEqual([status[name] for name in ("status", "line_count", "lines_total", "difference")],
                         ["draft", *(added[name] for name in ("line_count", "lines_total", "difference"))])

    async def test_who_may_read_receipts(self):
        self.save_all()
        names = ["list_receipts", "get_receipt_status"]
        calls = [(names[0], None), (names[1], {"receipt_id": BAKERY})]

        async def assert_refused(code, token=None):
            self.assertFalse(set(names) & set(await self.tool_names(token)))
            for name, arguments in calls:
                self.assert_error(await self.call(name, arguments, token=token), code)

        # "Read your budget" doesn't cover receipts, and neither does the scope that adds them.
        for scope in (mcp_oauth.SCOPE_BUDGET, mcp_oauth.SCOPE_HOME, mcp_oauth.SCOPE_RECEIPTS):
            with self.subTest(scope=scope):
                await assert_refused("insufficient_scope", self.sign_in("alice", scope))
        self.assertEqual(await self.tool_names(), names)
        with mock.patch.dict(os.environ, {receipt_api.FLAG: "0"}):
            await assert_refused("unavailable")
        with mock.patch.object(mcp_oauth, "is_live", return_value=False):
            for name, arguments in calls:
                self.assert_error(await self.call(name, arguments), "unauthorized")

        store_sql.activate_catalog_compat(path=self.path)
        store_sql.provision_budget_owner("alice", path=self.path)
        with self.sessions.begin() as session:
            for user, permission in (("budget_only", "budget.view"), ("receipt_viewer", "budget.receipts.view")):
                session.add(db.User(username=user, password_hash="unused", role="viewer"))
                session.flush()
                session.add(db.PermissionGrant(username=user, permission_id=permission, target_owner="alice"))
        budget_only = self.sign_in("budget_only")
        await assert_refused("forbidden", budget_only)
        # The store checks the permission itself, in the snapshot it reads from.
        with mock.patch.object(mcp_tools, "live_permissions", return_value=frozenset({mcp_tools.RECEIPTS_VIEW})):
            for name, arguments in calls:
                self.assert_error(await self.call(name, arguments, token=budget_only), "forbidden")
        self.assertEqual(self.rows(db.BudgetAnalyticsAudit), [])
        viewer = self.sign_in("receipt_viewer")
        self.assertEqual(await self.tool_names(viewer), names)
        self.assertEqual(len((await self.read("list_receipts", token=viewer))["receipts"]), 4)
        self.assertEqual((await self.read("get_receipt_status", {"receipt_id": BAKERY}, token=viewer))["line_count"], 2)
        # The owner can see who else reads the receipts. Their own reads don't count.
        await self.ids()
        self.assertEqual(
            {(row.owner, row.subject_id, row.action, json.loads(row.after_json)["via"])
             for row in self.rows(db.BudgetAnalyticsAudit)},
            {("alice", "receipt_viewer", "receipts/" + part, "browser") for part in ("list", "status")})
        # A read that can't be recorded gives nothing.
        for failure, code in ((mcp_tools.BudgetAccessDenied(403), "forbidden"), (OSError(), "internal_error")):
            with mock.patch.object(mcp_tools, "record_delegated_read", side_effect=failure):
                for name, arguments in calls:
                    with self.subTest(code=code, name=name):
                        self.assert_error(await self.call(name, arguments, token=viewer), code)
        # A cursor works only for the person who got it.
        tokens = (None, viewer)
        cursors = [(await self.read("list_receipts", {"limit": 2}, token=token))["next_cursor"] for token in tokens]
        for reader, token in enumerate(tokens):
            for holder, cursor in enumerate(cursors):
                with self.subTest(reader=reader, holder=holder):
                    page = await self.call("list_receipts", {"limit": 2, "cursor": cursor}, token=token)
                    if reader == holder:
                        self.assertEqual(len(page["structuredContent"]["receipts"]), 2)
                    else:
                        self.assert_error(page, "invalid_arguments")

    async def test_reading_deletes_nothing_that_has_expired(self):
        now = web._now()
        old = now - receipt_store.RECEIPT_DRAFT_TTL_SECONDS - 3600
        self.save(DRAFT, status="draft", created_at=old, updated_at=old)
        self.save(BAKERY, raw_ocr_text="PRIVATE RAW TEXT", raw_text_expires_at=now - 60)
        self.assertEqual(await self.ids(), [BAKERY])
        self.assertEqual((await self.read("get_receipt_status", {"receipt_id": BAKERY}))["status"], "confirmed")
        self.assert_error(await self.call("get_receipt_status", {"receipt_id": DRAFT}), "not_found")
        with self.sessions() as session:
            self.assertIsNotNone(session.get(db.BudgetReceipt, DRAFT))
            self.assertEqual(session.get(db.BudgetReceipt, BAKERY).raw_ocr_text, "PRIVATE RAW TEXT")

    async def test_a_writer_does_not_hold_up_reading(self):
        self.save_all()
        # Every tool call also writes an audit row, which would wait for the writer, so that goes to another database.
        audit = db.make_engine(self.path.parent / "separate_audit.db")
        db.Base.metadata.create_all(audit)
        self.addCleanup(audit.dispose)
        self.client.server.app[web._RT_KEY].audit_engine = audit
        writer = sqlite3.connect(str(self.path), timeout=0.1, isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        self.assertEqual(len(await self.ids()), 4)
        self.assertEqual((await self.read("get_receipt_status", {"receipt_id": BAKERY}))["line_count"], 2)


if __name__ == "__main__":
    unittest.main()
