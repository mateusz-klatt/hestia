"""The month's result, its settlement with savings, and the savings transfers (#560). Synthetic data only."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from hestia import api_contract, db
from hestia.budget import analytics_core as core
from hestia.budget import analytics_views as views
from hestia.budget import month_budget, month_result, own_transfers
from hestia.budget.transfer_match import MAX_IDENTIFIERS, TransferMatchLimitError
from tests.migration_head import HEAD
from tests.test_budget_analytics_views import ProjectionCase
from tests.test_budget_money import balance
from tests.test_budget_month import _cat, _tx

SECRET = b"synthetic-one-off-secret"
SETTINGS = month_budget.MonthBudgetSettings(
    income_category_ids=("cat-salary",),
    pass_through=month_budget.PassThroughSettings(rent_category_id="cat-rent", mortgage_category_id="cat-mortgage"),
)
CATEGORIES = [_cat(f"cat-{name}", name.title()) for name in ("salary", "rent", "mortgage", "food", "gift")]
KINDS = {"daily": "current", "joint": "current", "savings": "savings", "deposit": "savings", "card": "credit_card",
         "broker": "other", "new": None}


def at(day, hour=12):
    return datetime.fromisoformat(f"{day}T{hour:02d}:00:00+00:00").timestamp()


def number(account):
    return {"scheme": "IBAN", "identification": f"SYNTHETIC-{account.upper()}"}


def row(reference, amount, day, account="daily", *, credit=False, names=None, booked=None, text=None, status="none",
        **changes):
    """A booked payment. ``names`` is the account that the bank gives for the other side."""
    metadata = None if names is None else {"debtor_accounts" if credit else "creditor_accounts": [number(names)]}
    result = _tx(account, reference, amount=amount, direction="CRDT" if credit else "DBIT", booking_date=booked or day,
                 transaction_date=day, metadata=metadata, transfer_status=status, observed_at=at("2026-09-01"), **changes)
    if text is not None:
        result["payload"]["remittance_information"] = [text]
    return result


def spend(amount, day, category="cat-food", **changes):
    return row(f"spend-{day}-{amount}", amount, day, kind="expense", category_id=category, **changes)


def salary(amount, day, **changes):
    return row(f"salary-{day}-{amount}", amount, day, credit=True,
               **{"kind": "income", "category_id": "cat-salary", **changes})


def left(amount, day, account="daily", **changes):
    """Money that left an account and that the budget leaves out."""
    return row(f"left-{account}-{day}-{amount}", amount, day, account, **{"kind": "excluded", **changes})


def came(amount, day, account="daily", **changes):
    """Money that reached an account. Nobody has said what it is, so the budget leaves it out."""
    return row(f"came-{account}-{day}-{amount}", amount, day, account, credit=True, **changes)


def moving(direction, amount, amount_now=None):
    return {"direction": direction, "amount": amount, "amount_now": amount_now}


def pair(debit, credit, status="accepted"):
    """The owner's decision about two payments, as the projection shows it."""
    if status == "accepted":
        for item in (debit, credit):
            item["effective"] = {"kind": "transfer", "category_id": None, "source": "transfer", "rule_id": None}
    return {"status": status, **{side: {"account_id": item["account_id"], "entry_reference": item["entry_reference"],
                                        "date": core.effective_date(item["payload"])}
                                 for side, item in (("debit", debit), ("credit", credit))}}


class ResultCase(unittest.TestCase):
    def evaluate(self, *rows, now=None, today="2027-01-03", period=None, settled=None, transfers=(), kinds=KINDS,
                 settings=SETTINGS, currency="PLN", savings_known=True, read=None, scan_limited=False, charts=False):
        """The month budget with its result. ``read`` maps accounts to when they were last read."""
        now = at(today) if now is None else now
        accounts = [{"id": name, "kind": kind or "unknown", "kind_confirmed_at": kind and 1.0}
                    for name, kind in kinds.items()]
        identities = {name: [number(name)] for name in kinds}
        options = {
            "owner": "owner", "period": period, "currency": currency, "evaluated_at": now, "transactions": rows,
            "transfers": transfers, "scan_limited": scan_limited, "categories": CATEGORIES, "rules": (),
            "identities": identities, "limits": (),
            "account_component_timestamps": {name: now for name in kinds} | (read or {}),
            "account_kinds": {name: kind for name, kind in kinds.items() if kind}, "settings": settings,
            "one_off_secret": SECRET,
            "month_result": month_result.MonthResult(
                owner="owner", period=period, currency=currency, evaluated_at=now, settings=settings,
                accounts=accounts, identities=identities, transfers=transfers, savings_known=savings_known,
                settled=settled)}
        budget = month_budget.evaluate_monthly_budget(**options)
        api_contract.BudgetAnalyticsMonthlyBudget.model_validate(json.loads(json.dumps(budget)))
        if charts:
            options["month_result"] = month_result.MonthResult(
                owner="owner", period=period, currency=currency, evaluated_at=now, settings=settings,
                accounts=accounts, identities=identities, transfers=transfers, savings_known=savings_known,
                settled=settled)
            self.assertEqual(month_budget.evaluate_monthly_budget_charts(**options)["budget"], budget)
        return budget


class MonthResultTests(ResultCase):
    def result(self, *rows, **options):
        """December's result. January's response and December's own say the same."""
        found = self.evaluate(*rows, charts=True, **options)["month_result"]
        own = self.evaluate(*rows, charts=True, **options, period="2026-12")
        self.assertEqual(own["month_result"], found)
        if found is not None:
            self.assertEqual((found["period"], found["amount"]), ("2026-12", own["summary"]["remaining"]))
        return found

    def test_below_above_and_at_zero(self):
        for spent, amount, move in (("8350.10", "-350.1", moving("from_savings", "350.1")),
                                    ("7800", "200", moving("to_savings", "200")),
                                    ("8000.00", "0", None)):
            with self.subTest(spent=spent):
                self.assertEqual(self.result(salary("8000", "2026-12-01"), spend(spent, "2026-12-10")), {
                    "period": "2026-12", "amount": amount, "move": move, "status": "provisional",
                    "waiting_for": ["late_purchases"], "final_on": "2027-01-08", "settled": None})

    def test_a_purchase_booked_after_the_month_end_changes_the_result(self):
        rows = (salary("8000", "2026-12-01"), spend("8350", "2026-12-10"),
                spend("20", "2026-12-30", booked="2027-01-04"), spend("99", "2027-01-02"))
        self.assertEqual(self.result(*rows)["amount"], "-350")
        self.assertEqual(self.result(*rows, today="2027-01-04")["amount"], "-370")

    def test_it_is_final_a_week_after_the_month_end_if_every_account_was_read(self):
        rows = (salary("8000", "2026-12-01"),)
        for now, read, waiting_for in (
            (at("2027-01-07", 22), {}, ["late_purchases"]),
            (at("2027-01-07", 23), {}, []),  # Midnight in Warsaw.
            (at("2027-01-20"), {"daily": at("2027-01-07", 22)}, ["unread_accounts"]),
            (at("2027-01-20"), {"daily": at("2027-01-07", 23)}, []),
            (at("2027-01-20"), {"card": at("2026-12-31")}, ["unread_accounts"]),
            (at("2027-01-20"), {"new": None}, ["unread_accounts"]),
            (at("2027-01-20"), {"savings": at("2026-12-31")}, ["unread_accounts"]),
            (at("2027-01-20"), {"savings": None, "deposit": None, "broker": None}, []),  # They never had payments.
        ):
            with self.subTest(now=now, read=read):
                result = self.result(*rows, now=now, read=read)
                self.assertEqual((result["waiting_for"], result["status"]),
                                 (waiting_for, "provisional" if waiting_for else "final"))

    def test_an_account_read_only_from_a_file_counts_as_read_then(self):
        late = salary("8000", "2026-12-01")
        late["observed_at"] = at("2027-01-09")
        self.assertEqual(self.result(late, today="2027-01-20", read={"daily": None})["waiting_for"], [])

    def test_possible_transfers_keep_it_provisional(self):
        rows = (salary("8000", "2026-12-01"), spend("500", "2026-12-10"))
        undecided = spend("300", "2026-12-11", status="suggested")
        for options, waiting_for in (({}, []), ({"scan_limited": True}, ["transfers_to_review"])):
            self.assertEqual(self.result(*rows, today="2027-01-20", **options)["waiting_for"], waiting_for)
        self.assertEqual(self.result(*rows, undecided, today="2027-01-20")["waiting_for"], ["transfers_to_review"])
        self.assertEqual(self.result(*rows, undecided)["waiting_for"], ["late_purchases", "transfers_to_review"])
        in_january = spend("300", "2027-01-11", status="suggested")
        self.assertEqual(self.result(*rows, in_january, today="2027-01-20")["waiting_for"], [])

    def test_rent_covers_the_mortgage_as_in_remaining(self):
        rows = (salary("8000", "2026-12-01"), spend("2000", "2026-12-05", "cat-mortgage"),
                salary("1500", "2026-12-06", category_id="cat-rent"), spend("7000", "2026-12-07"))
        self.assertEqual(self.result(*rows)["amount"], "500")

    def test_the_income_window_belongs_to_the_month(self):
        settings = month_budget.MonthBudgetSettings(income_category_ids=("cat-salary",), income_window_start_day=20)
        rows = (salary("100", "2026-11-19"), salary("8000", "2026-11-27"), salary("9000", "2026-12-28"),
                spend("7000", "2026-12-07"))
        self.assertEqual(self.result(*rows, settings=settings)["amount"], "1000")

    def test_the_running_month_shows_the_month_before_it(self):
        for period, shown in ((None, "2026-12"), ("2027-01", "2026-12"), ("2026-12", "2026-12"), ("2026-03", "2026-03")):
            self.assertEqual(month_result.ended_period(period, "2027-01"), shown)

    def test_there_is_no_result_without_a_budget_or_an_income(self):
        rows = (salary("8000", "2027-01-01"), spend("500", "2026-12-10"),
                salary("900", "2026-12-10", category_id="cat-gift"), salary("70", "2026-12-10", currency="EUR"))
        self.assertIsNone(self.result(*rows))
        self.assertIsNone(self.result(salary("8000", "2026-12-01"), settings=None))
        self.assertEqual(self.result(*rows, currency="EUR")["amount"], "70")

    def test_after_the_mark_only_the_difference_has_to_be_moved(self):
        for settled, spent, amount, move in (
            ("-350", "8350", "-350", None),
            ("-350", "8370", "-370", moving("from_savings", "20")),
            ("-350", "8340", "-340", moving("to_savings", "10")),
            ("200", "7820", "180", moving("from_savings", "20")),
            ("0", "7990", "10", moving("to_savings", "10")),
        ):
            with self.subTest(settled=settled, spent=spent):
                mark = {"on": "2027-01-03", "amount": settled}
                result = self.result(salary("8000", "2026-12-01"), spend(spent, "2026-12-10"), settled=mark)
                self.assertEqual((result["amount"], result["move"], result["settled"]), (amount, move, mark))

    def test_an_older_month_asks_for_a_transfer_only_if_it_was_marked(self):
        rows = (salary("8000", "2026-12-01"), spend("8350", "2026-12-10"))
        mark = {"on": "2027-01-03", "amount": "-330"}
        for today, settled, amount in (("2027-01-31", None, "350"), ("2027-02-01", None, None), ("2027-02-01", mark, "20")):
            with self.subTest(today=today, settled=settled):
                result = self.evaluate(*rows, today=today, period="2026-12", settled=settled)["month_result"]
                self.assertEqual((result["amount"], result["move"]), (
                    "-350", None if amount is None else moving("from_savings", amount)))

    def test_only_a_part_may_have_to_be_moved_now(self):
        result = month_result.MonthResult(
            owner="owner", period=None, currency="PLN", evaluated_at=at("2027-01-03"), settings=SETTINGS, accounts=(),
            identities={}, transfers=(), savings_known=True, settled=None)
        for direction, spent, cases in (
            ("to_savings", "1800", (("200.01", "200"), ("200", "200"), ("199.99", "199.99"), ("0", "0"), ("-0.01", "0"))),
            # The accounts have paid the missing 200 already. If they still have enough, nothing has to come from savings.
            ("from_savings", "2200", (("50", "0"), ("0", "0"), ("-0.01", "0.01"), ("-150", "150"), ("-200", "200"),
                                      ("-200.01", "200"))),
        ):
            for spare, amount_now in (*cases, (None, None)):
                with self.subTest(direction=direction, spare=spare):
                    found = result.evaluate(start_budget="2000", spent=spent, to_review=False, read_times={}, spare=spare)
                    self.assertEqual(found["move"], moving(direction, "200", amount_now))

    def test_a_surplus_moved_during_the_month_changes_nothing(self):
        rows = (salary("8000", "2026-12-01"), spend("7800", "2026-12-10"))
        moved = (left("5000", "2026-12-15", names="savings"), came("5000", "2026-12-15", "savings", names="daily"))
        self.assertEqual(self.result(*rows, *moved), self.result(*rows))
        plain, december = (self.evaluate(*rows, *extra, period="2026-12") for extra in ((), moved))
        self.assertEqual(december["summary"], plain["summary"])
        self.assertEqual((plain["savings_transfers"]["to_savings"], december["savings_transfers"]["to_savings"]),
                         ("0", "5000"))


class SavingsTransferTests(ResultCase):
    def transfers(self, *rows, period="2026-12", **options):
        return self.evaluate(*rows, period=period, charts=True, **options)["savings_transfers"]

    def assert_moved(self, found, *, to="0", out="0", back="0", into="0"):
        """``to`` and ``back`` are to and from savings. ``out`` and ``into`` went to or came from an unknown account."""
        self.assertEqual(found, {
            "status": "available" if out == into == "0" else "partial", "to_savings": to, "from_savings": back,
            "net": month_budget._sub_money(to, back), "unknown": {"outgoing": out, "incoming": into}})

    def test_a_transfer_with_both_sides_counts_once(self):
        def sides(first="daily", second="savings", *, debit=None, credit=None, booked="2026-12-10"):
            return (left("700", "2026-12-10", first, names=debit), came("700", booked, second, names=credit))

        for name, rows, moved in (
            ("both name each other", sides(debit="savings", credit="daily"), {"to": "700"}),
            ("only the debit names an account", sides(debit="savings"), {"to": "700"}),
            ("only the credit names an account", sides(credit="daily"), {"to": "700"}),
            ("no names, three days apart", sides(booked="2026-12-13"), {"to": "700"}),
            ("no names, four days apart", sides(booked="2026-12-14"), {"out": "700"}),
            ("a holiday in between", sides(debit="savings", booked="2026-12-17"), {"to": "700"}),
            ("from savings", sides("savings", "daily", debit="daily"), {"back": "700"}),
            ("from savings to a card", sides("savings", "card"), {"back": "700"}),
            ("between savings accounts", sides("savings", "deposit", debit="deposit"), {}),
            ("between current accounts", sides("daily", "joint", debit="joint"), {}),
        ):
            with self.subTest(name):
                self.assert_moved(self.transfers(*rows), **moved)

    def test_one_side_is_enough_if_it_names_the_account(self):
        for name, item, moved in (
            ("to savings", left("700", "2026-12-10", names="savings"), {"to": "700"}),
            ("from savings", came("700", "2026-12-10", names="savings"), {"back": "700"}),
            ("seen on the savings account", came("700", "2026-12-10", "savings", names="daily"), {"to": "700"}),
            ("to a current account", left("700", "2026-12-10", names="joint"), {}),
            ("to a broker", left("700", "2026-12-10", names="broker"), {}),
            ("other income from savings", salary("700", "2026-12-10", category_id="cat-gift", names="savings"),
             {"back": "700"}),
        ):
            with self.subTest(name):
                self.assert_moved(self.transfers(item), **moved)

    def test_an_accepted_pair_needs_no_names(self):
        debit, credit = left("700", "2026-12-10"), came("700", "2026-12-20", "savings")
        self.assert_moved(self.transfers(debit, credit, transfers=[pair(debit, credit)]), to="700")
        # One of the two accounts isn't selected any more, so only the other side is left in the ledger.
        debit, credit = left("700", "2026-12-10"), came("700", "2026-12-10", "savings")
        decision = pair(debit, credit, "boundary")
        self.assert_moved(self.transfers(debit, transfers=[decision]), to="700")
        self.assert_moved(self.transfers(credit, transfers=[decision]), to="700")
        # In the household view, an account that isn't selected is unknown.
        self.assert_moved(self.transfers(debit, transfers=[decision], kinds={"daily": "current"}), out="700")

    def test_a_pair_that_the_owner_rejected_stays_apart(self):
        for status in ("rejected", "undone"):
            debit, credit = left("700", "2026-12-10"), came("700", "2026-12-10", "savings")
            self.assert_moved(self.transfers(debit, credit, transfers=[pair(debit, credit, status)]), out="700")
        debit, credit = left("700", "2026-12-10"), came("700", "2026-12-10", "savings")
        self.assert_moved(self.transfers(debit, credit, transfers=[pair(debit, credit, "suggested")]), to="700")

    def test_what_the_budget_counts_is_no_transfer(self):
        credit = came("700", "2026-12-10", "savings", names="daily")
        self.assert_moved(self.transfers(spend("700", "2026-12-10", names="savings")))
        self.assert_moved(self.transfers(spend("700", "2026-12-10", names="savings"), credit))
        self.assert_moved(self.transfers(spend("700", "2026-12-10"), credit))
        self.assert_moved(self.transfers(left("700", "2026-12-10", "savings", names="daily"),
                                         salary("700", "2026-12-10", names="savings")))
        self.assert_moved(self.transfers(salary("700", "2026-12-10", names="savings", category_id="cat-rent")))
        # A purchase of the same amount doesn't take the place of the transfer.
        purchase = spend("700", "2026-12-10", account="joint")
        self.assert_moved(self.transfers(purchase, left("700", "2026-12-10"), came("700", "2026-12-10", "savings")),
                          to="700")

    def test_a_purchase_or_refund_of_the_same_amount_hides_no_transfer(self):
        refund = row("refund", "200", "2026-12-11", "joint", credit=True, kind="refund", category_id="cat-food")
        self.assert_moved(self.transfers(left("200", "2026-12-10"), refund), out="200")
        # The credit names the account that the transfer and the purchase left. The purchase is closer.
        self.assert_moved(self.transfers(left("700", "2026-12-09"), spend("700", "2026-12-10"),
                                         came("700", "2026-12-10", "savings", names="daily")), to="700")

    def test_payments_that_name_each_other_count_once(self):
        def sides(debit_day, credit_day, **changes):
            return (left("700", debit_day, names="savings", **changes),
                    came("700", credit_day, "savings", names="daily"))

        for name, rows, moved in (
            ("eight days later", sides("2026-12-10", "2026-12-18"), "700"),
            ("two weeks later", sides("2026-12-01", "2026-12-15"), "700"),
            ("two halves", sides("2026-12-01", "2026-12-16"), "1400"),
            ("it can't arrive long before it left", sides("2026-12-18", "2026-12-10"), "1400"),
            ("two late ones", (*sides("2026-12-01", "2026-12-10"), *sides("2026-12-02", "2026-12-12")), "1400"),
            ("the budget counts it as spending", sides("2026-12-10", "2026-12-18", kind="expense"), "0"),
            ("another account", (left("700", "2026-12-10", names="savings"),
                                 came("700", "2026-12-18", "deposit", names="daily")), "1400"),
        ):
            with self.subTest(name):
                self.assert_moved(self.transfers(*rows), to=moved)
        late = sides("2026-12-28", "2027-01-08")
        self.assert_moved(self.transfers(*late, today="2027-01-10"), to="700")
        self.assert_moved(self.transfers(*late, today="2027-01-10", period="2027-01"))

    def test_payments_that_name_different_accounts_are_two_transfers(self):
        # The bank gives some numbers in another form, so they can't be compared with the others.
        def mixed(account):
            return {"scheme": "BBAN" if account in ("deposit", "joint") else "IBAN", "identification": f"SYNTHETIC-{account.upper()}"}

        for debit, credit in (("deposit", "daily"), ("savings", "joint")):
            for credit_day in ("2026-12-12", "2026-12-18"):
                with self.subTest(debit=debit, credit_day=credit_day), mock.patch(f"{__name__}.number", side_effect=mixed):
                    found = self.transfers(left("700", "2026-12-10", names=debit),
                                           came("700", credit_day, "savings", names=credit))
                    self.assert_moved(found, to="1400")

    def test_a_rejected_pair_that_names_each_other_counts_once(self):
        for status in ("rejected", "undone"):
            for credit_day in ("2026-12-09", "2026-12-10"):
                with self.subTest(status=status, credit_day=credit_day):
                    debit = left("700", "2026-12-10", names="savings")
                    credit = came("700", credit_day, "savings", names="daily")
                    self.assert_moved(self.transfers(debit, credit, transfers=[pair(debit, credit, status)]), to="700")

    def test_a_late_or_rejected_pair_with_one_named_side_counts_once(self):
        for name, rows, expected in (
            ("late, credit names", (left("700", "2026-12-10"), came("700", "2026-12-18", "savings", names="daily")),
             {"to": "700"}),
            ("late, debit names", (left("700", "2026-12-10", names="savings"),
                                   came("700", "2026-12-18", "savings", kind="excluded")), {"to": "700"}),
            ("credit too early before debit", (left("700", "2026-12-18"),
                                               came("700", "2026-12-10", "savings", names="daily")),
             {"to": "700", "out": "700"}),
            ("external account on other side", (left("700", "2026-12-10", names="elsewhere"),
                                                came("700", "2026-12-18", "savings", names="daily")),
             {"to": "700", "out": "700"}),
        ):
            with self.subTest(name):
                self.assert_moved(self.transfers(*rows), **expected)
        for status in ("rejected", "undone"):
            with self.subTest(status=status):
                debit = left("700", "2026-12-10")
                credit = came("700", "2026-12-10", "savings", names="daily")
                self.assert_moved(self.transfers(debit, credit, transfers=[pair(debit, credit, status)]), to="700")
        # An unnamed pair that the owner rejected still stays apart even alongside a named transfer of the same amount.
        debit_u, credit_u = left("700", "2026-12-02"), came("700", "2026-12-02", "joint")
        debit_n, credit_n = left("700", "2026-12-20"), came("700", "2026-12-20", "savings", names="daily")
        self.assert_moved(self.transfers(
            debit_u, credit_u, debit_n, credit_n,
            transfers=[pair(debit_u, credit_u, "rejected"), pair(debit_n, credit_n, "rejected")]),
            to="700", out="700")

    def test_equal_transfers_around_a_month_end_count_only_in_their_own_month(self):
        for name, first, second in (
            ("close then late", ("2026-12-15", "2026-12-20"), ("2026-12-26", "2027-01-03")),
            ("two late ones around month end", ("2026-12-10", "2026-12-20"), ("2026-12-26", "2027-01-03")),
            ("prefer exit before arrival within seven days", ("2026-12-14", "2026-12-20"),
             ("2026-12-25", "2027-01-02")),
        ):
            with self.subTest(name):
                rows = (left("700", first[0], names="savings"), came("700", first[1], "savings", names="daily"),
                        left("700", second[0], names="savings"), came("700", second[1], "savings", names="daily"))
                self.assert_moved(self.transfers(*rows, today="2027-01-10"), to="1400")
                self.assert_moved(self.transfers(*rows, today="2027-01-10", period="2027-01"))
        chain = (left("700", "2026-11-28", names="savings"), came("700", "2026-12-03", "savings", names="daily"),
                 left("700", "2026-12-15", names="savings"), came("700", "2026-12-20", "savings", names="daily"),
                 left("700", "2026-12-26", names="savings"), came("700", "2027-01-03", "savings", names="daily"))
        self.assert_moved(self.transfers(*chain, today="2027-01-10", period="2026-11"), to="700")
        self.assert_moved(self.transfers(*chain, today="2027-01-10", period="2026-12"), to="1400")
        self.assert_moved(self.transfers(*chain, today="2027-01-10", period="2027-01"))
        # Weekly transfers whose arrival is booked a day earlier still match their own exit week.
        weekly = (left("700", "2026-12-08", names="savings"), came("700", "2026-12-07", "savings", names="daily"),
                  left("700", "2026-12-15", names="savings"), came("700", "2026-12-14", "savings", names="daily"),
                  left("700", "2026-12-22", names="savings"), came("700", "2026-12-21", "savings", names="daily"),
                  left("700", "2026-12-29", names="savings"), came("700", "2026-12-28", "savings", names="daily"),
                  left("700", "2027-01-05", names="savings"), came("700", "2027-01-04", "savings", names="daily"))
        self.assert_moved(self.transfers(*weekly, today="2027-01-10", period="2026-12"), to="2800")
        self.assert_moved(self.transfers(*weekly, today="2027-01-10", period="2027-01"), to="700")

    def test_unrelated_equal_payments_from_earlier_months_do_not_enter_matching(self):
        old_burst = tuple(
            item for index in range(10)
            for day in (f"2026-10-{10 + (index % 2):02d}",)
            for item in (row(f"old-d-{index}", "700", day, "daily", kind="excluded", names="savings"),
                         row(f"old-c-{index}", "700", day, "savings", credit=True, names="daily"))
        )
        current = (left("700", "2026-12-10", names="savings"), came("700", "2026-12-12", "savings", names="daily"))
        later = (left("700", "2027-02-01", names="savings"), came("700", "2027-02-02", "savings", names="daily"))
        calls = []
        real_match = own_transfers.match_transfers

        def recording(*args, **kwargs):
            calls.append(list(args[1]))
            return real_match(*args, **kwargs)

        with mock.patch.object(own_transfers, "match_transfers", side_effect=recording):
            self.assert_moved(self.transfers(*old_burst, *current, *later, today="2027-02-10"), to="700")
        self.assertEqual([len(entries) for entries in calls], [2, 0, 2, 0])
        self.assertEqual({entry.date[:7] for entries in calls for entry in entries}, {"2026-12"})

    def test_mutual_names_win_and_one_sided_budget_stays_within_seven_days(self):
        self.assert_moved(self.transfers(
            spend("700", "2026-12-05"), came("700", "2026-12-15", "savings", names="daily")), to="700")
        self.assert_moved(self.transfers(
            left("700", "2026-12-05", "daily", names="savings"), salary("700", "2026-12-15")), to="700")
        self.assert_moved(self.transfers(
            spend("700", "2026-12-05"), came("700", "2026-12-12", "savings", names="daily")))
        self.assert_moved(self.transfers(
            spend("700", "2026-12-05", names="savings"), came("700", "2026-12-15", "savings", names="daily")))
        self.assert_moved(self.transfers(
            left("700", "2026-12-10", "daily", names="savings"), came("700", "2026-12-10", "savings"),
            came("700", "2026-12-12", "savings", names="daily"), left("700", "2026-12-10", "joint")),
            to="1400")

    def test_out_of_month_amounts_not_needed_by_the_month_do_not_build_sides(self):
        history = (spend("555", "2026-08-10"), left("888", "2026-08-11", names="savings"),
                   came("888", "2026-08-12", "savings", names="daily"), spend("333", "2026-08-12"))
        current = (spend("333", "2026-12-10"), left("700", "2026-11-28", names="savings"),
                   came("700", "2026-12-03", "savings", names="daily"))
        built = []
        real_build = own_transfers.OwnTransfers._build

        def spy(transfers_self, row_item, **kwargs):
            built.append((kwargs["day"], kwargs["amount"]))
            return real_build(transfers_self, row_item, **kwargs)

        with mock.patch.object(own_transfers.OwnTransfers, "_build", spy):
            self.assert_moved(self.transfers(*history, *current, today="2027-01-10"))
        self.assertEqual(set(built), {("2026-12-10", "333"), ("2026-11-28", "700"), ("2026-12-03", "700")})
        self.assert_moved(self.transfers(*history, *current, today="2027-01-10", period="2026-11"), to="700")

    def test_equal_amounts_are_told_apart(self):
        rows = [item for day in ("2026-12-10", "2026-12-11", "2026-12-17") for item in (
            left("700", day, names="savings", rule_id=day), came("700", day, "savings"))]
        self.assert_moved(self.transfers(*rows), to="2100")

    def test_a_transfer_belongs_to_the_month_in_which_the_money_left(self):
        rows = (left("700", "2026-12-31", names="savings"), came("700", "2027-01-04", "savings", names="daily"),
                left("30", "2026-11-30", names="savings"), left("5", "2026-12-31", names="savings", booked="2027-01-02"),
                came("40", "2027-01-05", names="savings"))
        self.assert_moved(self.transfers(*rows, today="2027-01-05"), to="705")
        self.assert_moved(self.transfers(*rows, today="2027-01-05", period=None), back="40")
        self.assert_moved(self.transfers(*rows, today="2027-01-01"), to="700")

    def test_other_accounts_are_unknown_and_not_zero(self):
        self.assert_moved(self.transfers(
            left("300", "2026-12-10", names="elsewhere"), left("20", "2026-12-11"),
            came("100", "2026-12-12", kind="excluded", names="elsewhere"),
            left("700", "2026-12-15", names="savings")), to="700", out="320", into="100")

    def test_unknown_accounts_matter_only_where_the_household_pays_from(self):
        self.assert_moved(self.transfers(
            came("12", "2026-12-31", "savings", kind="excluded"), left("2", "2026-12-31", "savings"),
            came("900", "2026-12-10", "card", kind="excluded"), left("50", "2026-12-10", "broker"),
            left("900", "2026-12-10", text="Splata karty kredytowej"),
            # Nobody has said that this is a transfer.
            came("80", "2026-12-12", names="elsewhere"), came("90", "2026-12-12", kind="income", category_id="cat-gift")))

    def test_an_account_without_a_confirmed_kind_may_be_savings(self):
        for name, rows, moved in (
            ("to it", [left("700", "2026-12-10", names="new")], {"out": "700"}),
            ("from it", [came("700", "2026-12-10", names="new")], {"into": "700"}),
            ("from it to savings", [left("700", "2026-12-10", "new", names="savings")], {"out": "700"}),
            ("from savings to it", [came("700", "2026-12-10", "new", names="savings")], {"into": "700"}),
            ("from it to an unknown one", [left("700", "2026-12-10", "new")], {"out": "700"}),
            ("to it from an unknown one", [came("700", "2026-12-10", "new", kind="excluded")], {"into": "700"}),
        ):
            with self.subTest(name):
                self.assert_moved(self.transfers(*rows), **moved)

    def test_a_number_shared_by_accounts_of_two_kinds_says_nothing(self):
        shared = {"identification": "SYNTHETIC-SAVINGS", "scheme": "IBAN"}
        with mock.patch(f"{__name__}.number", side_effect=lambda account: shared):
            found = self.transfers(left("700", "2026-12-10", names="savings"))
        self.assert_moved(found, out="700")

    def test_without_a_savings_account_the_amounts_are_unavailable(self):
        def unavailable(out):
            return {"status": "unavailable", "to_savings": None, "from_savings": None, "net": None,
                    "unknown": {"outgoing": out, "incoming": "0"}}

        self.assertEqual(self.transfers(left("300", "2026-12-10"), savings_known=False), unavailable("300"))
        # A payment that names a savings account proves that there is one.
        self.assert_moved(self.transfers(left("300", "2026-12-10", names="savings"), savings_known=False), to="300")
        with mock.patch.object(own_transfers, "match_transfers", side_effect=TransferMatchLimitError):
            self.assertEqual(self.transfers(left("300", "2026-12-10", names="savings")), unavailable("0"))
        unusual = left("300", "2026-12-10")
        unusual["metadata"] = {"creditor_accounts": [number(f"bank-{index}") for index in range(MAX_IDENTIFIERS + 1)]}
        self.assertEqual(self.transfers(unusual), unavailable("0"))

    def test_only_this_currency_and_real_amounts_count(self):
        rows = (left("300", "2026-12-10", names="savings", currency="EUR"), left("0.00", "2026-12-10", names="savings"))
        self.assert_moved(self.transfers(*rows))
        self.assert_moved(self.transfers(*rows, currency="EUR"), to="300")

    def test_the_budget_does_not_have_to_be_configured(self):
        self.assert_moved(self.transfers(left("300", "2026-12-10", names="savings"), settings=None), to="300")


class StoredCase(ProjectionCase):
    """December ends at -350, and 2000 went to the savings account b. Today is 3 January."""

    def setUp(self):
        super().setUp()
        self.now = at("2027-01-03")
        views.clear_projection_cache()
        self.addCleanup(views.clear_projection_cache)
        self.categories = {name: self.store.create_category("owner", f"Synthetic {name}")["id"]
                           for name in ("salary", "food")}
        self.pay("salary", "8000", "2026-12-01", kind="income")
        self.pay("food", "8350", "2026-12-10")
        self.account("a", kind="current", kind_confirmed_at=1.0)
        self.account("b", kind="savings", kind_confirmed_at=1.0, balances_json=json.dumps([balance("ITAV", "9000")]))
        self.identities("b", [number("savings")])
        self.add_transaction("a", "saved", amount="2000", booking_date="2026-12-15")
        self.metadata("a", "saved", {"creditor_accounts": [number("savings")]})
        self.annotation(reference="saved", kind="excluded")
        config = {"owner": {"income_category_ids": [self.categories["salary"]]}}
        patcher = mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: json.dumps(config)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def account(self, name, **changes):
        with self.sessions.begin() as session:
            row = session.get(db.BudgetAccount, self.accounts[name])
            for field, value in changes.items():
                setattr(row, field, value)

    def pay(self, category, amount, day, *, kind="expense"):
        reference = f"{category}-{day}-{amount}"
        self.add_transaction("a", reference, amount=amount, booking_date=day,
                             credit_debit_indicator="CRDT" if kind == "income" else "DBIT")
        self.annotation(reference=reference, category_id=self.categories[category], kind=kind)

    def read(self, period=None, **options):
        budget = self.store.monthly_budget("owner", period=period, include_month_result=True, **options)
        charts = self.store.monthly_budget_charts("owner", period=period, include_month_result=True, **options)
        self.assertEqual(charts["budget"], budget)
        api_contract.BudgetAnalyticsMonthlyBudget.model_validate(json.loads(json.dumps(budget)))
        return budget

    def settle(self, amount, *, period="2026-12", currency="PLN", **changes):
        result = self.store.settle_month("owner", period=period, currency=currency, amount=amount, **changes)
        api_contract.BudgetAnalyticsMonthSettlement.model_validate(result)
        return result


class StoredResultTests(StoredCase):
    def test_covering_the_ended_month_stops_the_suggestion_despite_a_negative_pace(self):
        # December ran 350 over. January has received 7000 and is projected to spend more than that.
        self.pay("salary", "7000", "2027-01-02", kind="income")
        self.account("a", balances_json=json.dumps([balance("ITAV", "6650")]))

        def check(spare, move):
            budget = self.read(include_forecast=True, include_liquidity=True)
            savings = budget["forecast"]["savings"]
            self.assertLess(Decimal(savings["at_pace"]), 0)
            self.assertEqual((savings["in_budget"], savings["spare"]), (spare, spare))
            self.assertEqual(budget["month_result"]["move"], move)

        check("-350", moving("from_savings", "350", "350"))
        self.add_transaction("a", "covered", amount="350", booking_date="2027-01-03", credit_debit_indicator="CRDT")
        self.metadata("a", "covered", {"debtor_accounts": [number("savings")]})
        self.annotation(reference="covered", kind="excluded")
        self.account("a", balances_json=json.dumps([balance("ITAV", "7000")]))
        self.account("b", balances_json=json.dumps([balance("ITAV", "8650")]))
        check("0", moving("from_savings", "350", "0"))
        legacy = self.read(include_forecast=True)
        self.assertEqual(legacy["savings_transfers"]["from_savings"], "350")
        self.assertEqual(legacy["month_result"]["move"], moving("from_savings", "350", "350"))
        self.settle("-350")
        check("0", None)
        self.settle(None)
        check("0", moving("from_savings", "350", "0"))

    def test_the_result_and_the_transfers_come_from_the_ledger(self):
        december, january = self.read("2026-12"), self.read()
        self.assertEqual(december["month_result"], january["month_result"])
        self.assertEqual(december["month_result"], {
            "period": "2026-12", "amount": "-350", "move": moving("from_savings", "350"),
            "status": "provisional", "waiting_for": ["late_purchases"], "final_on": "2027-01-08", "settled": None})
        self.assertEqual(december["summary"]["remaining"], "-350")
        self.assertEqual(december["savings_transfers"], {
            "status": "available", "to_savings": "2000", "from_savings": "0", "net": "2000",
            "unknown": {"outgoing": "0", "incoming": "0"}})
        self.assertEqual(january["savings_transfers"]["to_savings"], "0")
        plain = self.store.monthly_budget("owner", period="2026-12")
        self.assertEqual(december, plain | {name: december[name] for name in ("month_result", "savings_transfers")})
        self.assertNotIn("month_result", plain)

    def test_the_suggestion_does_not_ask_for_money_that_the_accounts_need(self):
        self.pay("salary", "6511", "2026-12-20", kind="income")
        found = {}
        for left_now in ("30000", "9000", "10"):
            self.account("a", balances_json=json.dumps([balance("ITAV", left_now)]))
            january, december = self.read(include_forecast=True), self.read("2026-12", include_forecast=True)
            spare = january["forecast"]["savings"]["spare"]
            self.assertEqual(december["month_result"]["move"], moving("to_savings", "6161"))
            self.assertEqual(self.read()["month_result"]["move"], moving("to_savings", "6161"))
            move = january["month_result"]["move"]
            self.assertEqual((move["direction"], move["amount"]), ("to_savings", "6161"))
            found[left_now] = (move["amount_now"], spare)
        self.assertEqual(found["30000"][0], "6161")
        self.assertEqual(found["9000"][0], found["9000"][1])
        self.assertTrue(0 < Decimal(found["9000"][0]) < 6161)
        self.assertEqual(found["10"][0], "0")
        self.assertLess(Decimal(found["10"][1]), 0)

    def test_a_closed_account_does_not_have_to_be_read(self):
        self.now = at("2027-01-09")
        with self.sessions.begin() as session:
            session.merge(db.BudgetComponent(account_id=self.accounts["a"], operation="transactions",
                                             last_success=self.now))
            session.merge(db.BudgetComponent(account_id=self.accounts["c"], operation="transactions",
                                             last_success=at("2026-10-03")))
        # An open account next to a closed one still has to be read, and so does one that is opened again.
        for closed, waiting_for in (("", ["unread_accounts"]), ("c", ["unread_accounts"]), ("d", ["unread_accounts"]),
                                    ("cd", []), ("d", ["unread_accounts"])):
            with self.subTest(closed=closed):
                for name in "cd":
                    self.account(name, closed=name in closed)
                result = self.read()["month_result"]
                self.assertEqual((result["waiting_for"], result["status"]),
                                 (waiting_for, "provisional" if waiting_for else "final"))

    def test_savings_are_known_by_the_kind_and_the_currency_of_the_accounts(self):
        def status(**changes):
            self.account("b", **{"kind": "savings", "kind_confirmed_at": 1.0, "enabled": True, "closed": False,
                                 "balances_json": "[]", **changes})
            return self.read("2026-11")["savings_transfers"]["status"]

        in_pln, in_eur = (json.dumps([balance("ITAV", "1", currency)]) for currency in ("PLN", "EUR"))
        for changes, expected in (({}, "available"), ({"balances_json": in_pln}, "available"),
                                  ({"balances_json": in_eur}, "unavailable"),
                                  ({"enabled": False, "closed": True}, "available"),
                                  ({"kind_confirmed_at": None}, "unavailable"), ({"kind": "current"}, "unavailable")):
            with self.subTest(changes=changes):
                self.assertEqual(status(**changes), expected)
        with self.sessions.begin() as session:
            session.add(db.BudgetAccountDisplay(account_id=self.accounts["b"], currency="PLN", observed_at=1,
                                                imported_at=1, digest="synthetic"))
        self.assertEqual(status(balances_json=in_eur), "available")
        with self.sessions.begin() as session:
            session.get(db.BudgetAccountDisplay, self.accounts["b"]).currency = "EUR"
        self.assertEqual(status(), "unavailable")
        self.assert_invalid(lambda: status(balances_json='[{"balance_type": "ITAV"}]'),
                            code="budget_analytics_data_error", status=500)


class SettledTests(StoredCase):
    def marks(self):
        return [(row.owner, row.period, row.currency, row.amount) for row in self.rows(db.BudgetMonthSettlement)]

    def audit(self):
        return [(row.subject_id, row.action, json.loads(row.before_json), json.loads(row.after_json))
                for row in self.rows(db.BudgetAnalyticsAudit) if row.subject_type == "month_settlement"]

    def assert_conflict(self, call):
        self.assert_invalid(call, code="budget_analytics_conflict", status=409)

    def test_the_mark_stays_and_a_late_purchase_leaves_only_the_difference(self):
        first = {"on": "2027-01-03", "amount": "-350"}
        self.assertEqual(self.settle("-350.00"), {
            "period": "2026-12", "currency": "PLN", "settled": first, "changed": True})
        self.now = at("2027-01-04")
        self.assertEqual(self.settle("-350"), {
            "period": "2026-12", "currency": "PLN", "settled": first, "changed": False})
        self.pay("food", "20", "2026-12-30")
        result = self.read()["month_result"]
        self.assertEqual((result["amount"], result["move"], result["settled"]),
                         ("-370", moving("from_savings", "20"), first))
        second = {"on": "2027-01-04", "amount": "-370"}
        self.assertEqual(self.settle("-370")["settled"], second)
        result = self.read()["month_result"]
        self.assertEqual((result["move"], result["settled"]), (None, second))
        self.assertEqual(self.marks(), [("owner", "2026-12", "PLN", "-370")])
        self.assertEqual(self.audit(), [("2026-12:PLN", "settle", None, first), ("2026-12:PLN", "settle", first, second)])

    def test_the_mark_can_be_taken_back(self):
        self.assertFalse(self.settle(None)["changed"])
        self.settle("-350")
        self.assertEqual(self.settle(None), {"period": "2026-12", "currency": "PLN", "settled": None, "changed": True})
        self.assertIsNone(self.read()["month_result"]["settled"])
        self.assertEqual(self.marks(), [])
        self.assertEqual([entry[1] for entry in self.audit()], ["settle", "undo"])

    def test_a_result_that_the_person_has_not_seen_is_refused(self):
        self.assert_conflict(lambda: self.settle("-349"))
        self.assert_conflict(lambda: self.settle("70", currency="EUR"))
        self.assert_conflict(lambda: self.settle("0", period="2026-11"))
        evaluate = self.store.monthly_budget

        def evaluate_and_change(owner, **options):
            budget = evaluate(owner, **options)
            self.pay("food", "20", "2026-12-30")
            return budget

        with mock.patch.object(self.store, "monthly_budget", evaluate_and_change):
            self.assert_conflict(lambda: self.settle("-350"))
        self.assertEqual((self.marks(), self.audit()), ([], []))

    def test_a_month_that_is_not_over_and_wrong_values_are_refused(self):
        for changes in ({"period": "2027-01"}, {"period": "2027-02"}, {"period": "2026-13"}, {"currency": "pln"}):
            for amount in ("-350", None):
                with self.subTest(changes=changes, amount=amount):
                    self.assert_invalid(lambda: self.settle(amount, **changes))
        self.assert_invalid(lambda: self.settle("much"))
        self.assertEqual(self.marks(), [])

    def test_a_mark_belongs_to_one_owner_and_one_currency(self):
        with self.sessions.begin() as session:
            session.add_all(db.BudgetMonthSettlement(owner=owner, period=period, currency=currency, amount="1", settled_at=1)
                            for owner, period, currency in (("other", "2026-12", "PLN"), ("owner", "2026-12", "EUR"),
                                                            ("owner", "2026-11", "PLN")))
        self.assertIsNone(self.read()["month_result"]["settled"])

    def test_expected_settled_prevents_overwriting_or_clearing_another_mark(self):
        first = {"on": "2027-01-03", "amount": "-350"}
        # Unmarked month accepts expected_settled=None.
        self.assertEqual(self.settle("-350", expected_settled=None)["settled"], first)
        # Once marked, another tab assuming None cannot overwrite or undo it.
        self.assert_conflict(lambda: self.settle("-350", expected_settled=None))
        self.assert_conflict(lambda: self.settle(None, expected_settled=None))
        # Stale date or amount also conflicts and leaves the stored mark and audit intact.
        self.assert_conflict(lambda: self.settle(None, expected_settled={"on": "2027-01-02", "amount": "-350"}))
        self.assert_conflict(lambda: self.settle(None, expected_settled={"on": "2027-01-03", "amount": "-349"}))
        self.assertEqual(self.marks(), [("owner", "2026-12", "PLN", "-350")])
        self.assertEqual(len(self.audit()), 1)
        # Invalid date or amount is refused with 400.
        self.assert_invalid(lambda: self.settle(None, expected_settled={"on": "2027-02-30", "amount": "-350"}))
        self.assert_invalid(lambda: self.settle(None, expected_settled={"on": "2027-01-03", "amount": "bad"}))
        # Matching mark (with non-canonical decimal precision) succeeds; omitting skips the check.
        self.assertEqual(self.settle(None, expected_settled={"on": "2027-01-03", "amount": "-350.00"})["settled"], None)
        self.assertEqual(self.settle("-350")["settled"], first)
        self.assertEqual(self.settle(None)["settled"], None)
        self.assert_conflict(lambda: self.settle("-350", expected_settled=first))


class SettlementMigrationTests(unittest.TestCase):
    def test_upgrade_constraints_and_downgrade(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        engine = db.make_engine(Path(directory.name) / "synthetic.db")
        self.addCleanup(engine.dispose)

        def migrate(step, revision):
            with engine.begin() as connection:
                step(db._alembic_config(connection), revision)

        def insert(period="2026-12", currency="PLN", amount="-350", settled_at=1.0, owner="alice"):
            with engine.begin() as connection:
                connection.execute(db.BudgetMonthSettlement.__table__.insert().values(
                    owner=owner, period=period, currency=currency, amount=amount, settled_at=settled_at))

        def tables():
            return set(inspect(engine).get_table_names())

        migrate(command.upgrade, "0060")
        before = tables()
        with engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO users (username, password_hash, role) VALUES ('alice', 'h', 'admin')")
        migrate(command.upgrade, "0061")
        self.assertEqual(tables() - before, {"budget_month_settlements"})
        insert()
        insert(currency="EUR")
        insert(period="2026-11", amount="1" * 192)
        for changes in ({}, {"period": "2026-13"}, {"period": "2026-1"}, {"period": "2026-1x"}, {"currency": "pln"},
                        {"currency": "PL"}, {"currency": "EUR", "period": "2026-10", "amount": ""},
                        {"period": "2026-10", "amount": "1" * 193}, {"period": "2026-10", "settled_at": -1},
                        {"owner": "nobody"}):
            with self.subTest(changes=changes), self.assertRaises(IntegrityError):
                insert(**changes)
        migrate(command.downgrade, "0060")
        self.assertEqual(tables(), before)
        migrate(command.upgrade, HEAD)
        with engine.connect() as connection:
            context = MigrationContext.configure(connection, opts={"compare_type": True})
            self.assertEqual(compare_metadata(context, db.Base.metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM budget_month_settlements").scalar_one(), 0)


if __name__ == "__main__":
    unittest.main()
