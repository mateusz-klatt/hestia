"""Receipts of given bank entries (#578), using synthetic ledger rows."""
import json
import time
from unittest import IsolatedAsyncioTestCase

from hestia import api_contract, authz, db, store_sql
from hestia.budget.device_token import DeviceTokenError
from hestia.budget.receipt_parser import ReceiptError
from hestia.budget.receipt_store import BudgetReceiptStore
from tests import test_authz_delegated_receipts as delegated_fixture
from tests import test_budget_receipts as receipt_fixture
from tests.test_budget_analytics_core import payload
from tests.test_budget_analytics_store import AnalyticsCase
from tests.test_budget_receipt_group_reads import (_BANK_REFERENCE, _EVIDENCE, _GROUP, _MEMBER_A, _MEMBER_B, _UNLINKED,
                                                   _seed)

_DIRECT = "20000000-0000-4000-8000-000000000001"
_OTHER_ENTRY = "20000000-0000-4000-8000-000000000002"
_HEADER = "X-Hestia-Contract-Version"


class ReceiptsByRowKeysStoreTests(AnalyticsCase):
    grant = delegated_fixture.DelegatedReceiptStoreTests.grant
    delegated = delegated_fixture.DelegatedReceiptStoreTests.delegated

    def setUp(self):
        super().setUp()
        store_sql.activate_catalog_compat(path=self.path)
        with self.sessions.begin() as session:
            for name in ("delegate", "delegate2"):
                session.add(db.User(username=name, password_hash="unused", role="viewer"))
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
        self.receipts = BudgetReceiptStore(self.sessions, clock=lambda: self.now, cursor_secret=b"receipts-only")
        account = self.accounts["a"]
        with self.sessions.begin() as session:
            _seed(session, "owner", account, self.now)
            for receipt_id, reference, day in ((_DIRECT, "synthetic/direct", "2026-10-30"),
                                               (_OTHER_ENTRY, "synthetic other", "2026-11-17")):
                session.add(db.BudgetTransaction(
                    account_id=account, entry_reference=reference, observed_at=self.now, uncertain=False,
                    payload_json=json.dumps(payload(amount="10", booking_date="2026-11-02"))))
                session.flush()
                session.add(db.BudgetReceipt(
                    id=receipt_id, owner="owner", receipt_date=day, total_amount="10", status="confirmed", currency="PLN",
                    payment_method="card", source_kind="email", raw_shop_name="Synthetic shop", version=1,
                    created_at=self.now, updated_at=self.now, linked_account_id=account, linked_entry_ref=reference,
                    linked_fingerprint="0" * 64, linked_evidence="{}"))
        self.group, self.direct = f"{account}/{_BANK_REFERENCE}", f"{account}/synthetic/direct"

    def ids(self, store=None, owner="owner", **filters):
        return [row["receipt_id"] for row in (store or self.receipts).list(owner, filters)["receipts"]]

    def test_only_receipts_of_these_entries_whatever_their_date(self):
        self.assertEqual(self.ids(row_keys=[self.group, self.direct, self.group]), [_MEMBER_A, _MEMBER_B, _DIRECT])
        self.assertEqual(self.ids(row_keys=[self.direct]), [_DIRECT])
        self.assertEqual(self.ids(row_keys=[f"{self.accounts['b']}/synthetic/direct", "unknown/entry"]), [])
        self.assertEqual(self.ids(row_keys=[self.group], evidence="include"), [_EVIDENCE, _MEMBER_A, _MEMBER_B])
        self.assertEqual(self.ids(row_keys=[self.direct], linked=False), [])
        every = self.receipts.list("owner", {"linked": True, "limit": 200})["receipts"]
        asked = self.receipts.list("owner", {"linked": True, "row_keys": [self.group, self.direct]})["receipts"]
        self.assertEqual(asked, [row for row in every if row["receipt_id"] != _OTHER_ENTRY])
        self.assertNotIn(_UNLINKED, [row["receipt_id"] for row in every])
        self.assertEqual({row["link_group"]["group_id"] for row in asked if "link_group" in row}, {_GROUP})

    def test_pages_belong_to_their_entries(self):
        first = self.receipts.list("owner", {"row_keys": [self.direct, self.group], "limit": 2})
        self.assertEqual([row["receipt_id"] for row in first["receipts"]], [_MEMBER_A, _MEMBER_B])
        cursor = first["next_cursor"]
        self.assertEqual(self.ids(row_keys=[self.group, self.direct], limit=2, cursor=cursor), [_DIRECT])
        with self.assertRaises(ReceiptError):
            self.ids(row_keys=[self.direct], limit=2, cursor=cursor)

    def test_another_ledger_and_a_missing_permission_get_nothing(self):
        self.grant("budget.receipts.view")
        self.assertIn(_DIRECT, self.ids(self.delegated(), "delegate"))
        with self.assertRaises(DeviceTokenError) as refused:
            self.ids(self.delegated(), "delegate", row_keys=[self.direct])
        self.assertEqual((refused.exception.status, refused.exception.code), (403, "budget_forbidden"))
        self.grant("budget.receipts.match")
        self.assertEqual(self.ids(self.delegated(), "delegate", row_keys=[self.direct]), [_DIRECT])
        with self.assertRaises(DeviceTokenError):
            self.ids(self.delegated("delegate2"), "delegate2", row_keys=[self.direct])

    def test_invalid_keys_are_refused(self):
        for keys in ([], "a/b", ["no-separator"], ["a/"], ["a/\n"], [1], ["a/b"] * 501):
            with self.subTest(keys=keys), self.assertRaises(ReceiptError):
                self.ids(row_keys=keys)


class ReceiptsByRowKeysHTTPTests(IsolatedAsyncioTestCase):
    asyncSetUp = receipt_fixture.ReceiptHTTPTests.asyncSetUp
    rows = receipt_fixture.ReceiptHTTPTests.rows
    token = receipt_fixture.ReceiptHTTPTests.token
    headers = receipt_fixture.ReceiptHTTPTests.headers
    post = receipt_fixture.ReceiptHTTPTests.post

    async def test_the_filter_needs_its_contract_version(self):
        now = time.time()
        with self.sessions.begin() as session:
            session.add(db.BudgetReceipt(
                id=_UNLINKED, owner="alice", raw_shop_name="Synthetic shop", receipt_date="2026-11-23", total_amount="10",
                currency="PLN", payment_method="cash", status="confirmed", source_kind="live_text", created_at=now,
                updated_at=now, version=1))
        browser = self.headers(origin=True)
        current = browser | {_HEADER: api_contract.RECEIPTS_BY_ROW_KEYS_VERSION_LABEL}
        keys = [f"synthetic/{index:04}{'x' * 200}" for index in range(500)]
        for headers, filters, status, count in (
            (current, {"row_keys": keys}, 200, 0), (current, {}, 200, 1),
            (current, {"row_keys": []}, 400, None), (current, {"row_keys": None}, 400, None),
            (browser | {_HEADER: "0.126.0"}, {"row_keys": keys}, 400, None), (browser, {"row_keys": keys}, 400, None),
        ):
            with self.subTest(version=headers.get(_HEADER), count=count):
                response = await self.post("list", filters, headers=headers)
                self.assertEqual(response.status, status, await response.text())
                if count is not None:
                    self.assertEqual(len((await response.json())["receipts"]), count)
