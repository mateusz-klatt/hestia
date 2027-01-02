"""Transfers between own accounts whose second side hasn't been read yet (#758). Synthetic data only."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from hestia import api_contract, db
from hestia.budget import cashflow, in_transit, money, month_budget, own_transfers
from hestia.budget.transfer_match import MAX_IDENTIFIERS, TransferMatchLimitError
from tests.test_budget_cashflow import CATEGORIES as CASHFLOW_CATEGORIES
from tests.test_budget_money import account as stored_account
from tests.test_budget_money import balance
from tests.test_budget_month import _cat as month_cat
from tests.test_budget_month import _tx as month_tx
from tests.test_budget_month import _utc_ts as month_ts
from tests.test_budget_month_result import StoredCase, at, came, left, number, pair

TODAY = "2026-12-31"
ANN, JOINT = {"kind": "person", "name": "Ann"}, {"kind": "joint", "name": None}


def read_at(day, hour=8):
    """The fetch times and the coverage of an account that was read completely on ``day``."""
    stamp = at(day, hour)
    return {"fetched_at": stamp, "transactions_fetched_at": stamp,
            "ledger_coverage": {"balances_at": stamp, "transactions_at": stamp, "date_from": "2026-10-01",
                                "date_to": day}}


def account(name, available, kind="current", *, day=TODAY, booked=None, currency="PLN", **changes):
    balances = [balance("ITAV", available, currency)]
    if booked is not None:
        balances.append(balance("ITBD", booked, currency))
    return stored_account(name, kind, balances, **{"currency": currency, **read_at(day), **changes})


def sent(amount="600", day=TODAY, source="mine", target="joint", **changes):
    return left(amount, day, source, names=target, **changes)


class TransitCase(unittest.TestCase):
    def accounts(self, **changes):
        """Ann's own account and the joint one, each at its own bank."""
        rows = {"mine": account("mine", "100", holder=ANN), "joint": account("joint", "1000", holder=JOINT)}
        return list((rows | changes).values())

    def found(self, *rows, accounts=None, today=TODAY, transfers=(), unselected=()):
        accounts = self.accounts() if accounts is None else accounts
        known = [{"id": name, "kind": "current", "kind_confirmed_at": 1.0}
                 for name in (*(row["id"] for row in accounts), *unselected)]
        return in_transit.find(owner="owner", today=today, accounts=accounts, known_accounts=known,
                               identities={row["id"]: [number(row["id"])] for row in known}, transfers=transfers,
                               transactions=rows)

    def overview(self, *rows, accounts=None, today=TODAY, **options):
        accounts = self.accounts() if accounts is None else accounts
        result = money.evaluate_money(
            evaluated_at=at(today, 22), accounts=accounts, transactions=rows, categories=(), settings=None,
            in_transit=self.found(*rows, accounts=accounts, today=today, **options))
        api_contract.BudgetAnalyticsMoney.model_validate(json.loads(json.dumps(result)))
        return result

    def left_now(self, *rows, **options):
        """What is left and how much of it is on the way, in PLN."""
        total, = (row for row in self.overview(*rows, **options)["totals"] if row["currency"] == "PLN")
        return total["left_now"], total["in_transit"]


class FindTests(TransitCase):
    def test_a_transfer_is_on_the_way_until_the_other_account_shows_it(self):
        self.assertEqual(self.found(sent()), [
            {"from_account_id": "mine", "to_account_id": "joint", "currency": "PLN", "amount": "600", "date": TODAY,
             "entry_reference": "left-mine-2026-12-31-600", "countable": True}])
        self.assertEqual(self.found(sent(), came("600", TODAY, "joint")), [])
        # Banks can book the second side a day later, or with a date to come.
        self.assertEqual(self.found(sent(day="2026-12-30"), came("600", TODAY, "joint")), [])
        self.assertEqual(self.found(sent(), came("600", "2027-01-02", "joint")), [])

    def test_the_kind_that_the_budget_gives_it_does_not_matter(self):
        for kind in ("excluded", "transfer", "expense"):
            with self.subTest(kind=kind):
                self.assertEqual(len(self.found(sent(kind=kind))), 1)

    def test_only_a_payment_that_names_one_own_selected_account_counts(self):
        self.assertEqual(self.found(left("600", TODAY, "mine")), [])
        self.assertEqual(self.found(sent(target="shop")), [])
        self.assertEqual(self.found(sent(target="mine")), [])
        self.assertEqual(self.found(sent("0.00")), [])
        self.assertEqual(self.found(came("600", TODAY, "joint", names="mine")), [])
        self.assertEqual(self.found(sent(target="old"), unselected=["old"]), [])
        self.assertEqual(self.found(sent(source="old"), unselected=["old"]), [])
        both = sent()
        both["metadata"] = {"creditor_accounts": [number("joint"), number("other")]}
        self.assertEqual(self.found(both, accounts=self.accounts(other=account("other", "1"))), [])

    def test_each_received_payment_ends_one_transfer(self):
        first, second = sent(day="2026-12-30"), sent(day=TODAY)
        found = self.found(first, second, came("600", "2026-12-30", "joint"))
        self.assertEqual([row["date"] for row in found], [TODAY])
        self.assertEqual(len(self.found(first, second)), 2)
        # A purchase of the same amount is no transfer and doesn't end one.
        self.assertEqual([row["from_account_id"] for row in self.found(sent(), left("600", TODAY, "joint"))], ["mine"])
        # Another amount or currency is another payment.
        self.assertEqual(len(self.found(sent(), came("599", TODAY, "joint"),
                                        came("600", TODAY, "joint", currency="EUR"))), 1)

    def test_a_pair_that_the_owner_accepted_has_arrived(self):
        debit, credit = sent(), came("600", TODAY, "joint")
        self.assertEqual(self.found(debit, credit, transfers=[pair(debit, credit)]), [])

    def test_it_is_listed_for_two_weeks_and_countable_for_five_days(self):
        def countable(day):
            return [row["countable"] for row in self.found(sent(day=day))]

        self.assertEqual([countable(day) for day in ("2026-12-26", "2026-12-25", "2026-12-17", "2026-12-16",
                                                     "2027-01-01")],
                         [[True], [False], [False], [], []])

    def test_balances_that_may_not_fit_the_payments_are_not_countable(self):
        def countable(**changes):
            row, = self.found(sent(), accounts=self.accounts(**changes))
            return row["countable"]

        fresh = read_at(TODAY)
        short = {**fresh, "ledger_coverage": {**fresh["ledger_coverage"], "date_from": "2027-01-01"}}
        for name in ("mine", "joint"):
            for changes in ({"ledger_coverage": None}, {"fetched_at": at(TODAY, 9)},
                            {"transactions_fetched_at": at(TODAY, 9)}, short,
                            {"ledger_coverage": {**fresh["ledger_coverage"], "transactions_at": at(TODAY, 9)}}):
                with self.subTest(name=name, changes=changes):
                    self.assertFalse(countable(**{name: account(name, "100", **changes)}))
        self.assertFalse(countable(joint=account("joint", "100", unresolved=[{"synthetic": True}])))
        self.assertTrue(countable(mine=account("mine", "100", unresolved=[{"synthetic": True}])))
        # A balance from before the transfer can't contain it.
        self.assertTrue(countable(joint=account("joint", "100", day="2026-12-29")))

    def test_payments_that_cannot_be_told_apart_give_no_answer(self):
        with mock.patch.object(own_transfers, "match_transfers", side_effect=TransferMatchLimitError):
            self.assertEqual(self.found(sent()), [])
        unusual = sent()
        unusual["metadata"]["creditor_accounts"] += [number(f"bank-{index}") for index in range(MAX_IDENTIFIERS)]
        self.assertEqual(self.found(unusual), [])


class OverviewTests(TransitCase):
    def test_money_on_the_way_is_left_for_the_month_and_belongs_to_the_receiver(self):
        result = self.overview(sent())
        self.assertEqual(result["in_transit"], [
            {"from_account_id": "mine", "to_account_id": "joint", "currency": "PLN", "amount": "600", "date": TODAY,
             "counted": True}])
        total, = result["totals"]
        self.assertEqual((total["current"], total["in_transit"], total["after_cards"], total["left_now"]),
                         ("1100", "600", "1700", "1700"))
        self.assertEqual([(group["holder"], group["totals"][0]["in_transit"], group["totals"][0]["left_now"])
                          for group in result["holders"]], [(JOINT, "600", "1600"), (ANN, "0", "100")])

    def test_what_is_left_stays_the_same_when_the_money_arrives(self):
        self.assertEqual(self.left_now(sent()), ("1700", "600"))
        arrived = self.accounts(joint=account("joint", "1600", holder=JOINT))
        self.assertEqual(self.left_now(sent(), came("600", TODAY, "joint"), accounts=arrived), ("1700", "0"))

    def test_a_transfer_that_never_arrives_stops_counting(self):
        old = sent(day="2026-12-20")
        self.assertEqual(self.left_now(old), ("1100", "0"))
        self.assertEqual([row["counted"] for row in self.overview(old)["in_transit"]], [False])

    def test_money_that_the_bank_has_announced_does_not_count_twice(self):
        for available, booked, expected in (("1600", "1000", ("1700", "0")), ("1599", "1000", ("2299", "600")),
                                            ("1000", "1000", ("1700", "600"))):
            with self.subTest(available=available):
                rows = self.accounts(joint=account("joint", available, booked=booked))
                self.assertEqual(self.left_now(sent(), accounts=rows), expected)

    def test_only_money_for_a_current_account_is_left_for_the_month(self):
        def with_receiver(kind, **changes):
            return self.accounts(joint=account("joint", "1000", kind, **changes))

        self.assertEqual(self.left_now(sent(), accounts=with_receiver("savings")), ("100", "0"))
        self.assertEqual(self.left_now(sent(), accounts=with_receiver("unknown"))[1], "0")
        card = with_receiver("credit_card", credit_limit={"amount": "2000", "currency": "PLN"})
        self.assertEqual(self.left_now(sent(), accounts=card), ("-900", "0"))
        # Back from savings, it is.
        from_savings = self.accounts(mine=account("mine", "5000", "savings"))
        self.assertEqual(self.left_now(sent(), accounts=from_savings), ("1600", "600"))

    def test_an_unknown_balance_or_another_currency_is_not_completed_by_it(self):
        unknown = self.accounts(joint={**account("joint", "1000"), "balances": []})
        self.assertEqual(self.left_now(sent(), accounts=unknown), (None, "0"))
        euro = self.accounts(joint=account("joint", "1000", currency="EUR"))
        self.assertEqual(self.left_now(sent(), accounts=euro), ("100", "0"))


class CashflowTests(TransitCase):
    def test_the_projection_starts_with_the_money_on_the_way(self):
        def start(**options):
            accounts = self.accounts()
            result = cashflow.evaluate_cashflow_projection(
                owner="owner", evaluated_at=at(TODAY, 22), accounts=accounts, transactions=[sent()],
                categories=CASHFLOW_CATEGORIES, settings=None,
                account_timestamps={row["id"]: (row["fetched_at"],) * 2 for row in accounts}, excluded_accounts=0,
                schedules=(), hints=(), snapshot_digest="a" * 64, schedules_version="b" * 64, horizon_days=5,
                in_transit=self.found(sent()), **options)
            position = result["starting_position"]
            self.assertEqual(result["days"][0]["opening_balance"], position["starting_balance"])
            return [position[field] for field in ("current_available", "in_transit", "starting_balance",
                                                  "after_cards", "left_for_current_month")]

        self.assertEqual(start(), ["1100", "600", "1700", "1700", "1700"])
        self.assertEqual(start(include_credit_card_debt=True), ["1100", "600", "1700", "1700", "1700"])


class StoredTests(StoredCase):
    def setUp(self):
        super().setUp()
        self.account("a", balances_json=json.dumps([balance("ITAV", "5000")]))
        self.account("b", kind="current", balances_json=json.dumps([balance("ITAV", "9000")]))
        with self.sessions.begin() as session:
            for name in "ab":
                identifier = self.accounts[name]
                for operation in ("balances", "transactions"):
                    session.merge(db.BudgetComponent(account_id=identifier, operation=operation,
                                                     last_success=self.now - 60))
                session.merge(db.AppMeta(key=f"budget_account_ledger_coverage:{identifier}", value=json.dumps(
                    {"balances_at": self.now - 60, "transactions_at": self.now - 60, "date_from": "2026-10-01",
                     "date_to": "2027-01-03"})))
        self.add_transaction("a", "moved", amount="600", booking_date="2026-12-31")
        self.metadata("a", "moved", {"creditor_accounts": [number("savings")]})
        self.annotation(reference="moved", kind="excluded")

    def test_the_overview_the_month_and_the_projection_agree(self):
        for arrived, on_the_way in ((False, "600"), (True, "0")):
            if arrived:
                self.add_transaction("b", "arrived", amount="600", credit_debit_indicator="CRDT",
                                     booking_date="2027-01-02")
            result = self.store.money("owner")
            total = next(row for row in result["totals"] if row["currency"] == "PLN")
            self.assertEqual(total["in_transit"], on_the_way)
            # The older transfer of 2000 has no second side either, but nobody waits for it any more.
            self.assertEqual([row["amount"] for row in result["in_transit"]], [] if arrived else ["600"])
            savings = self.read(include_forecast=True, include_in_transit=True)["forecast"]["savings"]
            self.assertEqual((savings["left_now"], savings["in_transit"]), (total["left_now"], on_the_way))
            position = self.store.cashflow_projection("owner")["starting_position"]
            self.assertEqual((position["in_transit"], position["starting_balance"]),
                             (on_the_way, "14600" if on_the_way == "600" else "14000"))

    def test_older_clients_get_the_right_amount_without_the_new_field(self):
        new = self.read(include_forecast=True, include_in_transit=True)["forecast"]["savings"]
        old = self.read(include_forecast=True)["forecast"]["savings"]
        self.assertEqual(new, {**old, "in_transit": "600"})
        self.assertNotIn("in_transit", old)

    def test_unannotated_transfer_on_the_way_is_not_spending(self):
        # Leave a clear everyday pace in December and January income so forecast is active.
        self.pay("salary", "10000", "2027-01-01", kind="income")

        def snapshot():
            with_forecast = self.read(include_forecast=True, include_in_transit=True, include_allowance=True)
            without_forecast = self.read(include_forecast=False)
            self.assertEqual(without_forecast["summary"]["spent"], with_forecast["summary"]["spent"])
            fc = with_forecast["forecast"]
            return (
                with_forecast["summary"]["spent"],
                fc["everyday"]["spent"],
                fc["month_end"]["remaining"],
                fc["allowance"]["daily"],
                fc["savings"]["in_transit"],
            )

        before = snapshot()
        # Unannotated transfer of 600 leaves account a toward b; b has not booked it yet (#767).
        self.add_transaction("a", "in-flight", amount="600", booking_date="2027-01-02")
        self.metadata("a", "in-flight", {"creditor_accounts": [number("savings")]})
        self.account("a", balances_json=json.dumps([balance("ITAV", "4400")]))
        in_flight = snapshot()
        self.assertEqual(in_flight[:4], before[:4])
        self.assertEqual(in_flight[4], "1200")

        # When account b books the credit, it leaves in_transit and becomes a suggested transfer until accepted.
        self.add_transaction("b", "in-flight-arrived", amount="600", credit_debit_indicator="CRDT",
                             booking_date="2027-01-02")
        self.account("b", balances_json=json.dumps([balance("ITAV", "9600")]))
        suggested = self.read(include_forecast=True, include_in_transit=True)
        self.assertTrue(suggested["coverage"]["provisional"])
        self.assertIn(f"{self.accounts['a']}/in-flight", suggested["coverage"]["pending_row_keys"])
        self.assertEqual(suggested["forecast"]["savings"]["in_transit"], "600")
        transfer = next(
            row for row in self.store.transfers("owner", "2027-01")["transfers"]
            if row["debit"]["entry_reference"] == "in-flight"
        )
        self.store.decide_transfer(
            "owner",
            debit={"account_id": self.accounts["a"], "entry_reference": "in-flight"},
            credit={"account_id": self.accounts["b"], "entry_reference": "in-flight-arrived"},
            action="accept",
            expected_version=0,
            expected_debit_fingerprint=transfer["debit"]["fingerprint"],
            expected_credit_fingerprint=transfer["credit"]["fingerprint"],
            source=transfer["source"],
        )
        arrived = snapshot()
        self.assertEqual(arrived, before)

        # An explicit user expense annotation is never overridden by in_transit.
        self.add_transaction("a", "manual-expense", amount="100", booking_date="2027-01-02")
        self.metadata("a", "manual-expense", {"creditor_accounts": [number("savings")]})
        self.annotation(reference="manual-expense", category_id=self.categories["food"], kind="expense")
        self.assertEqual(self.read()["summary"]["spent"], "100")

    def test_in_transit_respects_explicit_source_and_rejected_transfer(self):
        txs = [
            month_tx("acc-a", "default-flight", amount="600", booking_date="2026-11-10", transaction_date="2026-11-10",
                     kind="expense", category_id=None, source="default"),
            month_tx("acc-a", "manual-flight", amount="100", booking_date="2026-11-10", transaction_date="2026-11-10",
                     kind="expense", category_id="cat-food", source="manual"),
            month_tx("acc-a", "rejected-flight", amount="200", booking_date="2026-11-10", transaction_date="2026-11-10",
                     kind="expense", category_id=None, source="default", transfer_status="rejected"),
            month_tx("acc-a", "ordinary", amount="50", booking_date="2026-11-10", transaction_date="2026-11-10",
                     kind="expense", category_id="cat-food", source="default"),
            month_tx("acc-a", "credit-same-key", amount="300", booking_date="2026-11-10", direction="CRDT",
                     kind="refund", category_id="cat-food", source="default"),
        ]
        evaluated_at = month_ts("2026-11-22T12:00:00Z")
        result = month_budget.evaluate_monthly_budget(
            owner="owner",
            period="2026-11",
            currency="PLN",
            evaluated_at=evaluated_at,
            transactions=txs,
            transfers=(),
            scan_limited=False,
            categories=[month_cat("cat-salary", "Salary"), month_cat("cat-food", "Food")],
            rules=(),
            identities={"acc-a": [], "acc-b": []},
            limits=(),
            account_component_timestamps={"acc-a": evaluated_at, "acc-b": evaluated_at},
            account_kinds={},
            settings=month_budget.MonthBudgetSettings(income_category_ids=("cat-salary",)),
            in_transit_keys=frozenset({
                ("acc-a", "default-flight"),
                ("acc-a", "manual-flight"),
                ("acc-a", "rejected-flight"),
                ("acc-a", "credit-same-key"),
            }),
        )
        # manual (100) + rejected (200) + ordinary (50) - refund (300) = 50; default-flight (600) is excluded.
        self.assertEqual(result["summary"]["spent"], "50")


if __name__ == "__main__":
    unittest.main()
