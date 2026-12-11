"""Owner-picked payslip links to a salary credit (issue #372 PR4). Synthetic data only."""
from __future__ import annotations

import json
import os
import unittest
import uuid
from unittest import mock

from sqlalchemy import select, text, update

from hestia import api_contract, db
from hestia.budget import payslip_api, payslip_store as store
from tests import test_budget_api as fixture
from tests import test_budget_payslip_api as payslip_fixture

_NET = "1234.56"
_NOW = 1_800_000_000.0
_HEADLINE = {"employer_name": "Example Employer sp. z o.o.", "employer_nip": None, "pay_period": "2026-11",
             "payment_date": "2026-11-28", "gross_amount": "1700.00", "net_amount": _NET,
             "pit_advance": None, "social_employee": None, "health": None}


class PayslipLinkTests(unittest.IsolatedAsyncioTestCase):
    rows = fixture.BudgetAPITests.rows
    token = fixture.BudgetAPITests.token
    headers = fixture.BudgetAPITests.headers
    assert_private_headers = fixture.BudgetAPITests.assert_private_headers
    asyncSetUp = payslip_fixture.PayslipHTTPTests.asyncSetUp
    post = payslip_fixture.PayslipHTTPTests.post
    detail = payslip_fixture.PayslipHTTPTests.detail
    ok = payslip_fixture.PayslipHTTPTests.ok
    assert_error = payslip_fixture.PayslipHTTPTests.assert_error

    def payslip(self, owner="alice", *, status="confirmed", **fields):
        with self.sessions.begin() as session:
            return store.create_payslip(session, owner, source_kind="paste", now=_NOW,
                                        fields=_HEADLINE | fields, status=status)

    def credit(self, reference, *, account=None, amount=_NET, booking="2026-11-28", value=None, currency="PLN",
               direction="CRDT", status="BOOK", uncertain=False, raw=None):
        payload = {"amount": amount, "booking_date": booking, "credit_debit_indicator": direction,
                   "currency": currency, "entry_reference": reference, "remittance_information": ["Synthetic salary"],
                   "status": status, "transaction_date": None, "value_date": value}
        with self.sessions.begin() as session:
            session.add(db.BudgetTransaction(
                account_id=self.alice_id if account is None else account, entry_reference=reference,
                payload_json=json.dumps(payload) if raw is None else raw, observed_at=_NOW, uncertain=uncertain))

    async def candidates(self, payslip_id, *, user="alice"):
        body = await self.ok(await self.post("link-candidates", {"payslip_id": payslip_id}, user=user),
                             api_contract.BudgetPayslipLinkCandidatesResult)
        return body

    async def link(self, payslip, candidate, *, user="alice", **overrides):
        body = {"payslip_id": payslip["id"], "expected_version": payslip["version"],
                "account_id": candidate["account_id"], "entry_reference": candidate["entry_reference"],
                "fingerprint": candidate["fingerprint"]} | overrides
        return await self.post("link", body, user=user)

    def audits(self, payslip_id):
        with self.sessions() as session:
            rows = session.scalars(select(db.BudgetAnalyticsAudit).where(
                db.BudgetAnalyticsAudit.subject_type == "payslip", db.BudgetAnalyticsAudit.subject_id == payslip_id,
            ).order_by(db.BudgetAnalyticsAudit.id)).all()
            return [(row.action, json.loads(row.before_json), json.loads(row.after_json)) for row in rows]

    async def test_candidates_filter_amount_currency_window_direction_and_state(self):
        payslip = self.payslip()
        self.credit("exact")                                         # payment date
        self.credit("basic-value", value="20261129")                 # a non-extended value date is ignored
        self.credit("early", booking="2026-11-23")                   # -5 days, inside
        self.credit("late", booking="2026-12-08")                    # +10 days, inside
        self.credit("value-only", booking=None, value="2026-11-30")  # value date inside
        self.credit("value-inside", booking="2026-11-01", value="2026-11-29")
        self.credit("non-canonical", amount="1234.560", booking="2026-11-27")
        self.credit("too-early", booking="2026-11-22")
        self.credit("too-late", booking="2026-12-09")
        self.credit("other-amount", amount="1234.57")
        self.credit("eur", currency="EUR")
        self.credit("debit", direction="DBIT")
        self.credit("pending", status="PDNG")
        self.credit("uncertain", uncertain=True)
        self.credit("malformed", raw="{not json")
        self.credit("bad-date", booking="2026-11-28T00:00")
        self.credit("bad-amount", amount="1,234.56")
        self.credit("bob-credit", account=self.bob_id)
        result = await self.candidates(payslip["id"])
        self.assertEqual((result["payslip_id"], result["version"]), (payslip["id"], 1))
        self.assertEqual([item["entry_reference"] for item in result["candidates"]],
                         ["basic-value", "exact", "value-inside", "non-canonical", "value-only", "early", "late"])
        first = result["candidates"][1]
        self.assertEqual(set(first), {"account_id", "entry_reference", "booking_date", "amount", "currency",
                                      "fingerprint"})
        self.assertEqual((first["account_id"], first["booking_date"], first["amount"], first["currency"]),
                         (self.alice_id, "2026-11-28", _NET, "PLN"))
        self.assertEqual(result["candidates"][2]["booking_date"], "2026-11-01")
        self.assertEqual(result["candidates"][3]["amount"], _NET)
        self.assertEqual(result["candidates"][4]["booking_date"], "2026-11-30")
        self.assertNotIn("Synthetic salary", json.dumps(result))
        # Bob sees none of Alice's credits, and Alice's payslip is unknown to him.
        bob = self.payslip("bob")
        self.assertEqual([item["entry_reference"] for item in (await self.candidates(bob["id"], user="bob"))[
            "candidates"]], ["bob-credit"])
        await self.assert_error(await self.post("link-candidates", {"payslip_id": payslip["id"]}, user="bob"),
                                404, store.NOT_FOUND)

    async def test_candidates_are_capped_ordered_and_labelled(self):
        payslip = self.payslip()
        for day in range(23, 31):
            for suffix in ("a", "b"):
                self.credit(f"tx-{day}-{suffix}", booking=f"2026-11-{day}")
        with self.sessions.begin() as session:
            session.merge(db.BudgetAccountDisplay(account_id=self.alice_id, masked_suffix="4321", observed_at=_NOW,
                                                  imported_at=_NOW, digest="0" * 64))
        candidates = (await self.candidates(payslip["id"]))["candidates"]
        self.assertEqual(len(candidates), store.MAX_LINK_CANDIDATES)
        self.assertEqual([item["entry_reference"] for item in candidates[:4]],
                         ["tx-28-a", "tx-28-b", "tx-27-a", "tx-27-b"])
        self.assertEqual({item["account_label"] for item in candidates}, {"•• 4321"})

    async def test_candidates_without_a_payment_date_use_the_pay_period_window(self):
        payslip = self.payslip(payment_date=None, pay_period="2026-12")
        for reference, booking in (("before", "2026-12-14"), ("first", "2026-12-15"), ("anchor", "2027-01-10"),
                                   ("last", "2027-01-12"), ("after", "2027-01-13")):
            self.credit(reference, booking=booking)
        candidates = (await self.candidates(payslip["id"]))["candidates"]
        self.assertEqual([item["entry_reference"] for item in candidates], ["anchor", "last", "first"])

    async def test_draft_payslips_and_flag_off_are_refused(self):
        draft = self.payslip(status="draft")
        self.credit("exact")
        await self.assert_error(await self.post("link-candidates", {"payslip_id": draft["id"]}), 409,
                                store.CONFLICT)
        candidate = {"account_id": self.alice_id, "entry_reference": "exact", "fingerprint": "a" * 64}
        await self.assert_error(await self.link(draft, candidate), 409, store.CONFLICT)
        with mock.patch.dict(os.environ, {payslip_api.FLAG: "0"}):
            for operation in ("link-candidates", "link", "unlink"):
                await self.assert_error(await self.post(operation, {}), 404, "budget_payslips_disabled")
        bodies = {"link-candidates": {"payslip_id": draft["id"]},
                  "link": {"payslip_id": draft["id"], "expected_version": 1, **candidate},
                  "unlink": {"payslip_id": draft["id"], "expected_version": 1}}
        for operation, body in bodies.items():
            await self.assert_error(await self.post(operation, body, user="nonowner"), 403, "budget_forbidden")

    async def test_link_detail_unlink_round_trip_with_audit(self):
        payslip = self.payslip()
        self.credit("salary")
        candidate, = (await self.candidates(payslip["id"]))["candidates"]
        linked = (await self.ok(await self.link(payslip, candidate), api_contract.BudgetPayslipResult))["payslip"]
        self.assertEqual(linked["version"], 2)
        self.assertTrue(linked["linked"])
        self.assertEqual(linked["linked_transaction"], {"account_id": self.alice_id, "entry_reference": "salary"})
        detail = (await self.ok(await self.detail(payslip["id"]), api_contract.BudgetPayslipResult))["payslip"]
        self.assertEqual(detail["linked_transaction"], linked["linked_transaction"])
        summary, = (await self.ok(await self.post("list", {}), api_contract.BudgetPayslipListResult))["payslips"]
        self.assertTrue(summary["linked"])
        self.assertNotIn("linked_transaction", summary)
        with self.sessions() as session:
            row = session.get(db.BudgetPayslip, payslip["id"])
            self.assertEqual(row.linked_fingerprint, candidate["fingerprint"])
        # The linked credit stays a candidate for its own payslip only.
        self.assertEqual(len((await self.candidates(payslip["id"]))["candidates"]), 1)
        other = self.payslip()
        self.assertEqual((await self.candidates(other["id"]))["candidates"], [])
        # A linked payslip is neither re-linked nor re-confirmed until it is unlinked.
        await self.assert_error(await self.link(linked, candidate), 409, store.CONFLICT)
        confirm = {"payslip_id": payslip["id"], "expected_version": 2, **_HEADLINE, "components": []}
        await self.assert_error(await self.post("confirm", confirm), 409, store.CONFLICT)
        unlinked = (await self.ok(await self.post("unlink", {"payslip_id": payslip["id"], "expected_version": 2}),
                                  api_contract.BudgetPayslipResult))["payslip"]
        self.assertEqual((unlinked["version"], unlinked["linked"], unlinked["linked_transaction"]), (3, False, None))
        await self.assert_error(await self.post("unlink", {"payslip_id": payslip["id"], "expected_version": 3}),
                                409, store.CONFLICT)
        await self.assert_error(await self.post("unlink", {"payslip_id": payslip["id"], "expected_version": 2}),
                                409, store.CONFLICT)
        base = {"payslip_id": payslip["id"], "status": "confirmed", "source_kind": "paste"}
        self.assertEqual(self.audits(payslip["id"]), [
            ("create", None, base | {"action": "create", "version": 1, "linked": False}),
            ("link", base | {"action": "link", "version": 1, "linked": False},
             base | {"action": "link", "version": 2, "linked": True}),
            ("unlink", base | {"action": "unlink", "version": 2, "linked": True},
             base | {"action": "unlink", "version": 3, "linked": False}),
        ])
        audit_text = json.dumps(self.audits(payslip["id"]))
        for private in (self.alice_id, "salary", candidate["fingerprint"], _NET):
            self.assertNotIn(private, audit_text)
        # A linked payslip can still be deleted.
        relinked = (await self.ok(await self.link(unlinked, candidate), api_contract.BudgetPayslipResult))["payslip"]
        await self.ok(await self.post("delete", {"payslip_id": payslip["id"], "expected_version": relinked["version"]}),
                      api_contract.BudgetPayslipDeleteResult)
        self.assertEqual(self.audits(payslip["id"])[-1][2]["linked"], True)

    async def test_the_list_names_the_linked_credit_from_0_98(self):
        linked, unlinked = self.payslip(), self.payslip(pay_period="2026-10")
        self.credit("salary")
        candidate, = (await self.candidates(linked["id"]))["candidates"]
        self.assertEqual((await self.link(linked, candidate)).status, 200)

        async def listed(*versions):
            headers = {"X-Hestia-Contract-Version": version for version in versions}
            return await self.post("list", {}, headers=self.headers("alice", origin=True) | headers)

        expected = {linked["id"]: {"account_id": self.alice_id, "entry_reference": "salary",
                                   "fingerprint": candidate["fingerprint"]}, unlinked["id"]: None}
        body = await self.ok(await listed("0.98.0"), api_contract.BudgetPayslipListResult)
        self.assertEqual({row["id"]: row["linked_transaction"] for row in body["payslips"]}, expected)
        for versions in ((), ("0.97.0",)):
            body = await self.ok(await listed(*versions), api_contract.BudgetPayslipListResult)
            self.assertEqual({row["id"]: row["linked"] for row in body["payslips"]},
                             {linked["id"]: True, unlinked["id"]: False})
            self.assertFalse(any("linked_transaction" in row for row in body["payslips"]))
        with self.sessions.begin() as session:  # a later bank correction doesn't change what was linked
            session.execute(update(db.BudgetTransaction).where(db.BudgetTransaction.entry_reference == "salary")
                            .values(payload_json=text("replace(payload_json, '1234.56', '1234.57')")))
        body = await self.ok(await listed("0.98.0"), api_contract.BudgetPayslipListResult)
        self.assertEqual({row["id"]: row["linked_transaction"] for row in body["payslips"]}, expected)
        for versions in (("latest",), ("0.999.0",)):
            await self.assert_error(await listed(*versions), 400, store.INVALID_REQUEST)

    async def test_stale_links_are_conflicts(self):
        payslip = self.payslip()
        self.credit("salary")
        candidate, = (await self.candidates(payslip["id"]))["candidates"]
        await self.assert_error(await self.link(payslip, candidate, fingerprint="0" * 64), 409, store.STALE_LINK)
        await self.assert_error(await self.link(payslip, candidate, expected_version=2), 409, store.CONFLICT)
        await self.assert_error(await self.link(payslip, candidate, entry_reference="unknown"), 409, store.STALE_LINK)
        await self.assert_error(await self.link(payslip, candidate, account_id=self.bob_id), 409, store.STALE_LINK)
        with self.sessions.begin() as session:  # the bank row changed since the owner saw it
            session.execute(update(db.BudgetTransaction).where(db.BudgetTransaction.entry_reference == "salary")
                            .values(payload_json=text("replace(payload_json, '2026-11-28', '2026-11-29')")))
        await self.assert_error(await self.link(payslip, candidate), 409, store.STALE_LINK)
        with self.sessions.begin() as session:  # the credit no longer equals net pay
            session.execute(update(db.BudgetTransaction).where(db.BudgetTransaction.entry_reference == "salary")
                            .values(payload_json=text("replace(payload_json, '1234.56', '1234.57')")))
        await self.assert_error(await self.link(payslip, candidate), 409, store.STALE_LINK)
        await self.assert_error(await self.link(payslip, candidate, user="bob"), 404, store.NOT_FOUND)
        self.assertEqual([action for action, _, _ in self.audits(payslip["id"])], ["create"])

    async def assert_excluded(self, payslip, candidate):
        self.assertEqual((await self.candidates(payslip["id"]))["candidates"], [])
        await self.assert_error(await self.link(payslip, candidate), 409, store.STALE_LINK)
        self.assertEqual([action for action, _, _ in self.audits(payslip["id"])], ["create"])

    async def test_credits_linked_to_a_receipt_or_receipt_group_are_excluded(self):
        payslip = self.payslip()
        self.credit("receipt-refund")
        self.credit("group-refund")
        candidates = {item["entry_reference"]: item for item in (await self.candidates(payslip["id"]))["candidates"]}
        self.assertEqual(set(candidates), {"receipt-refund", "group-refund"})
        receipt, group = candidates["receipt-refund"], candidates["group-refund"]
        with self.sessions.begin() as session:
            session.add(db.BudgetReceipt(
                id=str(uuid.uuid4()), owner="alice", raw_shop_name="Example Shop", receipt_kind="refund",
                receipt_date="2026-11-28", total_amount=_NET, currency="PLN", payment_method="card",
                status="confirmed", source_kind="paste", linked_account_id=self.alice_id,
                linked_entry_ref="receipt-refund", linked_fingerprint=receipt["fingerprint"], linked_evidence="{}",
                version=1, created_at=_NOW, updated_at=_NOW,
            ))
        self.assertEqual([item["entry_reference"] for item in (await self.candidates(payslip["id"]))["candidates"]],
                         ["group-refund"])
        await self.assert_error(await self.link(payslip, receipt), 409, store.STALE_LINK)
        with self.sessions.begin() as session:
            session.add(db.BudgetReceiptLinkGroup(
                id=str(uuid.uuid4()), owner="alice", account_id=self.alice_id, entry_reference="group-refund",
                currency="PLN", tx_amount=_NET, credit_debit_indicator="CRDT", status="confirmed", version=1,
                linked_fingerprint=group["fingerprint"], linked_evidence="{}", created_at=_NOW, updated_at=_NOW,
            ))
        await self.assert_excluded(payslip, group)

    async def test_credits_on_disabled_accounts_or_connections_are_excluded(self):
        payslip = self.payslip()
        self.credit("salary")
        candidate, = (await self.candidates(payslip["id"]))["candidates"]
        with self.sessions.begin() as session:
            session.execute(update(db.BudgetAccount).where(db.BudgetAccount.id == self.alice_id)
                            .values(enabled=False))
        await self.assert_excluded(payslip, candidate)
        with self.sessions.begin() as session:
            session.execute(update(db.BudgetAccount).where(db.BudgetAccount.id == self.alice_id)
                            .values(enabled=True))
            connection_id = session.get(db.BudgetAccount, self.alice_id).connection_id
        self.assertEqual(len((await self.candidates(payslip["id"]))["candidates"]), 1)
        with self.sessions.begin() as session:
            session.execute(update(db.BudgetConnection).where(db.BudgetConnection.id == connection_id)
                            .values(enabled=False))
        await self.assert_excluded(payslip, candidate)

    async def test_a_credit_linked_to_another_payslip_is_a_stale_link(self):
        first, second = self.payslip(), self.payslip()
        self.credit("salary")
        candidate, = (await self.candidates(first["id"]))["candidates"]
        await self.ok(await self.link(first, candidate), api_contract.BudgetPayslipResult)
        await self.assert_error(await self.link(second, candidate), 409, store.STALE_LINK)

    def test_the_unique_link_index_settles_a_race(self):
        first, second = self.payslip(), self.payslip()
        self.credit("salary")
        with self.sessions.begin() as session:
            candidate, = store.link_candidates(session, "alice", first["id"])["candidates"]
            store.link_payslip(session, "alice", first["id"], expected_version=1, now=_NOW, **{
                key: candidate[key] for key in ("account_id", "entry_reference", "fingerprint")})
        # The second link passed its candidate check before the first one committed.
        with (self.sessions.begin() as session,
              mock.patch.object(store, "_candidate_rows", self._unexcluded_rows(first["id"]))):
            with self.assertRaises(store.PayslipError) as caught:
                store.link_payslip(session, "alice", second["id"], expected_version=1, now=_NOW, **{
                    key: candidate[key] for key in ("account_id", "entry_reference", "fingerprint")})
        self.assertEqual((caught.exception.code, caught.exception.status), (store.STALE_LINK, 409))

    @staticmethod
    def _unexcluded_rows(linked_id):
        original = store._candidate_rows

        def rows(owner, row, first, last):
            # The other payslip's link is not visible yet: exclude only a payslip id that is not linked.
            return original(owner, type("Snapshot", (), {"currency": row.currency, "id": linked_id})(), first, last)
        return rows

    def test_swaps_that_lose_a_race_are_conflicts(self):
        payslip = self.payslip()
        self.credit("salary")
        with self.sessions.begin() as session:
            candidate, = store.link_candidates(session, "alice", payslip["id"])["candidates"]
        values = {key: candidate[key] for key in ("account_id", "entry_reference", "fingerprint")}
        lose = mock.patch.object(store, "_version_match", return_value=(db.BudgetPayslip.id == "none",))
        with self.sessions.begin() as session, lose:
            with self.assertRaises(store.PayslipError) as caught:
                store.link_payslip(session, "alice", payslip["id"], expected_version=1, now=_NOW, **values)
        self.assertEqual((caught.exception.code, caught.exception.status), (store.CONFLICT, 409))
        with self.sessions.begin() as session:
            store.link_payslip(session, "alice", payslip["id"], expected_version=1, now=_NOW, **values)
        with self.sessions.begin() as session, lose:
            with self.assertRaises(store.PayslipError) as caught:
                store.unlink_payslip(session, "alice", payslip["id"], expected_version=2, now=_NOW)
        self.assertEqual((caught.exception.code, caught.exception.status), (store.CONFLICT, 409))


if __name__ == "__main__":
    unittest.main()
