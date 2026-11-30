"""Profile the imported receipt detail GET on a disposable synthetic SQLite ledger.

Run from the repository root with `python -m tests.profile_receipt_detail --explain`.
Pass `--source /path/to/another/checkout` to benchmark that checkout with identical
fixture generation. Each invocation creates a new database and removes it on exit.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from contextlib import contextmanager
import cProfile
from dataclasses import dataclass
from datetime import date, timedelta
import hashlib
import json
import os
from pathlib import Path
import pstats
import random
from statistics import median
import sqlite3
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch
from uuid import UUID

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import event, insert

OWNER = "synthetic-owner"
SECRET = b"synthetic-receipt-benchmark"
RIDE = "Fikcyjna Przejazd"
RIDE_DAY = date(2026, 11, 20)
NOW = 1795214400
RECEIPT_COUNT = 550
RULE_COUNT = 300
ACCOUNT_COUNT = 10
HISTORY_DAYS = 460


def _receipt_id(index):
    return str(UUID(int=index + 1, version=4))


def _account_id(index):
    return str(UUID(int=10000 + index, version=4))


@dataclass
class _Statement:
    sql: str
    parameters: tuple
    execute_seconds: float
    fetch_seconds: float = 0


class _TimedCursor(sqlite3.Cursor):
    statement = None

    def _time_fetch(self, fetch, *args):
        if self.statement is None:
            return fetch(*args)
        start = perf_counter()
        try:
            return fetch(*args)
        finally:
            self.statement.fetch_seconds += perf_counter() - start

    def fetchone(self):
        return self._time_fetch(super().fetchone)

    def fetchmany(self, *args):
        return self._time_fetch(super().fetchmany, *args)

    def fetchall(self):
        return self._time_fetch(super().fetchall)


class _TimedConnection(sqlite3.Connection):
    def cursor(self, factory=_TimedCursor):
        return super().cursor(factory=factory)


def _payload(index, day, amount, merchant, *, credit=False):
    booking = day + timedelta(days=index % 3)
    return {
        "amount": amount, "currency": "PLN", "credit_debit_indicator": "CRDT" if credit else "DBIT",
        "status": "BOOK",
        "transaction_date": day.isoformat() if index % 4 else None,
        "booking_date": booking.isoformat(),
        "value_date": (booking + timedelta(days=index % 2)).isoformat(),
        "remittance_information": [merchant, "Synthetic provider text for benchmarking"],
        "creditor_name": merchant,
        "provider_details": {"synthetic": "0123456789abcdef" * 180},
    }


def seed(db, sessions, transactions):
    """Populate the ledger, including active receipt reservations and a matchable ride."""
    rng = random.Random(614)
    with sessions.begin() as session:
        connection_id = "synthetic-bank"
        session.execute(insert(db.User), [{"username": OWNER, "password_hash": "unused", "role": "admin"}])
        session.execute(insert(db.AppMeta), [{"key": "users_authoritative", "value": "1"}])
        session.execute(insert(db.BudgetConnection), [{
            "id": connection_id, "owner": OWNER, "application_id": "synthetic-app", "bank_name": "Synthetic Bank",
            "country": "PL", "enabled": True, "next_attempt": 0, "failures": 0,
        }])
        session.execute(insert(db.BudgetAccount), [{
            "id": _account_id(index), "connection_id": connection_id, "owner": OWNER,
            "identification_hash": f"synthetic-account-{index}", "enabled": True, "configured": True,
            "kind": "credit_card" if index == 0 else "checking", "balances_json": "[]",
        } for index in range(ACCOUNT_COUNT)])

        transaction_rows = []
        receipt_sources = []
        for index in range(transactions):
            account = _account_id(0 if index % 10 < 7 else 1 + index % (ACCOUNT_COUNT - 1))
            reference = f"synthetic-{index}"
            day = RIDE_DAY - timedelta(days=rng.randrange(HISTORY_DAYS) - 14)
            amount = f"{rng.randrange(25, 450)}.{rng.randrange(100):02}"
            merchant = f"Synthetic merchant {index % 40}"
            payload = _payload(index, day, amount, merchant, credit=index % 19 == 0)
            if index in (1, 2):
                day, amount, merchant = RIDE_DAY, ("12.95" if index == 1 else "24.20"), RIDE
                payload = _payload(1, day, amount, merchant)
            transaction_rows.append({
                "account_id": account, "entry_reference": reference, "payload_json": json.dumps(payload),
                "observed_at": NOW, "uncertain": index > 2 and index % 211 == 0,
            })
            if index >= 3:
                receipt_sources.append((day, amount, merchant, account, reference))
        session.execute(insert(db.BudgetTransaction), transaction_rows)

        ride_receipt_sources = [
            (RIDE_DAY, "12.95", RIDE, None, None),
            (RIDE_DAY, "11.25", RIDE, None, None),
        ]
        receipt_rows = []
        for index, (day, amount, merchant, account, reference) in enumerate(
            ride_receipt_sources + rng.sample(receipt_sources, RECEIPT_COUNT - len(ride_receipt_sources))
        ):
            row = {
                "id": _receipt_id(index), "owner": OWNER, "raw_shop_name": merchant, "receipt_date": day.isoformat(),
                "total_amount": amount, "currency": "PLN", "payment_method": "card" if index >= 2 else None,
                "status": "imported", "source_kind": "email", "version": 1, "created_at": NOW, "updated_at": NOW,
            }
            if index >= 2 and index % 2 == 0:
                row.update(
                    status="confirmed", linked_account_id=account, linked_entry_ref=reference,
                    linked_fingerprint=hashlib.sha256(reference.encode()).hexdigest(), linked_evidence="{}",
                )
            receipt_rows.append(row)
        session.execute(insert(db.BudgetReceipt), receipt_rows)
        session.execute(insert(db.BudgetReceiptLine), [{
            "receipt_id": row["id"], "owner": OWNER, "line_no": 1, "line_kind": "other",
            "raw_name": "Synthetic document", "raw_name_key": "synthetic document", "quantity": "1",
            "gross_line_total": row["total_amount"], "net_line_total": row["total_amount"],
        } for row in receipt_rows])
        session.execute(insert(db.BudgetRule), [{
            "id": f"synthetic-rule-{index}", "owner": OWNER, "field": "description", "operator": "contains",
            "value": f"synthetic {index}", "kind": "expense", "priority": index,
            "enabled": True, "version": 1, "created_at": NOW, "updated_at": NOW,
        } for index in range(RULE_COUNT)])


@contextmanager
def _statement_timer(engine):
    statements = []

    def before(_conn, cursor, _statement, _parameters, context, _many):
        cursor.statement = None
        context.benchmark_start = perf_counter()

    def after(_conn, cursor, statement, parameters, context, _many):
        timing = _Statement(statement, parameters, perf_counter() - context.benchmark_start)
        cursor.statement = timing
        statements.append(timing)

    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "after_cursor_execute", after)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "after_cursor_execute", after)


def _result_digest(body, token_store):
    # Tokens use random IVs. Open them to compare all signed fields along with the rest of the response.
    for candidate in body.get("candidates", []):
        candidate["candidate_token"] = repr(token_store._open_candidate_token(candidate["candidate_token"]))
    for proposal in body.get("group_candidates", []):
        proposal["candidate_token"] = repr(token_store._open_candidate_token(proposal["candidate_token"], expect_group=True))
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


async def _get_details(receipt_api, contract_version, engine, sessions, runs):
    @web.middleware
    async def synthetic_owner(request, handler):
        request["hestia_user"] = OWNER
        return await handler(request)

    app = web.Application(middlewares=[synthetic_owner])
    receipt_api.register(app, None, auth_enabled=lambda: True, session_secret=lambda: SECRET, login_limiter=None)
    # Run the real HTTP route without retention workers or other background services.
    app.cleanup_ctx.clear()
    profiler = cProfile.Profile()
    real_run_read = receipt_api._run_read
    profile_request = False

    def run_read(*args, **kwargs):
        if profile_request:
            return profiler.runcall(real_run_read, *args, **kwargs)
        return real_run_read(*args, **kwargs)

    durations = []
    statements_by_run = []
    token_store = receipt_api.BudgetReceiptStore(sessions, clock=lambda: NOW, cursor_secret=SECRET)
    result_digests = set()
    async with TestClient(TestServer(app)) as client:
        with patch.object(receipt_api, "_run_read", run_read):
            for index in range(runs + 1):
                # Drop the SQLite connection/page cache before every measurement.
                # The OS file cache may still contain database pages.
                engine.dispose()
                profile_request = index == runs
                with _statement_timer(engine) as statements:
                    start = perf_counter()
                    async with client.get(
                        receipt_api.PREFIX + "/detail", params={"receipt_id": _receipt_id(0)},
                        headers={"X-Hestia-Contract-Version": contract_version},
                    ) as response:
                        body = await response.json()
                    elapsed = perf_counter() - start
                if response.status != 200:
                    raise RuntimeError(f"Detail returned HTTP {response.status}: {body}")
                if not body.get("candidates") or not body.get("group_candidates"):
                    raise RuntimeError("The benchmark must exercise both a match and a group proposal")
                result_digests.add(_result_digest(body, token_store))
                if not profile_request:
                    durations.append(elapsed)
                    statements_by_run.append(statements)

    if len(result_digests) != 1:
        raise RuntimeError("The synthetic detail response changed between requests")
    print(f"Response digest (including decoded token claims): {result_digests.pop()}")
    print(f"Candidates: {len(body['candidates'])}, group proposals: {len(body['group_candidates'])}")
    print(f"HTTP GET median: {median(durations) * 1000:.2f} ms")
    print("HTTP GET samples (ms):", ", ".join(f"{value * 1000:.2f}" for value in durations))
    return profiler, statements_by_run


def _report_sql(engine, statements_by_run, explain):
    print("Statement counts:", ", ".join(str(len(run)) for run in statements_by_run))
    groups = defaultdict(list)
    for run in statements_by_run:
        for statement in run:
            groups[statement.sql].append(statement)
    ranked = sorted(groups.items(), key=lambda item: median(
        sample.execute_seconds + sample.fetch_seconds for sample in item[1]
    ), reverse=True)
    print("Slowest SQL statements (median cursor execute and fetch, in ms):")
    for statement, samples in ranked[:6]:
        sql = " ".join(statement.split())
        execute = median(sample.execute_seconds for sample in samples) * 1000
        fetch = median(sample.fetch_seconds for sample in samples) * 1000
        print(f"  {execute:8.2f} execute {fetch:8.2f} fetch  {sql[:200]}")
    if explain:
        seen = set()
        with engine.connect() as conn:
            for statement in statements_by_run[-1]:
                if "budget_transactions" not in statement.sql or statement.sql in seen:
                    continue
                seen.add(statement.sql)
                sql = " ".join(statement.sql.split())
                print(f"EXPLAIN QUERY PLAN: {sql[:240]}")
                for node_id, parent, _, step in conn.exec_driver_sql(
                    "EXPLAIN QUERY PLAN " + statement.sql, statement.parameters,
                ):
                    print(f"  {node_id:3d} {parent:3d}  {step}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1],
                        help="repository checkout containing the Hestia source to profile")
    parser.add_argument("--transactions", type=int, default=8000)
    parser.add_argument("--runs", type=int, default=5, help="timed GET requests before the separate cProfile request")
    parser.add_argument("--analyze", action="store_true", help="run SQLite ANALYZE after generating the fixture")
    parser.add_argument("--explain", action="store_true", help="print query plans for ledger statements")
    args = parser.parse_args()
    if args.transactions < RECEIPT_COUNT + 1 or args.runs < 1:
        parser.error("at least 551 transactions and one run are required")
    source = args.source.resolve()
    if not (source / "hestia" / "db.py").is_file():
        parser.error("--source must point to a Hestia checkout")
    sys.path.insert(0, str(source))
    from hestia import api_contract, db
    from hestia.budget import receipt_api

    with TemporaryDirectory(prefix="receipt-detail-") as directory:
        path = Path(directory) / "synthetic.db"
        with patch.dict(os.environ, {"HESTIA_DB": str(path), "HESTIA_PERSIST": "sqlite",
                                     "HESTIA_BUDGET_HTTP_ENABLED": "1", receipt_api.FLAG: "1"}, clear=True):
            engine, sessions = db.init_db(path)
            try:
                seed(db, sessions, args.transactions)
                if args.analyze:
                    with engine.begin() as conn:
                        conn.exec_driver_sql("ANALYZE")
                print(f"Fixture: {RECEIPT_COUNT} receipts, {args.transactions} transactions, "
                      f"{ACCOUNT_COUNT} accounts, {RULE_COUNT} rules, {HISTORY_DAYS} days")
                print(f"SQLite {sqlite3.sqlite_version} ({'ANALYZE' if args.analyze else 'no ANALYZE'})")

                @event.listens_for(engine, "do_connect")
                def timed_connection(_dialect, _record, _args, parameters):
                    parameters["factory"] = _TimedConnection

                profiler, statements = asyncio.run(
                    _get_details(receipt_api, api_contract.CONTRACT_VERSION, engine, sessions, args.runs),
                )
                _report_sql(engine, statements, args.explain)
                print("cProfile cumulative times for the detail worker:")
                stats = pstats.Stats(profiler).strip_dirs().sort_stats("cumulative")
                stats.print_stats(15)
                stats.print_stats(r"\(_candidates\)|\(_group_candidates\)|\(_candidate_rows\)|\(_owner\)|fetchall.*Cursor")
            finally:
                db.reset_engine_cache()


if __name__ == "__main__":
    main()
