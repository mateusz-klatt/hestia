"""Owner-scoped receipt group reads and versioned HTTP projection."""
import json
import os
import secrets
import time
import unittest
import uuid
from unittest import mock

from sqlalchemy import delete, event, select, update

from hestia import api_contract, authz, db, store_sql
from hestia.budget import device_token, receipt_api
from hestia.budget.analytics_core import financial_fingerprint
from hestia.budget.device_token import DeviceTokenError
from hestia.budget.receipt_store import BudgetReceiptStore
from tests import test_budget_api as fixture
from tests.test_budget_analytics_core import payload
from tests.test_budget_analytics_store import AnalyticsCase
from tests.test_budget_receipts import reference_digest

_GROUP = "10000000-0000-4000-8000-000000000001"
_MEMBER_A = "10000000-0000-4000-8000-000000000002"
_MEMBER_B = "10000000-0000-4000-8000-000000000003"
_EVIDENCE = "10000000-0000-4000-8000-000000000004"
_ATTACHED = "10000000-0000-4000-8000-000000000005"
_UNLINKED = "10000000-0000-4000-8000-000000000006"
_UNKNOWN = "10000000-0000-4000-8000-000000000099"
_BANK_REFERENCE = "private-bank-reference-for-the-synthetic-group"
_BANK_EVIDENCE = "private-evidence-must-not-be-in-the-response"
_BANK_DESCRIPTION = "private-bank-description-for-the-synthetic-group"
_HEADER = "X-Hestia-Contract-Version"
_VERSION = "0.59.0"
_DEVICE_VERSION = "0.81.0"
_MAJOR, _MINOR, _ = (int(part) for part in api_contract.CONTRACT_VERSION.split("."))
_FUTURE_VERSION = f"{_MAJOR}.{_MINOR + 1}.0"
_GROUP_PATH = receipt_api.PREFIX + "/group/detail"
_DEVICE_PERMISSIONS = frozenset({"budget.view", "budget.receipts.view", "budget.receipts.match"})
_DEVICE_MEMBER_KEYS = {
    "receipt_id", "raw_shop_name", "display_shop_name", "receipt_date", "due_date",
    "total_amount", "currency", "receipt_kind", "document_kind",
}


def _seed(session, owner, account, now, *, evidence=True):
    transaction = payload(amount="100", booking_date="2026-11-17", remittance_information=[_BANK_DESCRIPTION])
    session.add(db.BudgetTransaction(
        account_id=account, entry_reference=_BANK_REFERENCE, payload_json=json.dumps(transaction),
        observed_at=now, uncertain=False,
    ))
    group_amounts = ("44", "54") if evidence else ("46", "54")
    for receipt_id, date, amount, fields in (
        (_MEMBER_A, "2026-11-15", group_amounts[0], {"status": "needs_review"}),
        (_MEMBER_B, "2026-11-14", group_amounts[1], {"status": "needs_review"}),
        (_UNLINKED, "2026-11-17", "10", {}),
    ):
        session.add(db.BudgetReceipt(**({
            "id": receipt_id, "owner": owner, "receipt_date": date, "total_amount": amount,
            "status": "confirmed", "currency": "PLN", "payment_method": "card", "source_kind": "email",
            "raw_shop_name": "Synthetic group shop", "version": 1, "created_at": now, "updated_at": now,
        } | fields)))
    gateway = {
        "owner": owner, "receipt_date": "2026-11-16", "total_amount": "100", "currency": "PLN",
        "payment_method": "card", "source_kind": "email", "document_kind": "payment_confirmation",
        "gateway": "PayU", "version": 1, "created_at": now, "updated_at": now,
    }
    if evidence:
        session.add(db.BudgetReceipt(id=_EVIDENCE, status="needs_review", fee_amount="2", **gateway))
    session.flush()
    session.add(db.BudgetReceipt(id=_ATTACHED, status="confirmed", evidence_for_receipt_id=_MEMBER_A, **gateway))
    session.add(db.BudgetReceiptLinkGroup(
        id=_GROUP, owner=owner, account_id=account, entry_reference=_BANK_REFERENCE,
        currency="PLN", tx_amount="100", credit_debit_indicator="DBIT", status="needs_review", version=3,
        fee_amount="2" if evidence else None, evidence_receipt_id=_EVIDENCE if evidence else None,
        linked_fingerprint=financial_fingerprint(transaction), linked_evidence=_BANK_EVIDENCE,
        created_at=now, updated_at=now,
    ))
    session.flush()
    session.add_all(db.BudgetReceiptLinkMember(group_id=_GROUP, receipt_id=member, owner=owner)
                    for member in (_MEMBER_A, _MEMBER_B))


class ReceiptGroupStoreReadsTests(AnalyticsCase):
    def setUp(self):
        super().setUp()
        self.receipts = BudgetReceiptStore(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only")

    def test_group_detail_forbids_device_tokens_at_the_store(self):
        device_id = "synthetic-device"
        with self.sessions.begin() as session:
            _seed(session, "owner", self.accounts["a"], self.now)
            session.add(db.BudgetReceiptDeviceToken(
                id=device_id, owner="owner", device_name="Synthetic device", token_hmac="1" * 64,
                created_at=self.now, expires_at=self.now + 30, hard_expires_at=self.now + 60,
                sliding_written_at=self.now,
            ))
        store = BudgetReceiptStore(self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only",
                                   device_id=device_id)
        with self.assertRaises(DeviceTokenError) as denied:
            store.group_detail("owner", _GROUP)
        self.assertEqual((denied.exception.status, denied.exception.code), (403, "budget_forbidden"))

    def test_device_group_projection_rechecks_the_store_view_grant(self):
        device_id = "synthetic-add-only-device"
        with self.sessions.begin() as session:
            session.add(db.BudgetReceiptDeviceToken(
                id=device_id, owner="owner", device_name="Synthetic add-only device", token_hmac="3" * 64,
                issued_permissions=json.dumps(["budget.receipts.add"]),
                created_at=self.now, expires_at=self.now + 30, hard_expires_at=self.now + 60,
                sliding_written_at=self.now,
            ))
        add_only = BudgetReceiptStore(
            self.sessions, clock=lambda: self.now, cursor_secret=b"synthetic-only", device_id=device_id,
        )
        for store in (self.receipts, add_only):
            with self.subTest(device=store is add_only), self.assertRaises(DeviceTokenError) as denied:
                store.device_group_detail("owner", _GROUP)
            self.assertEqual((denied.exception.status, denied.exception.code), (403, "budget_forbidden"))

    def test_grouped_needs_review_detail_skips_one_to_one_candidates(self):
        with self.sessions.begin() as session:
            _seed(session, "owner", self.accounts["a"], self.now)
        for receipt_id in (_MEMBER_A, _EVIDENCE):
            with self.subTest(receipt_id=receipt_id), mock.patch.object(self.receipts, "_candidates") as scan:
                detail = self.receipts.detail("owner", receipt_id)
                scan.assert_not_called()
                self.assertNotIn("candidates", detail)
                self.assertNotIn("no_bank_data", detail)
                self.assertEqual(detail["receipt"]["link_group"]["group_status"], "needs_review")

    def test_linked_keyset_filter_and_page_group_lookup(self):
        with self.sessions.begin() as session:
            _seed(session, "owner", self.accounts["a"], self.now)

        batch_queries = []

        def before_cursor_execute(_conn, _cursor, statement, _params, *_args):
            if "budget_receipt_link_members" in statement and "UNION ALL" in statement:
                batch_queries.append(statement)

        event.listen(self.engine, "before_cursor_execute", before_cursor_execute)
        self.addCleanup(event.remove, self.engine, "before_cursor_execute", before_cursor_execute)
        linked_page = {"linked": True, "limit": 2, "evidence": "include"}
        first = self.receipts.list("owner", linked_page)
        rows = first["receipts"]
        self.assertEqual(len(batch_queries), 1)
        self.assertEqual([item["receipt_id"] for item in rows], [_EVIDENCE, _MEMBER_A])
        self.assertIsNotNone(first["next_cursor"])
        for item in rows:
            self.assertTrue(item["linked"])
            self.assertTrue(item["has_document"])
            self.assertEqual(item["linked_account_id"], self.accounts["a"])
            self.assertEqual(item["linked_entry_ref"], reference_digest(_BANK_REFERENCE))
            self.assertEqual(item["link_group"], {
                "group_id": _GROUP, "group_status": "needs_review", "group_version": 3,
                "member_count": 2, "fee_amount": "2", "evidence_receipt_id": _EVIDENCE,
            })
        second = self.receipts.list("owner", {**linked_page, "cursor": first["next_cursor"]})
        self.assertEqual(len(batch_queries), 2)
        self.assertEqual([item["receipt_id"] for item in second["receipts"]], [_MEMBER_B])
        self.assertIsNone(second["next_cursor"])
        unlinked = self.receipts.list("owner", {"linked": False})["receipts"]
        self.assertEqual([item["receipt_id"] for item in unlinked], [_UNLINKED])
        self.assertNotIn("link_group", unlinked[0])
        only = self.receipts.list("owner", {"evidence": "only"})["receipts"]
        self.assertEqual([item["receipt_id"] for item in only], [_EVIDENCE, _ATTACHED])
        self.assertEqual([item["linked"] for item in only], [True, False])
        self.assertTrue(all(item["has_document"] for item in only))
        visible = self.receipts.list("owner", {"linked": True})["receipts"]
        self.assertEqual([item["receipt_id"] for item in visible], [_MEMBER_A, _MEMBER_B])
        self.assertEqual(self.receipts.list("other", {"linked": True}), {"receipts": [], "next_cursor": None})
        self.assertEqual(len(batch_queries), 5)

    def test_group_detail_without_evidence_and_grouped_search(self):
        with self.sessions.begin() as session:
            _seed(session, "owner", self.accounts["a"], self.now, evidence=False)
        group = self.receipts.group_detail("owner", _GROUP)
        self.assertIsNone(group["evidence"])
        self.assertIsNone(group["group"]["fee_amount"])
        self.assertEqual(group["group"]["member_count"], 2)
        self.assertEqual([item["receipt_id"] for item in group["members"]], [_MEMBER_A, _MEMBER_B])
        api_contract.BudgetReceiptGroupDetailResult.model_validate(group)
        search = self.receipts.search("owner", {"query": "Synthetic"})
        self.assertEqual([item["receipt_id"] for item in search["receipts"] if item["linked"]], [_MEMBER_A, _MEMBER_B])


class ReceiptGroupHTTPReadsTests(unittest.IsolatedAsyncioTestCase):
    rows = fixture.BudgetAPITests.rows
    token = fixture.BudgetAPITests.token
    headers = fixture.BudgetAPITests.headers
    assert_private_headers = fixture.BudgetAPITests.assert_private_headers

    async def asyncSetUp(self):
        patch = mock.patch.dict(os.environ, {
            receipt_api.FLAG: "1", "HESTIA_BUDGET_JOBS_ENABLED": "0",
            "HESTIA_BUDGET_POLLER_ENABLED": "0", "HESTIA_BUDGET_CONSENT_ENABLED": "0",
        })
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(device_token.reset_limits)
        await fixture.BudgetAPITests.asyncSetUp(self)
        store_sql.activate_catalog_compat(path=self.path)
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
            session.add_all((
                db.PermissionGrant(username="viewer", permission_id="budget.receipts.view", target_owner="alice"),
                db.PermissionGrant(username="operator", permission_id="budget.receipts.add", target_owner="alice"),
            ))
            _seed(session, "alice", self.alice_id, 1.0)

    async def group(self, user="alice", *, version=_VERSION, group_id=_GROUP):
        headers = self.headers(user)
        if version is not None:
            headers[_HEADER] = version
        return await self.client.get(_GROUP_PATH, params={"group_id": group_id}, headers=headers)

    def device_bearer(self, *, owner="alice", actor=None, permissions=_DEVICE_PERMISSIONS,
                      revoked=False, expired=False):
        bearer = device_token.DEVICE_TOKEN_PREFIX + secrets.token_urlsafe(32)
        now = time.time()
        with self.sessions.begin() as session:
            session.add(db.BudgetReceiptDeviceToken(
                id=str(uuid.uuid4()), owner=owner, actor=actor or owner, device_name="Synthetic Vesta",
                token_hmac=device_token._session_mac(fixture.SECRET, device_token._DEVICE_TOKEN_DOMAIN, bearer),
                issued_permissions=json.dumps(sorted(permissions)), created_at=now - 60,
                expires_at=now - 1 if expired else now + 60, hard_expires_at=now + 120,
                sliding_written_at=now, last_used_at=now, revoked_at=now if revoked else None,
            ))
        return bearer

    async def device_group(self, bearer=None, *, version=_DEVICE_VERSION, group_id=_GROUP, headers=None):
        headers = {} if headers is None else dict(headers)
        if bearer is not None:
            headers["Authorization"] = "Bearer " + bearer
        if version is not None:
            headers[_HEADER] = version
        return await self.client.get(device_token.GROUP_DETAIL_PATH, params={"group_id": group_id}, headers=headers)

    async def test_native_group_detail_returns_compact_receipts_and_masked_bank_payment(self):
        with self.sessions.begin() as session:
            session.add(db.BudgetAccountDisplay(
                account_id=self.alice_id, product="Synthetic card", currency="PLN", masked_suffix="2468",
                observed_at=1.0, imported_at=1.0, digest="2" * 64,
            ))
            member = session.get(db.BudgetReceipt, _MEMBER_A)
            member.document_kind = "invoice"
            member.due_date = "2026-11-20"
        bearer = self.device_bearer()
        response = await self.device_group(bearer)
        self.assertEqual(response.status, 200, await response.text())
        self.assert_private_headers(response)
        self.assertNotIn("Set-Cookie", response.headers)
        body = await response.json()
        api_contract.BudgetReceiptDeviceGroupDetailResult.model_validate(body)
        self.assertEqual(set(body), {"group", "members", "evidence", "linked_transaction"})
        self.assertEqual(body["group"], {
            "group_id": _GROUP, "group_status": "needs_review", "group_version": 3,
            "member_count": 2, "fee_amount": "2", "evidence_receipt_id": _EVIDENCE,
        })
        self.assertEqual([(member["receipt_id"], member["total_amount"]) for member in body["members"]],
                         [(_MEMBER_A, "44"), (_MEMBER_B, "54")])
        self.assertEqual((body["members"][0]["document_kind"], body["members"][0]["due_date"]),
                         ("invoice", "2026-11-20"))
        self.assertEqual(body["evidence"]["receipt_id"], _EVIDENCE)
        for row in (*body["members"], body["evidence"]):
            self.assertEqual(set(row), _DEVICE_MEMBER_KEYS)
        bank = self.config.connections[0].bank_name
        self.assertEqual(body["linked_transaction"], {
            "account_label": f"{bank} · Synthetic card ••2468", "booking_date": "2026-11-17",
            "amount": "100", "currency": "PLN",
        })
        wire = await response.text()
        for confidential in (_BANK_REFERENCE, _BANK_EVIDENCE, _BANK_DESCRIPTION, self.alice_id, bearer):
            self.assertNotIn(confidential, wire)
        with self.sessions.begin() as session:
            group = session.get(db.BudgetReceiptLinkGroup, _GROUP)
            group.evidence_receipt_id = group.fee_amount = None
        response = await self.device_group(bearer)
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertIsNone(body["evidence"])
        self.assertIsNone(body["group"]["evidence_receipt_id"])
        with self.sessions.begin() as session:
            transaction = session.get(db.BudgetTransaction, (self.alice_id, _BANK_REFERENCE))
            transaction.payload_json = json.dumps({**json.loads(transaction.payload_json), "amount": "101"})
        response = await self.device_group(bearer)
        self.assertEqual(response.status, 200, await response.text())
        self.assertIsNone((await response.json())["linked_transaction"])

    async def test_native_group_detail_omits_inaccessible_members_and_evidence(self):
        # Model inconsistent legacy membership in this temporary database only.
        with self.sessions.kw["bind"].connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            try:
                connection.execute(update(db.BudgetReceipt).where(
                    db.BudgetReceipt.id.in_((_MEMBER_B, _EVIDENCE))
                ).values(owner="bob"))
                connection.commit()
            finally:
                connection.rollback()
                connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        response = await self.device_group(self.device_bearer())
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertEqual([row["receipt_id"] for row in body["members"]], [_MEMBER_A])
        self.assertEqual(body["group"]["member_count"], 1)
        self.assertIsNone(body["group"]["fee_amount"])
        self.assertIsNone(body["group"]["evidence_receipt_id"])
        self.assertIsNone(body["evidence"])
        self.assertIsNone(body["linked_transaction"])

    async def test_native_group_detail_does_not_show_payment_from_a_disabled_account(self):
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, self.alice_id).enabled = False
        response = await self.device_group(self.device_bearer())
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertEqual([row["receipt_id"] for row in body["members"]], [_MEMBER_A, _MEMBER_B])
        self.assertIsNone(body["linked_transaction"])

    async def test_native_group_detail_preserves_receipt_kind_for_refund_totals(self):
        with self.sessions.begin() as session:
            for receipt_id in (_MEMBER_A, _MEMBER_B):
                session.get(db.BudgetReceipt, receipt_id).receipt_kind = "refund"
            transaction = session.get(db.BudgetTransaction, (self.alice_id, _BANK_REFERENCE))
            credited = {**json.loads(transaction.payload_json), "credit_debit_indicator": "CRDT"}
            transaction.payload_json = json.dumps(credited)
            group = session.get(db.BudgetReceiptLinkGroup, _GROUP)
            group.credit_debit_indicator = "CRDT"
            group.linked_fingerprint = financial_fingerprint(credited)
        response = await self.device_group(self.device_bearer())
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertEqual([(row["receipt_kind"], row["total_amount"]) for row in body["members"]],
                         [("refund", "44"), ("refund", "54")])
        self.assertEqual(body["evidence"]["receipt_id"], _EVIDENCE)
        self.assertEqual(body["linked_transaction"]["amount"], "100")

    async def test_native_group_detail_masks_bank_payment_without_both_issued_and_live_permissions(self):
        for actor, permissions in (
            ("alice", _DEVICE_PERMISSIONS - {"budget.view"}),
            ("alice", _DEVICE_PERMISSIONS - {"budget.receipts.match"}),
            ("viewer", _DEVICE_PERMISSIONS),
        ):
            with self.subTest(actor=actor, issued=sorted(permissions)):
                response = await self.device_group(self.device_bearer(actor=actor, permissions=permissions))
                self.assertEqual(response.status, 200, await response.text())
                body = await response.json()
                self.assertEqual(body["group"]["group_id"], _GROUP)
                self.assertEqual([row["receipt_id"] for row in body["members"]], [_MEMBER_A, _MEMBER_B])
                self.assertEqual(body["evidence"]["receipt_id"], _EVIDENCE)
                self.assertIsNone(body["linked_transaction"])
                self.assertNotIn(self.alice_id, await response.text())

    async def test_native_group_detail_hides_unknown_foreign_and_empty_groups(self):
        alice = self.device_bearer()
        bob = self.device_bearer(owner="bob")
        for bearer, group_id in ((bob, _GROUP), (alice, _UNKNOWN), (alice, "invalid")):
            with self.subTest(group_id=group_id, foreign=bearer == bob):
                response = await self.device_group(bearer, group_id=group_id)
                self.assertEqual(response.status, 404, await response.text())
                self.assertEqual((await response.json())["error"], "budget_receipt_not_found")
        with self.sessions.begin() as session:
            session.execute(delete(db.BudgetReceiptLinkMember).where(db.BudgetReceiptLinkMember.group_id == _GROUP))
        response = await self.device_group(alice)
        self.assertEqual(response.status, 404, await response.text())
        self.assertEqual((await response.json())["error"], "budget_receipt_not_found")

    async def test_native_group_detail_requires_modern_auth_and_contract_opt_in(self):
        bearer = self.device_bearer()
        for version in (None, "0.80.0"):
            with self.subTest(version=version):
                response = await self.device_group(bearer, version=version)
                self.assertEqual(response.status, 404, await response.text())
        legacy_bearer = {"Authorization": "Bearer " + "A" * 43}
        for headers in (self.headers(), self.headers(bearer=True), legacy_bearer):
            response = await self.device_group(headers=headers)
            self.assertEqual(response.status, 403, await response.text())
        for headers in ({}, self.headers("disabled"), self.headers("unknown")):
            response = await self.device_group(headers=headers)
            self.assertEqual(response.status, 401, await response.text())
        for credential, status, code in (
            (self.device_bearer(permissions={"budget.receipts.add"}), 403, "budget_forbidden"),
            ("invalid-shape", 401, "device_token_invalid"),
            (device_token.DEVICE_TOKEN_PREFIX + "A" * 43, 401, "device_token_invalid"),
            (self.device_bearer(revoked=True), 401, "device_token_revoked"),
            (self.device_bearer(expired=True), 401, "device_token_expired"),
        ):
            with self.subTest(code=code):
                response = await self.device_group(credential)
                self.assertEqual(response.status, status, await response.text())
                self.assertEqual((await response.json())["error"], code)
                self.assert_private_headers(response)
        headers = {"Authorization": "Bearer " + bearer, _HEADER: _DEVICE_VERSION}
        for params in ({}, {"receipt_id": _GROUP}, [("group_id", _GROUP), ("group_id", _GROUP)]):
            response = await self.client.get(device_token.GROUP_DETAIL_PATH, params=params, headers=headers)
            self.assertEqual(response.status, 400, await response.text())

    async def test_native_group_detail_does_not_authorize_group_mutations(self):
        headers = {"Authorization": "Bearer " + self.device_bearer(), _HEADER: _DEVICE_VERSION}
        for path in (device_token.GROUP_DETAIL_PATH, receipt_api.PREFIX + "/group/link",
                     receipt_api.PREFIX + "/group/unlink"):
            with self.subTest(path=path):
                response = await self.client.post(path, headers=headers, json={})
                self.assertEqual(response.status, 403, await response.text())
        self.assertEqual([(group.id, group.version) for group in self.rows(db.BudgetReceiptLinkGroup)], [(_GROUP, 3)])
        self.assertEqual({row.receipt_id for row in self.rows(db.BudgetReceiptLinkMember)}, {_MEMBER_A, _MEMBER_B})

    async def test_group_detail_is_owner_scoped_and_redacts_bank_fields_for_delegate(self):
        for user, can_match in (("alice", True), ("viewer", False)):
            with self.subTest(user=user):
                response = await self.group(user)
                self.assertEqual(response.status, 200, await response.text())
                self.assert_private_headers(response)
                body = await response.json()
                api_contract.BudgetReceiptGroupDetailResult.model_validate(body)
                self.assertEqual([row["receipt_id"] for row in body["members"]], [_MEMBER_A, _MEMBER_B])
                self.assertEqual(body["evidence"]["receipt_id"], _EVIDENCE)
                self.assertTrue(body["evidence"]["has_document"])
                self.assertEqual(body["group"]["member_count"], 2)
                for item in (body, body["evidence"], *body["members"]):
                    self.assertEqual(item["linked_account_id"], self.alice_id if can_match else None)
                    digest = reference_digest(_BANK_REFERENCE) if can_match else None
                    self.assertEqual(item["linked_entry_ref"], digest)
                    self.assertNotIn("candidate_token", item)
                wire = json.dumps(body)
                self.assertNotIn(_BANK_REFERENCE, wire)
                self.assertNotIn(_BANK_EVIDENCE, wire)
        self.assertEqual((await self.group("bob")).status, 404)
        self.assertEqual((await self.group("viewer", group_id=_UNKNOWN)).status, 404)
        self.assertEqual((await self.group("alice", group_id="invalid")).status, 404)
        self.assertEqual((await self.group("operator")).status, 403)

    async def test_group_route_requires_exact_query_browser_cookie_and_contract_opt_in(self):
        for version in (None, "0.57.0", "0.58.0"):
            with self.subTest(version=version):
                self.assertEqual((await self.group(version=version)).status, 404)
        for version in (_FUTURE_VERSION, "0.59x"):
            response = await self.group(version=version)
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())["error"], "budget_receipt_contract_version_invalid")
        headers = self.headers() | {_HEADER: _VERSION}
        for query in ({}, {"receipt_id": _GROUP}, [("group_id", _GROUP), ("group_id", _GROUP)]):
            response = await self.client.get(_GROUP_PATH, params=query, headers=headers)
            self.assertEqual(response.status, 400)
        response = await self.client.head(_GROUP_PATH, params={"group_id": _GROUP}, headers=headers)
        self.assertEqual(response.status, 405, await response.text())
        response = await self.client.get(_GROUP_PATH, params={"group_id": _GROUP}, headers={_HEADER: _VERSION})
        self.assertEqual(response.status, 401)
        for bearer in (self.token(), "A" * 43):
            headers = {_HEADER: _VERSION, "Authorization": "Bearer " + bearer}
            response = await self.client.get(_GROUP_PATH, params={"group_id": _GROUP}, headers=headers)
            self.assertEqual(response.status, 403)

    async def test_old_receipt_list_and_detail_keep_linked_digest_without_group_field(self):
        for version in (None, "0.57.0", "0.58.0", _VERSION):
            with self.subTest(version=version):
                headers = {} if version is None else {_HEADER: version}
                default_listing = await self.client.post(receipt_api.PREFIX + "/list", json={"linked": True},
                                                         headers=self.headers(origin=True) | headers)
                self.assertEqual(default_listing.status, 200, await default_listing.text())
                visible = (await default_listing.json())["receipts"]
                self.assertEqual([row["receipt_id"] for row in visible], [_MEMBER_A, _MEMBER_B])
                listing = await self.client.post(receipt_api.PREFIX + "/list",
                                                 json={"linked": True, "evidence": "include"},
                                                 headers=self.headers(origin=True) | headers)
                self.assertEqual(listing.status, 200, await listing.text())
                receipts = (await listing.json())["receipts"]
                self.assertEqual([row["receipt_id"] for row in receipts], [_EVIDENCE, _MEMBER_A, _MEMBER_B])
                detail = await self.client.get(receipt_api.PREFIX + "/detail", params={"receipt_id": _MEMBER_A},
                                               headers=self.headers() | headers)
                self.assertEqual(detail.status, 200, await detail.text())
                body = await detail.json()
                api_contract.BudgetReceiptDetailResult.model_validate(body)
                for row in (*receipts, body["receipt"]):
                    self.assertTrue(row["linked"])
                    self.assertEqual(row["linked_account_id"], self.alice_id)
                    self.assertEqual(row["linked_entry_ref"], reference_digest(_BANK_REFERENCE))
                    self.assertEqual("link_group" in row, version == _VERSION)
                self.assertFalse(body.get("candidates"))

    def grant(self, username, *permissions, target="alice"):
        with self.sessions.begin() as session:
            session.add_all(db.PermissionGrant(username=username, permission_id=permission, target_owner=target)
                            for permission in permissions)

    def show_card(self):
        with self.sessions.begin() as session:
            session.add(db.BudgetAccountDisplay(
                account_id=self.alice_id, product="Synthetic card", currency="PLN", masked_suffix="2468",
                observed_at=1.0, imported_at=1.0, digest="2" * 64,
            ))

    def _ceiling(self, version):
        requested = tuple(int(part) for part in version.split("."))
        return max(receipt_api._CURRENT_VERSION, requested)

    async def negotiated_group(self, user="alice", *, version, group_id=_GROUP):
        headers = self.headers(user)
        headers[_HEADER] = version
        with mock.patch.object(receipt_api, "_CURRENT_VERSION", self._ceiling(version)):
            return await self.client.get(_GROUP_PATH, params={"group_id": group_id}, headers=headers)

    async def negotiated_device_group(self, bearer, *, version, group_id=_GROUP):
        headers = {"Authorization": "Bearer " + bearer, _HEADER: version}
        with mock.patch.object(receipt_api, "_CURRENT_VERSION", self._ceiling(version)):
            return await self.client.get(
                device_token.GROUP_DETAIL_PATH, params={"group_id": group_id}, headers=headers,
            )

    def expected_payment(self):
        bank = self.config.connections[0].bank_name
        return {
            "account_label": f"{bank} · Synthetic card ••2468",
            "booking_date": "2026-11-17", "amount": "100", "currency": "PLN",
        }

    async def test_group_payment_summary_is_opt_in_and_older_bodies_stay_identical(self):
        self.show_card()
        payment_version = api_contract.GROUP_PAYMENT_SUMMARY_VERSION_LABEL
        previous = {}
        for version in ("0.59.0", "0.81.0", "0.89.0"):
            response = await self.negotiated_group(version=version)
            self.assertEqual(response.status, 200, await response.text())
            raw = await response.text()
            self.assertNotIn("payment_summary", raw)
            previous[version] = raw
        self.assertEqual(previous["0.59.0"], previous["0.81.0"])
        self.assertEqual(previous["0.81.0"], previous["0.89.0"])
        response = await self.negotiated_group(version=payment_version)
        self.assertEqual(response.status, 200, await response.text())
        raw = await response.text()
        body = json.loads(raw)
        api_contract.BudgetReceiptGroupDetailResult.model_validate(body)
        summary = body.pop("payment_summary")
        self.assertEqual(summary, self.expected_payment())
        self.assertEqual(json.dumps(body, sort_keys=True), json.dumps(json.loads(previous["0.89.0"]), sort_keys=True))
        for confidential in (_BANK_REFERENCE, _BANK_EVIDENCE, _BANK_DESCRIPTION, self.alice_id):
            self.assertNotIn(confidential, json.dumps(summary))
        device = await self.negotiated_device_group(self.device_bearer(), version="0.81.0")
        self.assertEqual(device.status, 200, await device.text())
        device_before = await device.text()
        device_after = await self.negotiated_device_group(self.device_bearer(), version=payment_version)
        self.assertEqual(device_after.status, 200, await device_after.text())
        self.assertEqual(await device_after.text(), device_before)

    async def test_group_payment_summary_follows_match_and_ledger_view(self):
        self.show_card()
        version = api_contract.GROUP_PAYMENT_SUMMARY_VERSION_LABEL
        response = await self.negotiated_group("viewer", version=version)
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertIsNone(body["payment_summary"])
        self.assertIsNone(body["linked_account_id"])
        self.grant("viewer", "budget.receipts.match")
        response = await self.negotiated_group("viewer", version=version)
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertIsNone(body["payment_summary"])
        self.assertEqual(body["linked_account_id"], self.alice_id)
        self.grant("viewer", "budget.view")
        response = await self.negotiated_group("viewer", version=version)
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        api_contract.BudgetReceiptGroupDetailResult.model_validate(body)
        self.assertEqual(body["payment_summary"], self.expected_payment())
        self.assertEqual((await self.negotiated_group("operator", version=version)).status, 403)

    async def test_group_payment_summary_is_null_when_the_group_or_payment_is_incomplete(self):
        self.show_card()
        version = api_contract.GROUP_PAYMENT_SUMMARY_VERSION_LABEL
        with self.sessions.begin() as session:
            transaction = session.get(db.BudgetTransaction, (self.alice_id, _BANK_REFERENCE))
            transaction.payload_json = json.dumps({**json.loads(transaction.payload_json), "amount": "101"})
        response = await self.negotiated_group(version=version)
        self.assertEqual(response.status, 200, await response.text())
        self.assertIsNone((await response.json())["payment_summary"])
        with self.sessions.begin() as session:
            session.execute(delete(db.BudgetReceiptLinkMember).where(db.BudgetReceiptLinkMember.group_id == _GROUP))
        response = await self.negotiated_group(version=version)
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertEqual(body["members"], [])
        self.assertIsNone(body["payment_summary"])

    async def test_group_payment_summary_hides_a_partial_membership(self):
        self.show_card()
        with self.sessions.kw["bind"].connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            try:
                connection.execute(update(db.BudgetReceipt).where(db.BudgetReceipt.id == _MEMBER_B).values(owner="bob"))
                connection.commit()
            finally:
                connection.rollback()
                connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        response = await self.negotiated_group(version=api_contract.GROUP_PAYMENT_SUMMARY_VERSION_LABEL)
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertEqual([row["receipt_id"] for row in body["members"]], [_MEMBER_A])
        self.assertIsNone(body["payment_summary"])

    async def test_delegate_device_sees_the_payment_only_with_match_and_ledger_view(self):
        self.show_card()
        issued = _DEVICE_PERMISSIONS
        hidden = self.device_bearer(actor="viewer", permissions=issued)
        response = await self.device_group(hidden)
        self.assertEqual(response.status, 200, await response.text())
        self.assertIsNone((await response.json())["linked_transaction"])
        self.grant("viewer", "budget.view", "budget.receipts.match")
        visible = self.device_bearer(actor="viewer", permissions=issued)
        response = await self.device_group(visible)
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertEqual(body["linked_transaction"], self.expected_payment())
        for confidential in (_BANK_REFERENCE, _BANK_EVIDENCE, _BANK_DESCRIPTION, self.alice_id):
            self.assertNotIn(confidential, json.dumps(body["linked_transaction"]))
        narrowed = self.device_bearer(actor="viewer", permissions=issued - {"budget.receipts.match"})
        response = await self.device_group(narrowed)
        self.assertEqual(response.status, 200, await response.text())
        self.assertIsNone((await response.json())["linked_transaction"])

    async def test_device_group_detail_rechecks_a_rotated_revoked_or_expired_token(self):
        real = receipt_api._run_read
        changes = {
            "rotated": ({"token_hmac": "f" * 64}, 401, "device_token_invalid"),
            "revoked": ({"revoked_at": time.time()}, 401, "device_token_revoked"),
            "expired": ({"expires_at": time.time() - 1}, 401, "device_token_expired"),
            "view withdrawn": ({"issued_permissions": json.dumps(["budget.receipts.add"])}, 403, "budget_forbidden"),
        }

        def change_then_read(token_id, values):
            def run(*args, **kwargs):
                with self.sessions.begin() as session:
                    session.execute(update(db.BudgetReceiptDeviceToken).where(
                        db.BudgetReceiptDeviceToken.id == token_id,
                    ).values(**values))
                return real(*args, **kwargs)
            return run

        for name, (values, status, code) in changes.items():
            bearer = self.device_bearer()
            with self.sessions() as session:
                token_id = session.scalar(select(db.BudgetReceiptDeviceToken.id).where(
                    db.BudgetReceiptDeviceToken.token_hmac == device_token._session_mac(
                        fixture.SECRET, device_token._DEVICE_TOKEN_DOMAIN, bearer,
                    ),
                ))
            with self.subTest(name=name), mock.patch.object(
                receipt_api, "_run_read", change_then_read(token_id, values),
            ):
                response = await self.device_group(bearer)
                raw = await response.text()
                self.assertEqual(response.status, status, raw)
                self.assertEqual(json.loads(raw)["error"], code)
                self.assertNotIn(_BANK_REFERENCE, raw)
                self.assertNotIn("linked_transaction", raw)

    async def test_withdrawn_match_drops_the_payment_summary_without_hiding_the_group(self):
        self.show_card()
        version = api_contract.GROUP_PAYMENT_SUMMARY_VERSION_LABEL
        real = receipt_api._run_read

        def drop_match(*args, **kwargs):
            with self.sessions.begin() as session:
                session.execute(delete(db.PermissionGrant).where(
                    db.PermissionGrant.username == "alice",
                    db.PermissionGrant.permission_id == "budget.receipts.match",
                ))
            return real(*args, **kwargs)

        with mock.patch.object(receipt_api, "_run_read", drop_match):
            response = await self.negotiated_group(version=version)
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertIsNone(body["payment_summary"])
        self.assertIsNone(body["linked_account_id"])
        self.assertEqual(body["group"]["group_id"], _GROUP)
        self.assertNotIn(_BANK_DESCRIPTION, await response.text())
