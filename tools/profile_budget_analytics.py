"""Profile real analytics GETs over a reproducible, entirely synthetic SQLite ledger.

Run with ``python -m tools.profile_budget_analytics`` from the checkout. To
measure another revision, set PYTHONPATH to that checkout and invoke this file by
absolute path. Save one JSON report with --output and compare it with --compare.
"""
from __future__ import annotations

import argparse
import asyncio
import cProfile
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import pstats
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import insert

from hestia import auth, db, store_sql, web
from hestia.budget import analytics_api, analytics_core as core, analytics_views as views

OWNER = "synthetic-analytics-owner"
AS_OF = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
SESSION_SECRET = b"synthetic-only-analytics-session-secret"
RULE_SECRET = b"synthetic-only-analytics-rule-secret"
ACCOUNTS = ("synthetic-checking", "synthetic-savings", "synthetic-card", "synthetic-deselected")
RULE_COUNT = 300
CATEGORY_COUNT = 18
MERCHANT_COUNT = 240
UNCATEGORISED_COUNT = 200
NOTE = "Synthetic bank statement order and clearing details for fictional purchase. " * 27
READS = {
    "uncategorised": {},
    "overview": {"period": "2026"},
    "transactions": {"period": "2026-11"},
    "transfers": {"period": "2026", "status": "accepted"},
    "recurring": {},
    "mortgage-reference-candidates": {},
    "spending-limits": {"period": "2026-11"},
    "forecast": {"currency": "PLN"},
    "monthly-budget": {"period": "2026-11", "currency": "PLN"},
    "monthly-budget/charts": {"period": "2026-11", "currency": "PLN"},
}
HOTSPOTS = {
    "projection": ("analytics_views.py", "_projection"),
    "projection_revision": ("analytics_views.py", "_projection_revision"),
    "account_projection": ("analytics_store.py", "_account_projection"),
    "records": ("analytics_views.py", "_records"),
    "transfer_projection": ("analytics_views.py", "_transfer_projection"),
    "default_effective_kind": ("analytics_core.py", "default_effective_kind"),
    "match_rule": ("analytics_core.py", "match_rule"),
    "match_pass": ("analytics_core.py", "_match_pass"),
    "resolved_kind": ("analytics_core.py", "_resolved_kind"),
    "payload": ("analytics_views.py", "_payload"),
    "pair_fingerprint": ("analytics_core.py", "pair_fingerprint"),
    "financial_fingerprint": ("analytics_core.py", "financial_fingerprint"),
    "projection_digest": ("analytics_core.py", "projection_digest"),
    "counterparty_account_evidence": ("analytics_core.py", "counterparty_account_evidence"),
    "json_loads": ("analytics_views.py", "_json"),
}


def _category(index):
    return f"synthetic-category-{index % CATEGORY_COUNT:02d}"


def _merchant(index):
    return f"Synthetic Merchant {index:03d}"


def _merchant_account(index):
    return f"SYNTHMERCHANT{index:04d}"


def _rules(now):
    for index in range(RULE_COUNT):
        field = ("description", "counterparty_name", "mcc", "counterparty_account")[index % 4]
        operator = "contains" if field == "description" else "equals"
        value = f"Absent Synthetic Merchant {index:03d}"
        if field == "counterparty_account":
            value = core.counterparty_rule_from_identification(_merchant_account(1000 + index), RULE_SECRET, owner=OWNER)
        category = _category(index)
        kind = ("expense", "expense", "auto", "income", "refund", "excluded")[index % 6]
        if index >= 260:
            field, operator, value, kind = "counterparty_name", "equals", _merchant(index - 60), "expense"
        elif index in (0, 1, 2, 3):
            value, kind, category = (
                ("Synthetic Priority", "expense", _category(0)),
                ("Synthetic Priority", "expense", _category(1)),
                ("Synthetic Prioritised Credit", "income", _category(2)),
                ("Synthetic Excluded", "excluded", None),
            )[index]
            field, operator = "counterparty_name", "equals"
        elif index == 4:
            field, operator, value, kind = "description", "contains", "Synthetic Prioritised Credit", "expense"
        elif index == 5:
            field = "counterparty_account"
            operator = "equals"
            value = core.counterparty_rule_from_identification(_merchant_account(241), RULE_SECRET, owner=OWNER)
            kind = "expense"
        yield {"id": f"synthetic-rule-{index:03d}", "owner": OWNER, "field": field, "operator": operator,
               "value": value, "category_id": category, "kind": kind, "priority": 0 if index == 1 else index,
               "enabled": index < 6 or index >= 260 or index % 37 != 0,
               "version": 1, "created_at": now, "updated_at": now}


def _ledger(transaction_count, now, identities):
    transactions, metadata, annotations, receipts = [], [], [], []
    transfer_fingerprints = []
    for index in range(transaction_count):
        account = ACCOUNTS[index % 3] if index % 47 else ACCOUNTS[3]
        reference = f"synthetic-entry-{index:05d}"
        merchant = index % MERCHANT_COUNT
        name = _merchant(merchant)
        identity = {"scheme": "OTHER", "identification": _merchant_account(merchant)}
        direction = "CRDT" if index % 9 == 0 else "DBIT"
        day = (AS_OF.date() - timedelta(days=index * 455 // transaction_count)).isoformat()
        amount = f"{20 + index // 100}.{index % 100:02d}"
        currency = "EUR" if index % 13 == 0 else "PLN"
        if index < 4:
            # One accepted pair and one suggestion, with explicit account identity evidence.
            first, second = index % 2, (index + 1) % 2
            account, identity = ACCOUNTS[first], identities[ACCOUNTS[second]][0]
            direction = "DBIT" if first == 0 else "CRDT"
            amount, currency, name = str(8000 + index // 2), "PLN", "Synthetic Own Transfer"
        elif index in (4, 5, 6, 7, 8, 9):
            name, direction = (
                ("Synthetic Priority", "DBIT"), ("Synthetic Prioritised Credit", "CRDT"),
                ("Synthetic Excluded", "DBIT"), (_merchant(239), "CRDT"),
                ("Synthetic Account Rule", "DBIT"), (_merchant(9), "DBIT"),
            )[index - 4]
            if index == 8:
                identity = {"scheme": "OTHER", "identification": _merchant_account(241)}
        payload = {"entry_reference": reference, "amount": amount, "currency": currency,
                   "credit_debit_indicator": direction, "status": "PDNG" if index % 89 == 88 else "BOOK",
                   "booking_date": day, "value_date": day, "transaction_date": day,
                   "remittance_information": [name, NOTE]}
        financial = core.financial_fingerprint(payload)
        transactions.append({"account_id": account, "entry_reference": reference, "observed_at": now,
                             "source": "api", "api_observed_at": now, "uncertain": index % 97 == 96,
                             "payload_json": json.dumps(payload, sort_keys=True, separators=(",", ":"))})
        if not 190 <= merchant < UNCATEGORISED_COUNT:
            side = "creditor" if direction == "DBIT" else "debtor"
            evidence = {f"{side}_name": name, f"{side}_accounts": [identity], "mcc": str(5400 + merchant)}
            metadata.append({"account_id": account, "entry_reference": reference, "owner": OWNER,
                             "ledger_fingerprint": financial, "payload_json": json.dumps(evidence),
                             "source": "api", "observed_at": now, "version": 1})
            if index < 2:
                transfer_fingerprints.append(core.pair_fingerprint(account, reference, payload, evidence, identities,
                                                                    financial=financial))
        if index in (9, 10):
            annotations.append({"account_id": account, "entry_reference": reference, "owner": OWNER,
                                "mode": "manual", "category_id": _category(4) if index == 9 else None,
                                "kind": "expense" if index == 9 else "excluded", "version": 1,
                                "ledger_fingerprint": financial, "updated_at": now})
        if index in (7, 11):
            receipts.append({"id": f"synthetic-receipt-{index}", "owner": OWNER, "status": "confirmed",
                             "source_kind": "paste", "receipt_date": day, "total_amount": amount,
                             "currency": currency, "payment_method": "card", "raw_shop_name": "Synthetic Shop",
                             "version": 1, "created_at": now, "updated_at": now, "linked_account_id": account,
                             "linked_entry_ref": reference, "linked_fingerprint": financial, "linked_evidence": "{}"})
    decision = {"id": "synthetic-accepted-transfer", "owner": OWNER, "debit_account_id": ACCOUNTS[0],
                "debit_ref": transactions[0]["entry_reference"], "credit_account_id": ACCOUNTS[1],
                "credit_ref": transactions[1]["entry_reference"], "source": "manual", "status": "accepted",
                "debit_fingerprint": transfer_fingerprints[0], "credit_fingerprint": transfer_fingerprints[1],
                "rule_version": 1, "version": 1, "created_at": now, "updated_at": now}
    return transactions, metadata, annotations, receipts, decision


def seed_ledger(sessions, transaction_count=4400):
    """Populate a new migrated database in which OWNER already exists."""
    now = AS_OF.timestamp()
    identities = {account: [{"scheme": "OTHER", "identification": f"SYNTHOWN{index}"}]
                  for index, account in enumerate(ACCOUNTS)}
    transactions, metadata, annotations, receipts, decision = _ledger(transaction_count, now, identities)
    with sessions.begin() as session:
        session.execute(insert(db.BudgetConnection), [{"id": "synthetic-bank", "owner": OWNER,
                        "application_id": "synthetic-app", "bank_name": "Synthetic Bank", "country": "PL",
                        "enabled": True, "next_attempt": now, "failures": 0}])
        session.execute(insert(db.BudgetAccount), [
            {"id": account, "connection_id": "synthetic-bank", "owner": OWNER, "identification_hash": account,
             "kind": kind, "kind_confirmed_at": now, "enabled": account != ACCOUNTS[-1], "configured": True,
             "balances_json": "[]"}
            for account, kind in zip(ACCOUNTS, ("current", "savings", "credit_card", "other"), strict=True)])
        session.execute(insert(db.BudgetAccountIdentity), [
            {"account_id": account, "owner": OWNER, "identities_json": json.dumps(values),
             "source": "api", "observed_at": now, "version": 1} for account, values in identities.items()])
        session.execute(insert(db.BudgetCategory), [
            {"id": _category(index), "name": f"Synthetic Category {index:02d}", "name_key": _category(index),
             "owner": OWNER, "archived": False, "version": 1, "created_at": now, "updated_at": now}
            for index in range(CATEGORY_COUNT)])
        session.execute(insert(db.BudgetRule), list(_rules(now)))
        session.execute(insert(db.BudgetTransaction), transactions)
        session.execute(insert(db.BudgetTransactionMetadata), metadata)
        session.execute(insert(db.BudgetAnnotation), annotations)
        session.execute(insert(db.BudgetReceipt), receipts)
        session.execute(insert(db.BudgetTransferDecision), [decision])
    return median(len(row["payload_json"].encode()) for row in transactions)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _projection_digest(sessions):
    store = views.BudgetAnalyticsViews(sessions, cursor_secret=SESSION_SECRET)
    with store._read(OWNER) as session:
        snapshot = store._projection(session, OWNER)
    return _digest({
        "snapshot": snapshot["digest"], "transfers": snapshot["_transfers"], "counts": snapshot["counts"],
        "rows": [[row[key] for key in ("account_id", "entry_reference", "financial_fp", "transfer_fp", "eligible",
                                      "effective", "base_effective", "transfer")] for row in snapshot["_records"]],
    })


def _profile_stats(profile):
    stats = pstats.Stats(profile).stats
    entries = {(Path(filename).name, name): (calls, self_time, cumulative)
               for (filename, _, name), (_, calls, self_time, cumulative, _) in stats.items()
               if "/hestia/budget/" in filename}
    return {label: {"calls": calls, "self_ms": round(self_time * 1000, 2), "ms": round(cumulative * 1000, 2)}
            for label, entry in HOTSPOTS.items()
            for calls, self_time, cumulative in [entries.get(entry, (0, 0, 0))]}


async def _sample_http(client, headers, operation):
    started = perf_counter()
    async with client.get(f"{analytics_api.PREFIX}/{operation}", headers=headers, params=READS[operation]) as response:
        body = await response.read()
        elapsed = (perf_counter() - started) * 1000
        if response.status != 200:
            raise RuntimeError(f"{operation} returned {response.status}: {body!r}")
    return elapsed, json.loads(body)


async def _measure(args, sessions):
    headers = {"Cookie": "hestia_session=" + auth.make_session(OWNER, now=web._now(), secret=SESSION_SECRET),
               "X-Hestia-Contract-Version": "0.72.0"}
    timings = {name: {"cold": [], "warm": []} for name in READS}
    digests, profiles = {}, {}
    async with TestClient(TestServer(web.make_app(SimpleNamespace()))) as client:
        async def sample(operation):
            elapsed, body = await _sample_http(client, headers, operation)
            if "next_cursor" in body:
                body["next_cursor"] = body["next_cursor"] is not None  # encrypted cursors use a random nonce
            digest = _digest(body)
            if digests.setdefault(operation, digest) != digest:
                raise RuntimeError(f"{operation} changed across identical requests")
            return elapsed, body

        for _ in range(args.repeats):
            views.clear_projection_cache()
            elapsed, panel = await sample("uncategorised")
            timings["uncategorised"]["cold"].append(elapsed)
            # Recurring hints are memoized separately on the projection and shared by other reads.
            await sample("recurring")
            for operation in READS:
                elapsed, _ = await sample(operation)
                timings[operation]["warm"].append(elapsed)
            for operation in ("monthly-budget", "monthly-budget/charts"):
                views.clear_projection_cache()
                elapsed, _ = await sample(operation)
                timings[operation]["cold"].append(elapsed)

        # Profile inside the worker: the actual route runs its synchronous read with asyncio.to_thread.
        read = analytics_api._read
        views.clear_projection_cache()
        for mode in ("cold", "warm"):
            hotspots = {}

            def profile_read(*values, **keywords):
                profile = cProfile.Profile()
                result = profile.runcall(read, *values, **keywords)
                hotspots.update(_profile_stats(profile))
                if args.profile_dir:
                    profile.dump_stats(args.profile_dir / f"{mode}.pstats")
                return result

            with patch.object(analytics_api, "_read", profile_read):
                elapsed, _ = await sample("uncategorised")
            profiles[mode] = {"http_ms": round(elapsed, 2), "hotspots": hotspots}
    return {
        "groups": len(panel["groups"]), "projection_sha256": _projection_digest(sessions), "response_sha256": digests,
        "http_median_ms": {name: {mode: round(median(values), 2) for mode, values in modes.items() if values}
                           for name, modes in timings.items()},
        "profile": profiles,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transactions", type=int, default=4400)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--compare", type=Path, help="require the same fixture and output hashes as this JSON report")
    parser.add_argument("--profile-dir", type=Path, help="save cold.pstats and warm.pstats")
    parser.add_argument("--max-cold-ms", type=float, help="fail if the uncategorised cold median exceeds this time")
    parser.add_argument("--max-warm-ms", type=float, help="fail if the uncategorised warm median exceeds this time")
    args = parser.parse_args()
    if args.transactions < 240 or args.repeats < 1:
        parser.error("use at least 240 transactions and one repetition")
    if args.profile_dir:
        args.profile_dir.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory(prefix="hestia-synthetic-analytics-") as directory:
        path = Path(directory) / "ledger.db"
        key_file = path.with_suffix(".key")
        key_file.write_bytes(RULE_SECRET)
        key_file.chmod(0o400)
        environment = {"HESTIA_DB": str(path), "HESTIA_PERSIST": "sqlite", "HESTIA_BUDGET_HTTP_ENABLED": "1",
                       "HESTIA_BUDGET_PUBLIC_ORIGIN": "https://hestia.example.test", analytics_api.FLAG: "1",
                       "HESTIA_BUDGET_RECEIPTS_ENABLED": "1", "HESTIA_BUDGET_RULE_KEY_FILE": str(key_file),
                       "HESTIA_BUDGET_MONTH_CONFIG": "",
                       "HESTIA_BUDGET_JOBS_ENABLED": "0", "HESTIA_BUDGET_POLLER_ENABLED": "0",
                       "HESTIA_BUDGET_CONSENT_ENABLED": "0"}
        with patch.dict(os.environ, environment), patch.object(web, "_AUTH_ENABLED", True), \
             patch.object(web, "_SESSION_SECRET", SESSION_SECRET), \
             patch.object(auth, "load_users", return_value={OWNER: "synthetic-unused-password"}), \
             patch.object(views.BudgetAnalyticsViews, "_now", return_value=AS_OF.timestamp()):
            engine, sessions = db.init_db()
            try:
                store_sql.cutover_users(engine, {OWNER: "synthetic-unused-password"})
                payload_bytes = seed_ledger(sessions, args.transactions)
                report = {"transactions": args.transactions, "rules": RULE_COUNT,
                          "median_transaction_payload_bytes": payload_bytes, **asyncio.run(_measure(args, sessions))}
            finally:
                db.reset_engine_cache()
    serialized = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(serialized, encoding="utf-8")
    print(serialized, end="")
    if args.compare:
        previous = json.loads(args.compare.read_text(encoding="utf-8"))
        for key in ("transactions", "rules", "groups", "median_transaction_payload_bytes",
                    "projection_sha256", "response_sha256"):
            if previous[key] != report[key]:
                parser.exit(1, f"Baseline differs for {key}\n")
    medians = report["http_median_ms"]["uncategorised"]
    for mode, maximum in (("cold", args.max_cold_ms), ("warm", args.max_warm_ms)):
        if maximum is not None and medians[mode] > maximum:
            parser.exit(1, f"Uncategorised {mode} median {medians[mode]} ms exceeds {maximum} ms\n")


if __name__ == "__main__":
    main()
