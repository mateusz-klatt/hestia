"""For how many months the savings cover the recent spending (#772). Synthetic data only."""
from __future__ import annotations

from datetime import datetime
import json
import os
import unittest
from unittest import mock

from hestia import api_contract, db
from hestia.budget import analytics_views as views
from hestia.budget import household_views, money, month_budget
from hestia.budget.savings_runway import SavingsRunway
from tests.test_budget_analytics_views import ProjectionCase
from tests.test_budget_money import account as money_account, balance
from tests.test_budget_month import _cat, _tx

SECRET = b"synthetic-one-off-secret"
SETTINGS = month_budget.MonthBudgetSettings(
    income_category_ids=("cat-salary",),
    pass_through=month_budget.PassThroughSettings(rent_category_id="cat-rent", mortgage_category_id="cat-mortgage"),
)
CATEGORIES = [_cat(f"cat-{name}", name.title()) for name in ("salary", "rent", "mortgage", "food")]
# Six thousand saved, and 1000, 2000 and 3000 spent in the three months before January: the example of the issue.
EXAMPLE = (("1000", "2026-10-10"), ("2000", "2026-11-10"), ("3000", "2026-12-10"))


def at(day):
    return datetime.fromisoformat(f"{day}T12:00:00+00:00").timestamp()


def savings(identifier="save", available="6000", *, currency="PLN", status="available", kind="savings",
            read="2027-01-14"):
    """An account as the money overview lists it, with what the figure reads. ``read`` is the day of its balance."""
    return {"account_id": identifier, "kind": kind, "currency": currency, "available": available, "status": status,
            "fetched_at": None if read is None else at(read)}


def estimate(status="available", *, saved="6000", on="2027-01-14", spending="2000", months="3.0", first="2026-10",
             last="2026-12"):
    return {"status": status, "savings": saved, "balance_date": on, "monthly_spending": spending, "months": months,
            "from": first, "to": last}


def unknown(identifier="save", **changes):
    """A savings account whose balance the bank didn't give."""
    return savings(identifier, None, status="unavailable", **changes)


def observe(subject, amount, day, direction="DBIT", kind="expense"):
    return subject.observe({}, direction=direction, kind=kind, category_id=None, amount=amount, report_date=day)


class RunwayCase(unittest.TestCase):
    def runway(self, *spent, undecided=(), accounts=None, today="2027-01-15", currency="PLN", stale=False,
               scan_limited=False, history=True):
        """The figure for rows of ``(amount, day)`` or ``(amount, day, direction, kind)``.

        ``history`` adds one older row, so that the ledger reaches back before the three months. The rows of
        ``undecided`` may still turn out to be transfers, and the month evaluation says so for those that count.
        """
        subject = SavingsRunway(evaluation_date=today, currency=currency,
                                money={"accounts": [savings()] if accounts is None else accounts})
        for found in [("1", "2025-06-01")] * history + list(spent):
            observe(subject, *found)
        for found in undecided:
            if observe(subject, *found):
                subject.to_review()
        result = subject.evaluate(stale=stale, scan_limited=scan_limited)
        if result is not None:
            api_contract.BudgetAnalyticsSavingsRunway.model_validate(json.loads(json.dumps(result)))
        return result


class RunwayTests(RunwayCase):
    def test_the_savings_divided_by_the_average_of_three_complete_months(self):
        self.assertEqual(self.runway(*EXAMPLE), estimate())

    def test_months_are_rounded_down_and_never_below_zero(self):
        even = (("2100", "2026-10-10"), ("2100", "2026-11-10"), ("2100", "2026-12-10"))
        self.assertEqual(self.runway(*even), estimate(spending="2100", months="2.8"))
        self.assertEqual(self.runway(*even, accounts=[savings(available="2099.99")]),
                         estimate(saved="2099.99", spending="2100", months="0.9"))
        self.assertEqual(self.runway(*even, accounts=[savings(available="0")]),
                         estimate(saved="0", spending="2100", months="0.0"))
        self.assertEqual(self.runway(*even, accounts=[savings(available="-50")]),
                         estimate(saved="-50", spending="2100", months="0.0"))
        self.assertEqual(self.runway(*even, accounts=[savings(available="210000")]),
                         estimate(saved="210000", spending="2100", months="100.0"))

    def test_months_follow_the_published_average(self):
        """The average is rounded to cents first, so that the two amounts give the months."""
        self.assertEqual(self.runway(("100.01", "2026-11-10")), estimate(spending="33.34", months="179.9"))
        self.assertEqual(self.runway(("0.02", "2026-11-10")), estimate(spending="0.01", months="600000.0"))

    def test_a_refund_lowers_the_spending_and_other_payments_do_not_count(self):
        day = "2026-11-20"
        result = self.runway(
            ("3000", "2026-10-10"), ("3000", "2026-11-10"), ("3300", "2026-12-10"),
            ("300", "2026-12-12", "CRDT", "refund"),
            ("999", day, "DBIT", "transfer"), ("999", day, "DBIT", "excluded"), ("999", day, "DBIT", "refund"),
            ("999", day, "CRDT", "income"), ("999", day, "CRDT", "unclassified_credit"),
            ("999", day, "CRDT", "expense"))
        self.assertEqual(result, estimate(spending="3000", months="2.0"))

    def test_only_the_three_complete_months_count(self):
        result = self.runway(("5000", "2026-09-30"), ("1000", "2026-10-01"), ("2000", "2026-11-15"),
                             ("3000", "2026-12-31"), ("7000", "2027-01-01"), ("7000", "2027-01-15"))
        self.assertEqual(result, estimate())

    def test_the_three_months_follow_the_calendar(self):
        result = self.runway(("9000", "2025-11-30"), ("1000", "2025-12-01"), ("2000", "2026-01-31"),
                             ("3000", "2026-02-28"), ("7000", "2026-03-01"), today="2026-03-31")
        self.assertEqual(result, estimate(first="2025-12", last="2026-02"))

    def test_without_older_rows_there_is_no_estimate(self):
        """Three months that the ledger may not cover would make the savings last too long."""
        self.assertEqual(self.runway(*EXAMPLE, history=False), estimate("no_history", spending=None, months=None))
        # The first day of the three months is no proof either.
        self.assertEqual(self.runway(("6000", "2026-10-01"), history=False),
                         estimate("no_history", spending=None, months=None))

    def test_without_spending_there_is_no_estimate(self):
        self.assertEqual(self.runway(), estimate("no_spending", spending="0", months=None))
        self.assertEqual(self.runway(("0.01", "2026-11-10")), estimate("no_spending", spending="0", months=None))
        self.assertEqual(self.runway(("100", "2026-11-10"), ("400", "2026-11-12", "CRDT", "refund")),
                         estimate("no_spending", spending="-100", months=None))
        # Incomplete data doesn't matter then: there is nothing to mark.
        self.assertEqual(self.runway(stale=True)["status"], "no_spending")

    def test_a_balance_that_is_unknown_or_out_of_date_makes_it_partial(self):
        one_unknown = [savings("first", "4000"), unknown("second")]
        self.assertEqual(self.runway(*EXAMPLE, accounts=one_unknown), estimate("partial", saved="4000", months="2.0"))
        old = [savings("first", "4000"), savings("second", "2000", status="stale")]
        self.assertEqual(self.runway(*EXAMPLE, accounts=old), estimate("partial"))
        self.assertEqual(self.runway(*EXAMPLE, accounts=old[:1]), estimate(saved="4000", months="2.0"))

    def test_transactions_that_are_out_of_date_make_it_partial(self):
        self.assertEqual(self.runway(*EXAMPLE, stale=True), estimate("partial"))

    def test_only_a_row_that_changes_the_spending_is_worth_a_review(self):
        subject = SavingsRunway(evaluation_date="2027-01-15", currency="PLN", money={"accounts": [savings()]})
        day = "2026-11-20"
        self.assertTrue(observe(subject, "100", day))
        self.assertTrue(observe(subject, "100", day, "CRDT", "refund"))
        self.assertEqual([observe(subject, "0", day), observe(subject, "0", day, "CRDT", "refund")], [False, False])
        for direction, kind in (("DBIT", "transfer"), ("DBIT", "excluded"), ("DBIT", "refund"), ("CRDT", "income"),
                                ("CRDT", "expense")):
            self.assertFalse(observe(subject, "100", day, direction, kind), (direction, kind))
        # Neither before the three months nor after them.
        self.assertEqual([observe(subject, "100", "2026-09-30"), observe(subject, "100", "2027-01-01")], [False, False])

    def test_a_payment_that_may_be_a_transfer_makes_it_partial(self):
        """It counts as the budget classifies it today, and the month of such a payment is provisional too."""
        pending = ("12000", "2026-10-10")
        self.assertEqual(self.runway(*EXAMPLE, undecided=[pending]), estimate("partial", spending="6000", months="1.0"))
        self.assertEqual(self.runway(*EXAMPLE, pending), estimate(spending="6000", months="1.0"))
        refund = ("300", "2026-12-12", "CRDT", "refund")
        self.assertEqual(self.runway(*EXAMPLE, undecided=[refund]), estimate("partial", spending="1900", months="3.1"))
        # Only a payment that changes the spending of the three months matters.
        others = [("12000", "2026-09-30"), ("12000", "2027-01-02"), ("0", "2026-11-11"),
                  ("12000", "2026-11-11", "CRDT", "income"), ("12000", "2026-11-11", "DBIT", "transfer")]
        self.assertEqual(self.runway(*EXAMPLE, undecided=others), estimate())

    def test_a_limited_search_for_transfers_makes_it_partial(self):
        self.assertEqual(self.runway(*EXAMPLE, scan_limited=True), estimate("partial"))
        # Without a payment that counts there is nothing that the search could have missed.
        self.assertEqual(self.runway(scan_limited=True), estimate("no_spending", spending="0", months=None))

    def test_without_a_known_balance_there_is_no_figure(self):
        """An unknown balance is never shown as zero."""
        nothing = estimate("no_balance", saved=None, on=None, months=None)
        self.assertEqual(self.runway(*EXAMPLE, accounts=[unknown()]), nothing)
        self.assertEqual(self.runway(*EXAMPLE, accounts=[unknown("first"), unknown("second")]), nothing)
        # A balance of zero is known: the savings last for no time at all.
        self.assertEqual(self.runway(*EXAMPLE, accounts=[savings(available="0")]), estimate(saved="0", months="0.0"))
        self.assertEqual(self.runway(*EXAMPLE, accounts=[savings(available="0"), unknown("second")]),
                         estimate("partial", saved="0", months="0.0"))

    def test_the_first_status_that_applies_counts(self):
        # No balance comes before everything. The spending is still given if the history allows it.
        self.assertEqual(self.runway(*EXAMPLE, accounts=[unknown()], history=False),
                         estimate("no_balance", saved=None, on=None, spending=None, months=None))
        self.assertEqual(self.runway(accounts=[unknown()], stale=True),
                         estimate("no_balance", saved=None, on=None, spending="0", months=None))
        # Then the history, then the spending, and only then incomplete data.
        self.assertEqual(self.runway(history=False, stale=True), estimate("no_history", spending=None, months=None))
        self.assertEqual(self.runway(stale=True), estimate("no_spending", spending="0", months=None))
        self.assertEqual(self.runway(*EXAMPLE, stale=True), estimate("partial"))
        # A payment that may be a transfer and a limited search change none of the first three.
        doubts = {"undecided": [("100", "2026-11-10"), ("400", "2026-11-12", "CRDT", "refund")], "scan_limited": True}
        self.assertEqual(self.runway(accounts=[unknown()], **doubts),
                         estimate("no_balance", saved=None, on=None, spending="-100", months=None))
        self.assertEqual(self.runway(history=False, **doubts), estimate("no_history", spending=None, months=None))
        self.assertEqual(self.runway(**doubts), estimate("no_spending", spending="-100", months=None))

    def test_the_balance_has_the_day_of_its_oldest_reading(self):
        newer, older = savings("first", "4000", read="2027-01-14"), savings("second", "2000", read="2027-01-09")
        self.assertEqual(self.runway(*EXAMPLE, accounts=[newer, older]), estimate(on="2027-01-09"))
        # The day is the one in Warsaw: half past eleven in the evening in UTC is the next day there.
        late = savings() | {"fetched_at": datetime.fromisoformat("2027-01-09T23:30:00+00:00").timestamp()}
        self.assertEqual(self.runway(*EXAMPLE, accounts=[late]), estimate(on="2027-01-10"))
        # Only a balance that is added up counts.
        left_out = unknown("second", read="2026-12-01")
        self.assertEqual(self.runway(*EXAMPLE, accounts=[newer, left_out]),
                         estimate("partial", saved="4000", months="2.0"))
        # A balance without the time of its reading has no day.
        undated = savings("second", "2000", status="stale", read=None)
        self.assertEqual(self.runway(*EXAMPLE, accounts=[newer, undated]), estimate("partial"))
        self.assertEqual(self.runway(*EXAMPLE, accounts=[undated]),
                         estimate("partial", saved="2000", on=None, months="1.0"))

    def test_an_account_without_a_currency_can_be_a_savings_account(self):
        nameless = unknown("nameless", currency=None)
        self.assertEqual(self.runway(*EXAMPLE, accounts=[savings(), nameless]), estimate("partial"))
        self.assertEqual(self.runway(*EXAMPLE, accounts=[nameless]),
                         estimate("no_balance", saved=None, on=None, months=None))

    def test_nothing_without_a_savings_account_of_the_currency(self):
        self.assertIsNone(self.runway(*EXAMPLE, accounts=[]))
        self.assertIsNone(self.runway(*EXAMPLE, accounts=[savings(kind="current"), savings(kind="other")]))
        euro = [savings(currency="EUR")]
        self.assertIsNone(self.runway(*EXAMPLE, accounts=euro))
        self.assertEqual(self.runway(*EXAMPLE, accounts=euro, currency="EUR"), estimate())
        # Accounts of two currencies are never added up.
        both = [savings("pln", "6000"), savings("eur", "100000", currency="EUR", read="2026-12-01")]
        self.assertEqual(self.runway(*EXAMPLE, accounts=both), estimate())


def row(reference, amount, day, *, account="daily", credit=False, kind="expense", category="cat-food", **changes):
    """A booked payment that the owner has given a kind and a category."""
    return _tx(account, reference, amount=amount, direction="CRDT" if credit else "DBIT", booking_date=day,
               transaction_date=day, kind=kind, category_id=category, source="manual", observed_at=at("2026-09-01"),
               **changes)


# The ledger starts in September. January's budget is 8000.
LEDGER = (
    row("first", "1", "2026-09-10"),
    row("october", "1000", "2026-10-10"), row("november", "2000", "2026-11-10"), row("december", "3000", "2026-12-10"),
    row("salary", "8000", "2027-01-02", credit=True, kind="income", category="cat-salary"),
    row("january", "700", "2027-01-05"),
)


class BudgetCase(unittest.TestCase):
    def evaluate(self, *rows, today="2027-01-15", settings=SETTINGS, accounts=None, read=None, kinds=None,
                 period=None, with_runway=True, scan_limited=False):
        """The month budget with the figure, from a real money overview. ``read`` says when accounts were last read."""
        now = at(today)
        if accounts is None:
            accounts = [money_account("daily", "current", [balance("ITAV", "3000")], fetched_at=now - 3600),
                        money_account("save", "savings", [balance("ITAV", "6000")], fetched_at=now - 3600)]
        kinds = {"daily": "current", "save": "savings"} if kinds is None else kinds
        overview = money.evaluate_money(evaluated_at=now, accounts=accounts, transactions=rows, categories=CATEGORIES,
                                        settings=settings)

        def options():
            # It keeps what it has seen, so every evaluation needs its own.
            runway = SavingsRunway(evaluation_date=today, currency="PLN", money=overview) if with_runway else None
            return {
                "owner": "owner", "period": period, "currency": "PLN", "evaluated_at": now, "transactions": rows,
                "transfers": (), "scan_limited": scan_limited, "categories": CATEGORIES, "rules": (),
                "identities": {name: [] for name in kinds}, "limits": (),
                "account_component_timestamps": {name: now - 3600 for name in kinds} | (read or {}),
                "account_kinds": kinds, "settings": settings, "one_off_secret": SECRET, "savings_runway": runway}

        budget = month_budget.evaluate_monthly_budget(**options())
        api_contract.BudgetAnalyticsMonthlyBudget.model_validate(json.loads(json.dumps(budget)))
        self.assertEqual(month_budget.evaluate_monthly_budget_charts(**options())["budget"], budget)
        return budget


class BudgetRunwayTests(BudgetCase):
    def test_the_month_budget_carries_the_figure(self):
        budget = self.evaluate(*LEDGER)
        self.assertEqual(budget["savings_runway"], estimate(on="2027-01-15"))
        # The month's own figures don't change.
        self.assertEqual(budget["summary"], {"start_budget": "8000", "spent": "700", "remaining": "7300"})
        self.assertEqual(self.evaluate(*LEDGER, with_runway=False),
                         {key: value for key, value in budget.items() if key != "savings_runway"})

    def test_a_payment_in_another_currency_does_not_count(self):
        euro = row("euro", "9000", "2026-11-11")
        euro["payload"]["currency"] = "EUR"
        self.assertEqual(self.evaluate(*LEDGER, euro)["savings_runway"], estimate(on="2027-01-15"))

    def test_an_instalment_counts_in_full_although_rent_covers_it(self):
        rows = [*LEDGER]
        for month in ("2026-10", "2026-11", "2026-12"):
            rows.append(row(f"loan-{month}", "1500", f"{month}-05", category="cat-mortgage"))
            rows.append(row(f"rent-{month}", "1500", f"{month}-03", credit=True, kind="income", category="cat-rent"))
        # The budget of December leaves out what the rent covered.
        self.assertEqual(self.evaluate(*rows, period="2026-12", with_runway=False)["summary"]["spent"], "3000")
        self.assertEqual(self.evaluate(*rows)["savings_runway"],
                         estimate(on="2027-01-15", spending="3500", months="1.7"))

    def test_the_repayment_of_a_card_is_no_spending(self):
        """The purchase on the card counts once. Its repayment from the current account is a transfer."""
        purchase = row("card-purchase", "900", "2026-11-20", account="card")
        repayment = _tx("daily", "card-repayment", amount="900", booking_date="2026-12-02",
                        transaction_date="2026-12-02", observed_at=at("2026-09-01"))
        repayment["payload"]["remittance_information"] = ["Spłata karty kredytowej"]
        kinds = {"daily": "current", "save": "savings", "card": "credit_card"}
        result = self.evaluate(*LEDGER, purchase, repayment, kinds=kinds)["savings_runway"]
        self.assertEqual(result, estimate(on="2027-01-15", spending="2300", months="2.6"))

    def test_a_payment_that_may_still_be_a_transfer_makes_it_partial(self):
        """12000 left the account in October. Nobody has said yet whether it went to an own account."""
        pending = row("pending", "12000", "2026-10-10", transfer_status="review")
        budget = self.evaluate(*LEDGER, pending)
        self.assertEqual(budget["savings_runway"], estimate("partial", on="2027-01-15", spending="6000", months="1.0"))
        # January's own figures aren't provisional: the payment isn't one of January.
        self.assertFalse(budget["coverage"]["provisional"])
        # October says the same about itself.
        self.assertTrue(self.evaluate(*LEDGER, pending, period="2026-10", with_runway=False)["coverage"]["provisional"])
        accepted = row("pending", "12000", "2026-10-10", kind="transfer", transfer_status="accepted")
        self.assertEqual(self.evaluate(*LEDGER, accepted)["savings_runway"], estimate(on="2027-01-15"))
        for status in ("suggested", "boundary"):
            waiting = row("pending", "12000", "2026-10-10", transfer_status=status)
            self.assertEqual(self.evaluate(*LEDGER, waiting)["savings_runway"]["status"], "partial", status)

    def test_a_payment_in_doubt_matters_only_if_it_changes_the_spending(self):
        others = [row("older", "500", "2026-09-15", transfer_status="review"),
                  row("this-month", "500", "2027-01-04", transfer_status="review"),
                  row("nothing", "0", "2026-11-11", transfer_status="review"),
                  row("came-in", "500", "2026-11-12", credit=True, kind="income", category="cat-salary",
                      transfer_status="review")]
        self.assertEqual(self.evaluate(*LEDGER, *others)["savings_runway"], estimate(on="2027-01-15"))
        refund = row("came-back", "300", "2026-12-12", credit=True, kind="refund", transfer_status="review")
        self.assertEqual(self.evaluate(*LEDGER, refund)["savings_runway"],
                         estimate("partial", on="2027-01-15", spending="1900", months="3.1"))

    def test_a_card_repayment_that_names_no_known_card_makes_it_partial(self):
        """Without a selected card it stays an expense, and nobody knows whether its purchases count a second time."""
        repayment = _tx("daily", "card-repayment", amount="900", booking_date="2026-12-02",
                        transaction_date="2026-12-02", observed_at=at("2026-09-01"))
        repayment["payload"]["remittance_information"] = ["Spłata karty kredytowej"]
        self.assertEqual(self.evaluate(*LEDGER, repayment)["savings_runway"],
                         estimate("partial", on="2027-01-15", spending="2300", months="2.6"))

    def test_a_limited_search_for_transfers_makes_it_partial(self):
        self.assertEqual(self.evaluate(*LEDGER, scan_limited=True)["savings_runway"],
                         estimate("partial", on="2027-01-15"))
        quiet = [found for found in LEDGER if not "2026-10" <= found["payload"]["booking_date"][:7] <= "2026-12"]
        self.assertEqual(self.evaluate(*quiet, scan_limited=True)["savings_runway"],
                         estimate("no_spending", on="2027-01-15", spending="0", months=None))

    def test_an_account_that_was_not_read_makes_it_partial(self):
        budget = self.evaluate(*LEDGER, read={"daily": at("2026-12-01")})
        self.assertEqual(budget["coverage"]["stale_selected_accounts"], 1)
        self.assertEqual(budget["savings_runway"], estimate("partial", on="2027-01-15"))

    def test_a_savings_account_without_a_balance_gives_no_figure(self):
        now = at("2027-01-15")
        accounts = [money_account("daily", "current", [balance("ITAV", "3000")], fetched_at=now - 3600),
                    money_account("save", "savings", [], fetched_at=now - 3600)]
        self.assertEqual(self.evaluate(*LEDGER, accounts=accounts)["savings_runway"],
                         estimate("no_balance", saved=None, on=None, months=None))

    def test_a_balance_that_was_read_long_ago_makes_it_partial(self):
        now = at("2027-01-15")
        accounts = [money_account("daily", "current", [balance("ITAV", "3000")], fetched_at=now - 3600),
                    money_account("save", "savings", [balance("ITAV", "6000")], fetched_at=at("2026-12-20"))]
        self.assertEqual(self.evaluate(*LEDGER, accounts=accounts)["savings_runway"],
                         estimate("partial", on="2026-12-20"))

    def test_nothing_without_a_savings_account(self):
        now = at("2027-01-15")
        accounts = [money_account("daily", "current", [balance("ITAV", "3000")], fetched_at=now - 3600)]
        self.assertIsNone(self.evaluate(*LEDGER, accounts=accounts, kinds={"daily": "current"})["savings_runway"])

    def test_without_a_configured_budget_the_evaluation_adds_nothing(self):
        self.assertNotIn("savings_runway", self.evaluate(*LEDGER, settings=None))


class StoredCase(ProjectionCase):
    """Account ``a`` pays, account ``b`` holds 9000 of savings. Today is 3 January."""

    def setUp(self):
        super().setUp()
        self.now = at("2027-01-03")
        views.clear_projection_cache()
        self.addCleanup(views.clear_projection_cache)
        self.categories = {name: self.store.create_category("owner", f"Synthetic {name}")["id"]
                           for name in ("salary", "food")}
        self.pay("food", "1", "2026-09-10")
        for amount, day in EXAMPLE:
            self.pay("food", amount, day)
        self.pay("salary", "8000", "2027-01-02", kind="income")
        with self.sessions.begin() as session:
            for name in "cd":
                session.get(db.BudgetAccount, self.accounts[name]).enabled = False
            for name, kind, amount in (("a", "current", "3000"), ("b", "savings", "9000")):
                found = session.get(db.BudgetAccount, self.accounts[name])
                found.kind, found.kind_confirmed_at = kind, 1.0
                found.balances_json = json.dumps([balance("ITAV", amount)])
                for operation in ("balances", "transactions"):
                    session.merge(db.BudgetComponent(account_id=found.id, operation=operation,
                                                     last_success=self.now - 60))
        self.configure({"income_category_ids": [self.categories["salary"]]})

    def configure(self, settings):
        patcher = mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: json.dumps({"owner": settings})})
        patcher.start()
        self.addCleanup(patcher.stop)

    def pay(self, category, amount, day, *, kind="expense"):
        reference = f"{category}-{day}-{amount}"
        self.add_transaction("a", reference, amount=amount, booking_date=day, transaction_date=day,
                             credit_debit_indicator="CRDT" if kind == "income" else "DBIT")
        self.annotation(reference=reference, category_id=self.categories[category], kind=kind)

    def read(self, **options):
        options = {"include_forecast": True, "include_savings_runway": True, **options}
        budget = self.store.monthly_budget("owner", **options)
        self.assertEqual(self.store.monthly_budget_charts("owner", **options)["budget"], budget)
        api_contract.BudgetAnalyticsMonthlyBudget.model_validate(json.loads(json.dumps(budget)))
        return budget


class StoredRunwayTests(StoredCase):
    def test_the_figure_comes_from_the_ledger_and_the_balances(self):
        self.assertEqual(self.read()["savings_runway"], estimate(saved="9000", on="2027-01-03", months="4.5"))

    def test_the_money_overview_is_made_once_for_the_forecast_and_the_figure(self):
        with mock.patch.object(views.money_mod, "evaluate_money", wraps=views.money_mod.evaluate_money) as made:
            self.assertIsNotNone(self.store.monthly_budget("owner", include_forecast=True,
                                                           include_savings_runway=True)["savings_runway"])
        self.assertEqual(made.call_count, 1)

    def test_only_a_client_that_knows_it_gets_the_key(self):
        known, older = self.read(), self.read(include_savings_runway=False)
        self.assertNotIn("savings_runway", older)
        self.assertEqual(older, {key: value for key, value in known.items() if key != "savings_runway"})

    def test_null_for_a_past_month_without_the_forecast_and_without_a_budget(self):
        self.assertIsNone(self.read(period="2026-12")["savings_runway"])
        self.assertIsNone(self.read(include_forecast=False)["savings_runway"])
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: ""}):
            self.assertIsNone(self.read()["savings_runway"])

    def test_null_without_a_savings_account(self):
        with self.sessions.begin() as session:
            session.get(db.BudgetAccount, self.accounts["b"]).kind = "other"
        views.clear_projection_cache()
        self.assertIsNone(self.read()["savings_runway"])

    def test_the_household_view_never_carries_it(self):
        """That view is for a member with a grant. It names the keys that it passes on."""
        self.assertNotIn("savings_runway", household_views._BUDGET_KEYS + household_views._NEGOTIATED_BUDGET_KEYS)


if __name__ == "__main__":
    unittest.main()
