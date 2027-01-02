"""Unit and integration tests for whole-household presence automations (#747).

All accounts, device IDs, node numbers, and schedule times are synthetic.
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from hestia import (
    alarm,
    alarm_api,
    auth,
    authz,
    automations,
    db,
    mcp_automations,
    mcp_oauth,
    mcp_tools,
    proxy,
    store_sql,
    web,
)
from hestia.automations import (
    AutomationEngine,
    AutomationStore,
    Rule,
    household_timing_hash,
    is_household_audit,
    rule_uses_household,
    spec_uses_household,
)
from hestia.budget import device_token
from hestia.registry import Registry
from tests.app_startup import quiet_startup
from tests.mcp_fixture import ALL_SCOPES, McpHttpBase

DAY_WINDOW = {"type": "time_window", "start": "08:00", "end": "20:00"}
NIGHT_WINDOW = {"type": "time_window", "start": "20:00", "end": "08:00"}
LAMP_ON = {"op": "switch", "node": 14, "on": True}
LAMP_OFF = {"op": "switch", "node": 14, "on": False}
THREE_LAMP_RULES = (
    {
        "id": "lamp-day-on",
        "trigger": {"type": "household", "state": "occupied"},
        "conditions": [DAY_WINDOW],
        "actions": [LAMP_ON],
    },
    {
        "id": "lamp-day-away",
        "trigger": {"type": "household", "state": "empty"},
        "conditions": [DAY_WINDOW],
        "actions": [LAMP_OFF],
    },
    {
        "id": "lamp-night-off",
        "trigger": {"type": "household", "state": "any"},
        "conditions": [NIGHT_WINDOW],
        "actions": [LAMP_OFF],
    },
)


class _FakeGatewaySession:
    """Synthetic gateway session recording injected frames and decoded switch states."""

    def __init__(self, rt: proxy.ProxyRuntime) -> None:
        self.rt = rt
        self.frames: list[bytes] = []
        self.fail_next = False
        self.on_inject = None

    async def inject_to_device(self, raw: bytes) -> None:
        if self.on_inject is not None:
            await self.on_inject(raw)
        if self.fail_next:
            self.fail_next = False
            raise OSError("synthetic gateway disconnect")
        self.frames.append(raw)
        proxy._echo_command_frame(self.rt, raw)


def _setup_household_db(tmp_dir: str, members=("alice", "bob"), *, extra_users=()):
    """Create an isolated SQLite DB in custom catalog policy phase with synthetic accounts."""
    db_file = Path(tmp_dir) / "synthetic.db"
    engine, sessions = db.init_db(db_file)
    all_users = {name: "scrypt$synthetic" for name in (*members, *(u for u, _ in extra_users))}
    store_sql.cutover_users(engine, all_users)
    with sessions.begin() as session:
        session.merge(db.AppMeta(key=store_sql._SESSION_PHASE_KEY, value=store_sql.SESSION_PHASE_V2))
        session.merge(db.AppMeta(key=authz.POLICY_PHASE_KEY, value=authz.POLICY_PHASE_CUSTOM))
        session.execute(db.PermissionGrant.__table__.delete())
        for name in members:
            for perm in (
                "ioc.view",
                "ioc.control",
                "ioc.configure",
                "alarm.view",
                "alarm.control",
                "presence.report",
                "system.audit.view",
                "system.manage_users",
            ):
                session.add(db.PermissionGrant(username=name, permission_id=perm, target_owner=None))
        for name, perms in extra_users:
            for perm in perms:
                session.add(db.PermissionGrant(username=name, permission_id=perm, target_owner=None))
    return db_file, engine, sessions


def _enroll_phone(sessions, username: str, device_id: str, now: float, *, state: str | None = None,
                  reported_at: float | None = None, expires_at: float | None = None) -> None:
    exp = (now + 90 * 86400) if expires_at is None else expires_at
    with sessions.begin() as session:
        session.add(
            db.BudgetReceiptDeviceToken(
                id=device_id,
                owner=username,
                actor=username,
                token_hmac=hashlib.sha256(device_id.encode()).hexdigest(),
                device_name=f"Phone-{device_id}",
                created_at=now - 60,
                expires_at=exp,
                hard_expires_at=now + 180 * 86400,
                sliding_written_at=now - 60,
                issued_permissions=json.dumps([alarm.PERMISSION_REPORT]),
            )
        )
        session.add(
            db.AlarmPresence(
                device_id=device_id,
                username=username,
                state=state,
                reported_at=reported_at,
            )
        )


def _set_phone_report(sessions, device_id: str, state: str | None, reported_at: float | None) -> None:
    with sessions.begin() as session:
        row = session.get(db.AlarmPresence, device_id)
        row.state = state
        row.reported_at = reported_at


class HouseholdPresenceEvaluationTests(unittest.TestCase):
    """Read-only whole-household presence function on alarm_presence."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.now = 1_770_000_000.0
        self.db_file, self.engine, self.sessions = _setup_household_db(self.tmp.name, ("alice", "bob"))
        self.env = mock.patch.dict(
            os.environ,
            {"HESTIA_DB": str(self.db_file), "HESTIA_PERSIST": "sqlite"},
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_unrecovered_engine_without_db_file_returns_unknown_without_creating_db(self):
        missing = Path(self.tmp.name) / "nonexistent.db"
        with mock.patch.dict(os.environ, {"HESTIA_DB": str(missing), "HESTIA_PERSIST": "json"}):
            eng = alarm.AlarmEngine(clock=lambda: self.now)
            self.addCleanup(lambda: asyncio.run(eng.shutdown()))
            self.assertEqual(eng.household_presence(), alarm.HOUSEHOLD_UNKNOWN)
            self.assertFalse(missing.exists())

    def test_db_error_returns_unknown(self):
        eng = alarm.AlarmEngine(sessions=self.sessions, clock=lambda: self.now)
        self.addCleanup(lambda: asyncio.run(eng.shutdown()))
        with mock.patch("hestia.alarm.household_presence", side_effect=RuntimeError("boom")):
            self.assertEqual(eng.household_presence(), alarm.HOUSEHOLD_UNKNOWN)

    def test_no_eligible_members_returns_unknown(self):
        with self.sessions.begin() as session:
            session.execute(db.PermissionGrant.__table__.delete())
        eng = alarm.AlarmEngine(sessions=self.sessions, clock=lambda: self.now)
        self.addCleanup(lambda: asyncio.run(eng.shutdown()))
        self.assertEqual(eng.household_presence(), alarm.HOUSEHOLD_UNKNOWN)

    def test_two_person_transitions_unknown_stale_uncounted_and_mode_hold_independence(self):
        eng = alarm.AlarmEngine(sessions=self.sessions, clock=lambda: self.now)
        self.addCleanup(lambda: asyncio.run(eng.shutdown()))
        # Only alice has a phone; bob is eligible (has presence.report) but NEVER enrolled a phone
        # (no AlarmHouseholdMember row) -> bob does not block "empty"!
        _enroll_phone(self.sessions, "alice", "dev-a", self.now, state="away", reported_at=self.now - 10)
        self.assertEqual(eng.household_presence(), alarm.HOUSEHOLD_EMPTY)
        # Once bob gets an AlarmHouseholdMember row (enrolled at least once, not left out, no counted phone),
        # household presence becomes "unknown" while alice is away, and "occupied" once alice reports home.
        with self.sessions.begin() as session:
            session.add(db.AlarmHouseholdMember(username="bob", held=False, left_out_by=None, left_out_at=None))
        self.assertEqual(eng.household_presence(), alarm.HOUSEHOLD_UNKNOWN)
        _set_phone_report(self.sessions, "dev-a", "home", self.now - 5)
        self.assertEqual(eng.household_presence(), alarm.HOUSEHOLD_OCCUPIED)

        # Enroll bob: 2 -> 1 -> 0 -> 1 transitions.
        _enroll_phone(self.sessions, "bob", "dev-b", self.now, state="home", reported_at=self.now - 5)
        self.assertEqual(eng.household_presence(), alarm.HOUSEHOLD_OCCUPIED)
        _set_phone_report(self.sessions, "dev-a", "away", self.now - 4)
        self.assertEqual(eng.household_presence(), alarm.HOUSEHOLD_OCCUPIED)  # 1 home, 1 away
        _set_phone_report(self.sessions, "dev-b", "away", self.now - 3)
        self.assertEqual(eng.household_presence(), alarm.HOUSEHOLD_EMPTY)     # 0 home, both away

        # One unknown (stale) + one home -> occupied; one unknown + one away -> unknown.
        stale_ts = self.now - alarm.DEFAULT_STALE_S - 5
        _set_phone_report(self.sessions, "dev-b", "away", stale_ts)
        self.assertEqual(eng.household_presence(), alarm.HOUSEHOLD_UNKNOWN)
        _set_phone_report(self.sessions, "dev-a", "home", self.now - 2)
        self.assertEqual(eng.household_presence(), alarm.HOUSEHOLD_OCCUPIED)

        # Former member who lost their phone (not left out, even when held=True) makes presence "unknown"
        # across all alarm modes (disarmed / armed / auto), and household_presence never writes or deletes rows.
        _set_phone_report(self.sessions, "dev-a", "away", self.now - 2)
        with self.sessions.begin() as session:
            tok_b = session.get(db.BudgetReceiptDeviceToken, "dev-b")
            tok_b.revoked_at = self.now - 1
            member_b = session.get(db.AlarmHouseholdMember, "bob")
            member_b.held = True
            member_b.left_out_by = None
            member_b.left_out_at = None
            session.merge(db.AlarmMode(id=1, mode=alarm.MODE_DISARMED, set_by="alice", set_at=self.now))
        for mode in (alarm.MODE_DISARMED, alarm.MODE_ARMED, alarm.MODE_AUTO):
            with self.sessions.begin() as session:
                session.get(db.AlarmMode, 1).mode = mode
            self.assertEqual(eng.household_presence(), alarm.HOUSEHOLD_UNKNOWN)
        with self.sessions() as session:
            self.assertIsNotNone(session.get(db.AlarmPresence, "dev-b"))  # strictly read-only

        # Once a manager explicitly leaves bob out (left_out_by set), bob no longer blocks "empty".
        with self.sessions.begin() as session:
            member_b = session.get(db.AlarmHouseholdMember, "bob")
            member_b.left_out_by = "alice"
            member_b.left_out_at = self.now - 1
        self.assertEqual(eng.household_presence(), alarm.HOUSEHOLD_EMPTY)


class HouseholdGrammarAndEngineUnitTests(unittest.TestCase):
    """Validation, helpers, condition evaluation, action planning, and flush edge cases."""

    def test_validation_and_helpers(self):
        with self.assertRaisesRegex(ValueError, r"trigger\.state"):
            Rule.from_dict({"id": "r", "trigger": {"type": "household", "state": "bogus"}, "actions": [LAMP_ON]})
        with self.assertRaisesRegex(ValueError, r"trigger\.state 'any' requires at least one 'time_window'"):
            Rule.from_dict({"id": "r", "trigger": {"type": "household", "state": "any"}, "actions": [LAMP_ON]})
        with self.assertRaisesRegex(ValueError, r"conditions\[0\]\.state"):
            Rule.from_dict({
                "id": "r",
                "trigger": {"type": "time", "at": "09:00"},
                "conditions": [{"type": "household", "state": "any"}],
                "actions": [LAMP_ON],
            })
        with self.assertRaisesRegex(ValueError, r"conditions\[0\]\.type"):
            Rule.from_dict({
                "id": "r",
                "trigger": {"type": "time", "at": "09:00"},
                "conditions": [{"type": "bogus", "state": "occupied"}],
                "actions": [LAMP_ON],
            })
        with self.assertRaisesRegex(ValueError, r"conditions\[0\] must be an object"):
            Rule.from_dict({
                "id": "r",
                "trigger": {"type": "time", "at": "09:00"},
                "conditions": ["not-an-object"],
                "actions": [LAMP_ON],
            })

        r_trig = Rule.from_dict({"id": "t", "trigger": {"type": "household", "state": "occupied"}, "actions": [LAMP_ON]})
        r_cond = Rule.from_dict({
            "id": "c",
            "trigger": {"type": "time", "at": "09:00"},
            "conditions": [{"type": "household", "state": "empty"}],
            "actions": [LAMP_OFF],
        })
        r_plain = Rule.from_dict({"id": "p", "trigger": {"type": "time", "at": "09:00"}, "actions": [LAMP_ON]})
        self.assertFalse(rule_uses_household(None))
        self.assertFalse(rule_uses_household(r_plain))
        self.assertTrue(rule_uses_household(r_trig))
        self.assertTrue(rule_uses_household(r_cond))

        self.assertFalse(spec_uses_household("not-a-dict"))
        self.assertFalse(spec_uses_household({"trigger": {"type": "time", "at": "09:00"}}))
        self.assertTrue(spec_uses_household({"trigger": {"type": "household", "state": "empty"}}))
        self.assertTrue(spec_uses_household({"conditions": ["bad", {"type": "household", "state": "occupied"}]}))

        self.assertTrue(is_household_audit({"actor": "automation:r1", "detail": "household"}))
        self.assertFalse(is_household_audit({"actor": "automation:r1", "detail": None}))
        self.assertTrue(is_household_audit({"action": "automation_set", "detail": "household rule update"}))
        self.assertTrue(is_household_audit({"action": "mcp_tool_call", "detail": "tool=automation_update household=1"}))
        self.assertFalse(is_household_audit({"action": "automation_set", "detail": "rule update"}))

    def test_adopt_levels_flush_and_condition_edges(self):
        saved_snapshots: list[dict] = []
        store = AutomationStore("unused.json")
        r1 = Rule.from_dict({"id": "r1", "trigger": {"type": "household", "state": "occupied"}, "actions": [LAMP_ON]})
        r_time = Rule.from_dict({
            "id": "t1",
            "trigger": {"type": "time", "at": "09:30"},
            "conditions": [{"type": "household", "state": "occupied"}],
            "actions": [LAMP_ON],
        })
        store.rules["r1"] = r1
        store.rules["t1"] = r_time
        thash = household_timing_hash(r1)

        eng = AutomationEngine(
            store,
            household_levels={"r1": (thash, False), "stale": ("deadbeef", True), "t1": ("wrong", True)},
            household_levels_writer=lambda snap: (saved_snapshots.append(dict(snap)) or True),
        )
        self.assertEqual(eng._household_levels, {"r1": (thash, False)})
        self.assertTrue(eng._household_levels_dirty)  # pruned stale entries marked dirty
        self.assertTrue(eng.flush_household_levels_sync())
        self.assertFalse(eng._household_levels_dirty)
        self.assertTrue(eng.flush_household_levels_sync())  # clean fast-path

        # Concurrent mutation while writer runs keeps _household_levels_dirty True.
        eng._set_household_level("r1", thash, True)
        eng._set_household_level("r1", thash, True)  # idempotent fast-path

        def mutating_writer(_snap):
            eng._household_levels["r1"] = (thash, False)
            return True

        eng._household_levels_writer = mutating_writer
        self.assertTrue(eng.flush_household_levels_sync())
        self.assertTrue(eng._household_levels_dirty)

        # Failing writer leaves _household_levels_dirty True and _write_household_levels_checked raises OSError.
        eng._household_levels_writer = lambda _snap: False
        self.assertFalse(eng.flush_household_levels_sync())
        with self.assertRaises(OSError):
            eng._write_household_levels_checked({})

        # Writer=None degrades cleanly in memory.
        eng._household_levels_writer = None
        eng._write_household_levels_checked({})
        self.assertTrue(eng.flush_household_levels_sync())
        self.assertFalse(eng._household_levels_dirty)

        # Household condition on a time trigger: unknown -> False, empty -> False, occupied -> True.
        rt = proxy.ProxyRuntime(engine=eng, mode="proxy")
        rt.registry.set_inactive(99, True)
        eng.set_rule(
            Rule.from_dict({
                "id": "t-extra",
                "trigger": {"type": "time", "at": "09:30"},
                "conditions": [{"type": "household", "state": "occupied"}],
                "actions": [
                    {"op": "switch", "node": 99, "on": True},
                    {"op": "ir", "file": "/ext/infrared/s.ir", "button": "Off"},
                    {"op": "switch"},
                ],
            })
        )
        eng.set_household_state("bogus-value")
        self.assertEqual(eng._household_state, "unknown")
        self.assertEqual(eng.on_time(rt, datetime.datetime(2026, 3, 10, 9, 30)), [])
        eng.set_household_state("empty")
        self.assertEqual(eng.on_time(rt, datetime.datetime(2026, 3, 10, 9, 30)), [])
        eng.set_household_state("occupied")
        self.assertEqual(len(eng.on_time(rt, datetime.datetime(2026, 3, 10, 9, 30))), 1)

    def test_old_store_loader_skips_unknown_rule_gracefully(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "automations.json"
            p.write_text(
                json.dumps({
                    "schema": 1,
                    "rules": [
                        {"id": "future-rule", "trigger": {"type": "future_v3", "state": "occupied"}, "actions": [LAMP_ON]},
                        {"id": "kept-time", "trigger": {"type": "time", "at": "10:00"}, "actions": [LAMP_OFF]},
                    ],
                }),
                encoding="utf-8",
            )
            loaded = AutomationStore.load(p)
            self.assertEqual(list(loaded.rules), ["kept-time"])


class HouseholdEngineAsyncAndSchedulerTests(unittest.IsolatedAsyncioTestCase):
    """End-to-end 3-rule schedule, restarts, gateway drop/retry, debounce, IR, and race safety."""

    async def test_three_rule_schedule_restart_unknown_and_simultaneous_night_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.addCleanup(db.reset_engine_cache)
            db_file, db_engine, sessions = _setup_household_db(tmp, ("alice", "bob"))
            now_epoch = [1_770_000_000.0]
            wall_now = [datetime.datetime(2026, 3, 10, 7, 50)]
            with mock.patch.dict(os.environ, {"HESTIA_DB": str(db_file), "HESTIA_PERSIST": "sqlite"}):
                _enroll_phone(sessions, "alice", "dev-a", now_epoch[0], state="away", reported_at=now_epoch[0])
                _enroll_phone(sessions, "bob", "dev-b", now_epoch[0], state="away", reported_at=now_epoch[0])

                reg_path = Path(tmp) / "reg.json"
                auto_path = Path(tmp) / "auto.json"
                auto_path.write_text(json.dumps({"schema": 1, "rules": list(THREE_LAMP_RULES)}), encoding="utf-8")
                reg, store = store_sql.open_stores(
                    registry_path=reg_path, automations_path=auto_path, users_path=Path(tmp) / "users.json",
                )

                def boot_runtime():
                    r_loaded, s_loaded = store_sql.open_stores(
                        registry_path=reg_path, automations_path=auto_path, users_path=Path(tmp) / "users.json",
                    )
                    eng = AutomationEngine(s_loaded, wall=lambda: wall_now[0])
                    rt = proxy.ProxyRuntime(registry=r_loaded, engine=eng, mode="proxy")
                    rt.audit_engine = db_engine
                    rt.alarm_engine = alarm.AlarmEngine(sessions=sessions, clock=lambda: now_epoch[0])
                    gw = _FakeGatewaySession(rt)
                    rt.sessions.append(gw)
                    return rt, gw

                async def tick(rt):
                    ticks = 0
                    finished_one = asyncio.Event()

                    async def one_shot_sleep(_delay):
                        nonlocal ticks
                        ticks += 1
                        if ticks == 1:
                            return
                        finished_one.set()
                        await asyncio.Event().wait()

                    with mock.patch("hestia.proxy.asyncio.sleep", side_effect=one_shot_sleep):
                        sched = asyncio.create_task(proxy._scheduler(rt, now=lambda: wall_now[0], interval=0.005))
                        await finished_one.wait()
                        sched.cancel()
                        await asyncio.gather(sched, return_exceptions=True)

                rt, gw = boot_runtime()
                self.addCleanup(rt.alarm_engine.shutdown)

                # 1) 07:50 (night window active, empty): baseline tick -> no fire!
                await tick(rt)
                self.assertEqual(gw.frames, [])

                # 2) 08:00 (day window starts while both away -> empty): day-away crosses False -> True ONCE.
                wall_now[0] = datetime.datetime(2026, 3, 10, 8, 0)
                await tick(rt)
                self.assertEqual(len(gw.frames), 1)
                self.assertIs(rt.state.switches.get(14), False)
                gw.frames.clear()

                # 3) Alice comes home at 09:00 -> occupied -> lamp-day-on fires ON.
                wall_now[0] = datetime.datetime(2026, 3, 10, 9, 0)
                now_epoch[0] += 60
                _set_phone_report(sessions, "dev-a", "home", now_epoch[0])
                await tick(rt)
                self.assertEqual(len(gw.frames), 1)
                self.assertIs(rt.state.switches.get(14), True)
                gw.frames.clear()

                # 4) Bob also comes home -> still occupied -> idempotent (no second ON).
                now_epoch[0] += 60
                _set_phone_report(sessions, "dev-b", "home", now_epoch[0])
                await tick(rt)
                self.assertEqual(gw.frames, [])

                # 5) Transient unknown mid-window followed by occupied -> does NOT re-fire!
                stale = now_epoch[0] - alarm.DEFAULT_STALE_S - 10
                _set_phone_report(sessions, "dev-a", "home", stale)
                _set_phone_report(sessions, "dev-b", "home", stale)
                await tick(rt)
                self.assertEqual(gw.frames, [])
                now_epoch[0] += 60
                _set_phone_report(sessions, "dev-a", "home", now_epoch[0])
                await tick(rt)
                self.assertEqual(gw.frames, [])

                # 6) Restart without change at 12:00 -> SQLite persisted levels prevent re-firing!
                await rt.alarm_engine.shutdown()
                wall_now[0] = datetime.datetime(2026, 3, 10, 12, 0)
                rt, gw = boot_runtime()
                await tick(rt)
                self.assertEqual(gw.frames, [])

                # 7) Simultaneous last departure + 20:00 night start on the SAME tick -> only night-off fires ONCE!
                wall_now[0] = datetime.datetime(2026, 3, 10, 20, 0)
                now_epoch[0] += 60
                _set_phone_report(sessions, "dev-a", "away", now_epoch[0])
                _set_phone_report(sessions, "dev-b", "away", now_epoch[0])
                await tick(rt)
                self.assertEqual(len(gw.frames), 1)
                self.assertIs(rt.state.switches.get(14), False)
                gw.frames.clear()

                # 8) Return home at night (23:00) -> does NOT switch lamp on; next morning 08:00 while unknown -> waits,
                #    then fires ON as soon as a fresh home report arrives at 08:05!
                wall_now[0] = datetime.datetime(2026, 3, 10, 23, 0)
                now_epoch[0] += 60
                _set_phone_report(sessions, "dev-a", "home", now_epoch[0])
                await tick(rt)
                self.assertEqual(gw.frames, [])

                wall_now[0] = datetime.datetime(2026, 3, 11, 8, 0)
                stale = now_epoch[0] - alarm.DEFAULT_STALE_S - 10
                _set_phone_report(sessions, "dev-a", "home", stale)
                _set_phone_report(sessions, "dev-b", "away", stale)
                await tick(rt)
                self.assertEqual(gw.frames, [])  # unknown at 08:00 -> waits

                wall_now[0] = datetime.datetime(2026, 3, 11, 8, 5)
                now_epoch[0] += 60
                _set_phone_report(sessions, "dev-a", "home", now_epoch[0])
                await tick(rt)
                self.assertEqual(len(gw.frames), 1)
                self.assertIs(rt.state.switches.get(14), True)
                gw.frames.clear()

                # 9) Long downtime spanning two window boundaries (down Day 2 19:30 occupied -> back Day 3 09:00 occupied):
                #    no rule ran in between, stored boolean True stays True and nothing fires redundantly.
                await rt.alarm_engine.shutdown()
                wall_now[0] = datetime.datetime(2026, 3, 12, 9, 0)
                now_epoch[0] += 60
                _set_phone_report(sessions, "dev-a", "home", now_epoch[0])
                rt, gw = boot_runtime()
                await tick(rt)
                self.assertEqual(gw.frames, [])

                # 10) Evening 20:00 while presence is completely unknown -> "any" rule STILL turns lamp OFF!
                wall_now[0] = datetime.datetime(2026, 3, 12, 20, 0)
                stale = now_epoch[0] - alarm.DEFAULT_STALE_S - 10
                _set_phone_report(sessions, "dev-a", "home", stale)
                _set_phone_report(sessions, "dev-b", "away", stale)
                await tick(rt)
                self.assertEqual(len(gw.frames), 1)
                self.assertIs(rt.state.switches.get(14), False)
                await rt.alarm_engine.shutdown()

    async def test_gateway_disconnect_oserror_debounce_ir_and_concurrent_delete_races(self):
        """Covers:
        - No gateway session connected -> household rules not evaluated;
        - OSError on switch + IR rule -> neither level, debounce, audit, nor IR advances; next tick delivers once;
        - Concurrent delete of rule beta while rule alpha is sending -> beta never sends;
        - Deleting rule while its own send is in flight -> level not resurrected;
        - Stalled background flush writer racing _control_automation_delete -> deleted level never resurrected in SQLite.
        """
        with tempfile.TemporaryDirectory() as tmp:
            self.addCleanup(db.reset_engine_cache)
            db_file, db_engine, sessions = _setup_household_db(tmp, ("alice",))
            with mock.patch.dict(os.environ, {"HESTIA_DB": str(db_file), "HESTIA_PERSIST": "sqlite"}):
                reg_path = Path(tmp) / "reg.json"
                auto_path = Path(tmp) / "auto.json"
                rule_spec = {
                    "id": "combo-on",
                    "debounce": 120.0,
                    "trigger": {"type": "household", "state": "occupied"},
                    "conditions": [DAY_WINDOW],
                    "actions": [
                        LAMP_ON,
                        {"op": "ir", "file": "/ext/infrared/synthetic.ir", "button": "Toggle"},
                    ],
                }
                auto_path.write_text(json.dumps({"schema": 1, "rules": [rule_spec]}), encoding="utf-8")
                reg, store = store_sql.open_stores(
                    registry_path=reg_path, automations_path=auto_path, users_path=Path(tmp) / "users.json",
                )
                mono = [100.0]
                wall = [datetime.datetime(2026, 3, 10, 7, 0)]
                eng = AutomationEngine(store, clock=lambda: mono[0], wall=lambda: wall[0])
                rt = proxy.ProxyRuntime(registry=reg, engine=eng, mode="proxy")
                rt.ir_queue = asyncio.Queue(maxsize=10)
                rt.audit_engine = db_engine

                # No gateway session at 07:00 -> nothing evaluated, _household_levels still empty.
                eng.set_household_state("occupied")
                await eng.run_household(rt, None, proxy._inject)
                self.assertEqual(eng._household_levels, {})

                # Attach gateway session and baseline at 07:00 (outside 08:00-20:00 -> level False).
                gw = _FakeGatewaySession(rt)
                rt.sessions.append(gw)
                await eng.run_household(rt, None, proxy._inject)
                await proxy._flush_household_levels(rt)
                thash = household_timing_hash(store.rules["combo-on"])
                self.assertEqual(eng._household_levels["combo-on"], (thash, False))

                # 08:00 rising edge with gateway OSError -> switch failed, IR queue MUST stay empty,
                # debounce MUST NOT be consumed, level MUST stay False!
                wall[0] = datetime.datetime(2026, 3, 10, 8, 0)
                gw.fail_next = True
                await eng.run_household(rt, wall[0], proxy._inject)
                self.assertEqual(gw.frames, [])
                self.assertTrue(rt.ir_queue.empty())
                self.assertNotIn("combo-on", eng._last_fired)
                self.assertEqual(eng._household_levels["combo-on"], (thash, False))

                # Retry 5 seconds later (well within 120s debounce!) succeeds -> 1 switch frame + 1 IR item!
                mono[0] = 105.0
                await eng.run_household(rt, wall[0], proxy._inject)
                self.assertEqual(len(gw.frames), 1)
                self.assertEqual(rt.ir_queue.qsize(), 1)
                self.assertEqual(eng._household_levels["combo-on"], (thash, True))
                # Wait for fire-and-forget audit future
                await asyncio.sleep(0.05)

                # Debounce suppression when level goes False -> True within 120s, and condition suppression:
                wall[0] = datetime.datetime(2026, 3, 10, 21, 0)
                await eng.run_household(rt, wall[0], proxy._inject)  # True -> False
                wall[0] = datetime.datetime(2026, 3, 11, 8, 0)
                mono[0] = 150.0  # 45s < 120s debounce
                gw.frames.clear()
                await eng.run_household(rt, wall[0], proxy._inject)  # debounced, consumes edge
                self.assertEqual(gw.frames, [])
                self.assertEqual(eng._household_levels["combo-on"], (thash, True))

                # Two rules alpha and beta due on the same tick; alpha's send deletes beta!
                alpha = {
                    "id": "alpha",
                    "trigger": {"type": "household", "state": "occupied"},
                    "actions": [LAMP_ON],
                }
                beta = {
                    "id": "beta",
                    "trigger": {"type": "household", "state": "occupied"},
                    "actions": [LAMP_OFF],
                }
                await proxy._control_automation_set(rt, {"op": "automation_set", "rule": alpha})
                await proxy._control_automation_set(rt, {"op": "automation_set", "rule": beta})
                eng.set_household_state("empty")
                await eng.run_household(rt, wall[0], proxy._inject)  # baseline both False
                eng.set_household_state("occupied")

                async def delete_beta_during_alpha(_raw):
                    gw.on_inject = None
                    deleted = await proxy._control_automation_delete(rt, {"op": "automation_delete", "id": "beta"})
                    self.assertTrue(deleted["deleted"])

                gw.on_inject = delete_beta_during_alpha
                await eng.run_household(rt, wall[0], proxy._inject)
                self.assertEqual(len(gw.frames), 1)  # ONLY alpha sent; deleted beta never sent!
                self.assertNotIn("beta", eng._household_levels)

                # Deleting alpha while alpha's own send is in flight does not resurrect alpha's level,
                # and disconnecting session mid-loop breaks cleanly.
                eng.set_household_state("empty")
                await eng.run_household(rt, wall[0], proxy._inject)
                eng.set_household_state("occupied")

                async def delete_alpha_and_drop_session(_raw):
                    gw.on_inject = None
                    await proxy._control_automation_delete(rt, {"op": "automation_delete", "id": "alpha"})
                    rt.sessions.clear()

                gw.on_inject = delete_alpha_and_drop_session
                gw.frames.clear()
                await eng.run_household(rt, wall[0], proxy._inject)
                self.assertNotIn("alpha", eng._household_levels)
                rt.sessions.append(gw)

                # Stalled save_household_levels writer cannot resurrect a rule deleted meanwhile in SQLite!
                stale_snapshot = {"combo-on": (thash, False)}
                await proxy._control_automation_delete(rt, {"op": "automation_delete", "id": "combo-on"})
                self.assertTrue(store_sql.save_household_levels(stale_snapshot, engine=db_engine))
                self.assertEqual(store_sql.load_household_levels(engine=db_engine), {})

                # Editing ONLY actions during inject (LAMP_ON -> LAMP_OFF) preserves timing hash -> commits True
                # level & _last_fired so ON is sent once and the next tick in the same window does NOT send OFF!
                edit_on = {
                    "id": "edit-in-flight",
                    "trigger": {"type": "household", "state": "occupied"},
                    "conditions": [DAY_WINDOW],
                    "actions": [LAMP_ON],
                }
                edit_off = {**edit_on, "actions": [LAMP_OFF]}
                await proxy._control_automation_set(rt, {"op": "automation_set", "rule": edit_on})
                eng.set_household_state("empty")
                await eng.run_household(rt, wall[0], proxy._inject)  # baseline False
                eng.set_household_state("occupied")
                gw.frames.clear()

                async def swap_actions_during_inject(_raw):
                    gw.on_inject = None
                    await proxy._control_automation_set(rt, {"op": "automation_set", "rule": edit_off})

                gw.on_inject = swap_actions_during_inject
                await eng.run_household(rt, wall[0], proxy._inject)
                self.assertEqual(len(gw.frames), 1)
                self.assertIs(rt.state.switches.get(14), True)
                self.assertEqual(
                    eng._household_levels["edit-in-flight"],
                    (household_timing_hash(store.rules["edit-in-flight"]), True),
                )
                gw.frames.clear()
                # Next tick in the same window with occupied MUST NOT fire LAMP_OFF!
                await eng.run_household(rt, wall[0], proxy._inject)
                self.assertEqual(gw.frames, [])
                self.assertIs(rt.state.switches.get(14), True)

                # Conversely, editing trigger (changing timing hash) during inject leaves the new rule clean (no stale True).
                eng.set_household_state("empty")
                await eng.run_household(rt, wall[0], proxy._inject)  # level -> False
                eng.set_household_state("occupied")

                async def swap_trigger_during_inject(_raw):
                    gw.on_inject = None
                    await proxy._control_automation_set(
                        rt,
                        {
                            "op": "automation_set",
                            "rule": {**edit_off, "trigger": {"type": "household", "state": "empty"}},
                        },
                    )

                gw.on_inject = swap_trigger_during_inject
                await eng.run_household(rt, wall[0], proxy._inject)
                self.assertNotIn("edit-in-flight", eng._household_levels)
                await proxy._control_automation_delete(rt, {"op": "automation_delete", "id": "edit-in-flight"})

    async def test_inactive_partial_error_and_non_window_condition_branches(self):
        store = AutomationStore("unused.json")
        eng = AutomationEngine(store)
        rt = proxy.ProxyRuntime(engine=eng, mode="proxy")
        rt.registry.set_inactive(99, True)
        gw = _FakeGatewaySession(rt)
        rt.sessions.append(gw)

        # Rule 1: non-time_window condition false at rising edge -> consumes edge without firing.
        r_gated = Rule.from_dict({
            "id": "gated",
            "trigger": {"type": "household", "state": "occupied"},
            "conditions": [{"node": 5, "field": "switch", "op": "eq", "value": True}],
            "actions": [LAMP_ON],
        })
        # Rule 2: actions covering whole-inactive skip, partial-inactive lights, IR-only, and malformed frame action.
        r_mixed = Rule.from_dict({
            "id": "mixed",
            "enabled": True,
            "modes": ["proxy"],
            "trigger": {"type": "household", "state": "occupied"},
            "actions": [
                {"op": "switch", "node": 99, "on": True},
                {"op": "lights", "channels": [[99, 50], [14, 80]]},
                {"op": "ir", "file": "/ext/infrared/s.ir", "button": "Off"},
                {"op": "switch"},  # missing node/on -> build_command error branch
            ],
        })
        r_ir_only = Rule.from_dict({
            "id": "ir-only",
            "trigger": {"type": "household", "state": "occupied"},
            "actions": [{"op": "ir", "file": "/ext/infrared/s.ir", "button": "On"}],
        })
        r_disabled = Rule.from_dict({
            "id": "disabled",
            "enabled": False,
            "trigger": {"type": "household", "state": "occupied"},
            "actions": [LAMP_ON],
        })
        for r in (r_gated, r_mixed, r_ir_only, r_disabled):
            eng.set_rule(r)
        # Seed a stale mismatched hash on r_mixed to cover stale-hash eviction in run_household.
        eng._household_levels["mixed"] = ("stale-hash", True)
        eng.set_household_state("empty")
        await eng.run_household(rt, datetime.datetime(2026, 3, 10, 10, 0), proxy._inject)
        eng.set_household_state("occupied")
        await eng.run_household(rt, datetime.datetime(2026, 3, 10, 10, 1), proxy._inject)
        self.assertEqual(len(gw.frames), 1)  # partial lights frame sent

    async def test_flush_household_levels_cancel_contention_and_no_alarm_engine(self):
        store = AutomationStore("unused.json")
        r1 = Rule.from_dict({"id": "r1", "trigger": {"type": "household", "state": "occupied"}, "actions": [LAMP_ON]})
        store.rules["r1"] = r1
        eng = AutomationEngine(store)
        rt = proxy.ProxyRuntime(engine=eng, mode="proxy")

        # Scheduler with alarm_engine=None degrades to "unknown" and catches flush OSError.
        eng._household_levels_dirty = True
        eng._household_levels_writer = lambda _snap: False
        sched = asyncio.create_task(proxy._scheduler(rt, interval=0.005))
        await asyncio.sleep(0.02)
        sched.cancel()
        await asyncio.gather(sched, return_exceptions=True)
        self.assertTrue(eng._household_levels_dirty)

        # Writer=None under _flush_household_levels clears dirty; _inject without session returns False;
        # scheduler tick with no household rules and clean dirty flag skips household paths cleanly.
        self.assertFalse(await proxy._inject(rt, [b"\x7e\x00\x7e"]))
        eng._household_levels_writer = None
        await proxy._flush_household_levels(rt)
        self.assertFalse(eng._household_levels_dirty)
        store.rules.clear()
        eng.set_household_state("occupied")
        sched_idle = asyncio.create_task(proxy._scheduler(rt, interval=0.005))
        await asyncio.sleep(0.02)
        sched_idle.cancel()
        await asyncio.gather(sched_idle, return_exceptions=True)
        # When no enabled rule for rt.mode uses household, _scheduler resets _household_state to "unknown".
        self.assertEqual(eng._household_state, "unknown")
        store.rules["r1"] = r1

        # Second waiter seeing dirty already cleared after acquiring save_lock.
        eng._household_levels_dirty = True
        async with rt.save_lock:
            waiter = asyncio.create_task(proxy._flush_household_levels(rt))
            await asyncio.sleep(0)
            eng._household_levels_dirty = False
        await waiter

        # Cancellation while writer is in flight settles write and re-raises CancelledError.
        started = threading.Event()
        release = threading.Event()

        def slow_writer(_snap):
            started.set()
            release.wait(timeout=2.0)
            return True

        eng._household_levels_writer = slow_writer
        eng._household_levels_dirty = True
        task = asyncio.create_task(proxy._flush_household_levels(rt))
        await asyncio.to_thread(started.wait, 2.0)
        task.cancel()
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(eng._household_levels_dirty)

    async def test_scheduler_cancel_mid_batch_persists_delivered_rule_so_restart_sends_only_remaining(self):
        """Rule A delivered, rule B waiting in inject, scheduler cancelled at shutdown, restart -> only B is sent."""
        with tempfile.TemporaryDirectory() as tmp:
            self.addCleanup(db.reset_engine_cache)
            db_file, db_engine, sessions = _setup_household_db(tmp, ("alice",))
            now_epoch = [1_770_000_000.0]
            wall_now = [datetime.datetime(2026, 3, 10, 10, 0)]
            with mock.patch.dict(os.environ, {"HESTIA_DB": str(db_file), "HESTIA_PERSIST": "sqlite"}):
                _enroll_phone(sessions, "alice", "dev-a", now_epoch[0], state="away", reported_at=now_epoch[0])
                reg_path = Path(tmp) / "reg.json"
                auto_path = Path(tmp) / "auto.json"
                rules = [
                    {
                        "id": "rule-a",
                        "trigger": {"type": "household", "state": "occupied"},
                        "actions": [LAMP_ON],
                    },
                    {
                        "id": "rule-b",
                        "trigger": {"type": "household", "state": "occupied"},
                        "actions": [LAMP_OFF],
                    },
                ]
                auto_path.write_text(json.dumps({"schema": 1, "rules": rules}), encoding="utf-8")

                def boot():
                    r_loaded, s_loaded = store_sql.open_stores(
                        registry_path=reg_path, automations_path=auto_path, users_path=Path(tmp) / "users.json",
                    )
                    eng_loaded = AutomationEngine(s_loaded, wall=lambda: wall_now[0])
                    rt_loaded = proxy.ProxyRuntime(registry=r_loaded, engine=eng_loaded, mode="proxy")
                    rt_loaded.audit_engine = db_engine
                    rt_loaded.alarm_engine = alarm.AlarmEngine(sessions=sessions, clock=lambda: now_epoch[0])
                    gw_loaded = _FakeGatewaySession(rt_loaded)
                    rt_loaded.sessions.append(gw_loaded)
                    return rt_loaded, gw_loaded

                async def run_one_tick(rt_cur):
                    ticks = 0
                    done = asyncio.Event()

                    async def one_shot(_delay):
                        nonlocal ticks
                        ticks += 1
                        if ticks == 1:
                            return
                        done.set()
                        await asyncio.Event().wait()

                    with mock.patch("hestia.proxy.asyncio.sleep", side_effect=one_shot):
                        t = asyncio.create_task(proxy._scheduler(rt_cur, now=lambda: wall_now[0], interval=0.005))
                        await done.wait()
                        t.cancel()
                        await asyncio.gather(t, return_exceptions=True)

                rt1, gw1 = boot()
                self.addCleanup(rt1.alarm_engine.shutdown)

                # Baseline both rules at False while away.
                await run_one_tick(rt1)
                self.assertEqual(gw1.frames, [])

                # Alice reports home: rule-a delivers LAMP_ON, rule-b blocks inside inject, then SIGTERM cancels scheduler.
                now_epoch[0] += 30
                _set_phone_report(sessions, "dev-a", "home", now_epoch[0])
                inject_calls = 0
                b_waiting = asyncio.Event()

                async def stall_second_inject(_raw):
                    nonlocal inject_calls
                    inject_calls += 1
                    if inject_calls == 2:
                        b_waiting.set()
                        await asyncio.Event().wait()

                gw1.on_inject = stall_second_inject

                async def immediate_first_sleep(_delay):
                    return

                with mock.patch("hestia.proxy.asyncio.sleep", side_effect=immediate_first_sleep):
                    sched = asyncio.create_task(proxy._scheduler(rt1, now=lambda: wall_now[0], interval=0.005))
                    await b_waiting.wait()
                    sched.cancel()
                    await asyncio.gather(sched, return_exceptions=True)
                await proxy._persist_store(rt1)
                await proxy._flush_household_levels_shutdown(rt1)
                await rt1.alarm_engine.shutdown()

                self.assertEqual(len(gw1.frames), 1)
                self.assertIs(rt1.state.switches.get(14), True)
                persisted = store_sql.load_household_levels(engine=db_engine)
                self.assertIs(persisted["rule-a"][1], True)
                self.assertIs(persisted["rule-b"][1], False)

                # Restart: rule-a's True level was saved at shutdown, so ONLY rule-b (LAMP_OFF) fires!
                rt2, gw2 = boot()
                self.addCleanup(rt2.alarm_engine.shutdown)
                await run_one_tick(rt2)
                self.assertEqual(len(gw2.frames), 1)
                self.assertIs(rt2.state.switches.get(14), False)
                await rt2.alarm_engine.shutdown()

    def test_store_sql_household_level_helpers_edge_cases(self):
        self.assertEqual(store_sql._parse_household_levels(None), {})
        self.assertEqual(store_sql._parse_household_levels("{bad-json"), {})
        self.assertEqual(store_sql._parse_household_levels("[]"), {})
        self.assertEqual(
            store_sql._parse_household_levels('{"ok": ["h", true], "bad": [1, 2]}'),
            {"ok": ("h", True)},
        )
        self.assertEqual(
            store_sql._valid_household_hashes(["not-dict", {"id": ""}, {"id": "t", "trigger": {"type": "time", "at": "08:00"}, "actions": [LAMP_ON]}]),
            {},
        )
        with mock.patch.dict(os.environ, {"HESTIA_PERSIST": "json"}):
            self.assertFalse(store_sql.save_household_levels({"r": ("h", True)}))
            self.assertEqual(store_sql.load_household_levels(), {})
            store_sql.attach_household_levels(None)

        with tempfile.TemporaryDirectory() as tmp:
            self.addCleanup(db.reset_engine_cache)
            db_file = Path(tmp) / "levels.db"
            engine, sessions = db.init_db(db_file)
            with mock.patch.dict(os.environ, {"HESTIA_DB": str(db_file), "HESTIA_PERSIST": "sqlite"}):
                # Save and load without _AUTHORITATIVE, then clear with empty dict.
                self.assertTrue(store_sql.save_household_levels({"r1": ("h1", True)}))
                self.assertEqual(store_sql.load_household_levels(), {"r1": ("h1", True)})
                self.assertTrue(store_sql.save_household_levels({}))
                self.assertEqual(store_sql.load_household_levels(), {})

                # Malformed Automation.rule_json under _AUTHORITATIVE is skipped safely, and pruning updates non-empty.
                r1_spec = {"id": "r1", "trigger": {"type": "household", "state": "occupied"}, "actions": [LAMP_ON]}
                r1_hash = household_timing_hash(Rule.from_dict(r1_spec))
                with sessions.begin() as session:
                    session.add(db.AppMeta(key="registry_authoritative", value="1"))
                    session.add(db.Automation(id="r1", position=0, rule_json=json.dumps(r1_spec)))
                    session.add(db.Automation(id="broken", position=1, rule_json="{not-json"))
                    session.add(
                        db.AppMeta(
                            key="automation_household_levels",
                            value=json.dumps({"r1": [r1_hash, True], "gone": ["x", False]}),
                        )
                    )
                    store_sql._prune_household_levels_in_session(session, [r1_spec])
                self.assertEqual(store_sql.load_household_levels(engine=engine), {"r1": (r1_hash, True)})
                self.assertTrue(store_sql.save_household_levels({"r1": (r1_hash, False), "gone": ("x", True)}))
                self.assertEqual(store_sql.load_household_levels(), {"r1": (r1_hash, False)})

                # attach_household_levels is idempotent when already wired.
                st = AutomationStore("unused.json", rules={"r1": Rule.from_dict(r1_spec)})
                ae = AutomationEngine(st)
                store_sql.attach_household_levels(ae)
                first_writer = ae._household_levels_writer
                store_sql.attach_household_levels(ae)
                self.assertIs(ae._household_levels_writer, first_writer)

                # Contention and generic failure paths on save/load.
                with mock.patch("hestia.store_sql._immediate_transaction",
                                side_effect=OperationalError("BEGIN", {}, sqlite3.OperationalError("database is locked"))):
                    self.assertFalse(store_sql.save_household_levels({"r1": (r1_hash, True)}, engine=engine))
                with mock.patch("hestia.store_sql._immediate_transaction", side_effect=RuntimeError("boom")):
                    self.assertFalse(store_sql.save_household_levels({"r1": (r1_hash, True)}, engine=engine))
                with mock.patch("hestia.store_sql.Session", side_effect=RuntimeError("load-boom")):
                    self.assertEqual(store_sql.load_household_levels(engine=engine), {})


class HouseholdWebPrivacyAndPermissionsTests(unittest.IsolatedAsyncioTestCase):
    """Privacy invariants and web /api/automations + /api/audit permission gating."""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.secret = b"synthetic-web-session-secret-747"
        self.origin = "https://hestia.example.test"
        self.db_file, self.db_engine, self.sessions = _setup_household_db(
            self.tmp.name,
            ("alice",),
            extra_users=(
                ("configurer", ("ioc.view", "ioc.configure", "system.audit.view")),
                ("auditor", ("ioc.view", "system.audit.view")),
            ),
        )
        self.env = mock.patch.dict(
            os.environ,
            {
                "HESTIA_DB": str(self.db_file),
                "HESTIA_PERSIST": "sqlite",
                "HESTIA_SESSION_SECRET": self.secret.decode(),
                "HESTIA_PUBLIC_ORIGIN": self.origin,
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)

        reg_path = Path(self.tmp.name) / "reg.json"
        auto_path = Path(self.tmp.name) / "auto.json"
        auto_path.write_text(
            json.dumps({
                "schema": 1,
                "rules": [
                    {
                        "id": "hh-rule",
                        "trigger": {"type": "household", "state": "occupied"},
                        "actions": [LAMP_ON],
                    },
                    {
                        "id": "plain-rule",
                        "trigger": {"type": "time", "at": "11:00"},
                        "actions": [LAMP_OFF],
                    },
                ],
            }),
            encoding="utf-8",
        )
        reg, store = store_sql.open_stores(
            registry_path=reg_path, automations_path=auto_path, users_path=Path(self.tmp.name) / "users.json",
        )
        self.rt = proxy.ProxyRuntime(registry=reg, engine=AutomationEngine(store), mode="proxy")
        self.rt.audit_engine = self.db_engine
        with mock.patch.multiple(web, _AUTH_ENABLED=True, _SESSION_SECRET=self.secret, _COOKIE_SECURE=False):
            with quiet_startup():
                app = web.make_app(self.rt)
                self.server = TestServer(app)
                self.client = TestClient(self.server)
                await self.client.start_server()
        self._web_patch = mock.patch.multiple(
            web, _AUTH_ENABLED=True, _SESSION_SECRET=self.secret, _COOKIE_SECURE=False,
        )
        self._web_patch.start()
        self.addCleanup(self._web_patch.stop)
        self.addCleanup(self.client.close)

    def _headers(self, username: str) -> dict[str, str]:
        with self.sessions() as session:
            gen = int(session.get(db.User, username).credential_generation)
        tok = auth.make_session(
            username,
            now=time.time(),
            secret=self.secret,
            generation=gen,
            purpose=auth.SESSION_PURPOSE_BROWSER,
        )
        return {
            "Cookie": f"hestia_session={tok}",
            "Origin": self.origin,
            "Content-Type": "application/json",
            "X-Hestia-Contract-Version": "0.137.0",
        }

    async def test_no_household_presence_leaked_in_state_globals_or_discovery_and_permissions_enforced(self):
        # 1) State, globals_snapshot, state_snapshot, and /api/discovery carry NO household state key.
        self.rt.engine.set_household_state("occupied")
        snap = proxy.state_snapshot(self.rt.state)
        self.assertNotIn("household", snap)
        self.assertNotIn("household", snap["globals"])
        disc = await self.client.get("/api/discovery", headers=self._headers("auditor"))
        self.assertEqual(disc.status, 200)
        disc_body = await disc.json()
        self.assertNotIn("household", disc_body)
        self.assertNotIn("household", disc_body["globals"])
        self.assertIn("household", disc_body["rule_vocab"]["trigger_types"])
        self.assertEqual(disc_body["rule_vocab"]["household_states"], ["occupied", "empty"])

        # Legacy 0.62.0 discovery omits household from rule_vocab so an unrefreshed 2.5.0 tab stays compatible.
        legacy_hdrs = {**self._headers("auditor"), "X-Hestia-Contract-Version": "0.62.0"}
        disc_legacy = await (await self.client.get("/api/discovery", headers=legacy_hdrs)).json()
        self.assertNotIn("household", disc_legacy["rule_vocab"]["trigger_types"])
        self.assertNotIn("household", disc_legacy["rule_vocab"]["condition_types"])
        self.assertNotIn("household_states", disc_legacy["rule_vocab"])
        self.assertNotIn("household_trigger_states", disc_legacy["rule_vocab"])

        # 2) configurer (has ioc.configure, lacks alarm.view) sees only plain-rule on GET /api/automations.
        res_cfg = await self.client.get("/api/automations", headers=self._headers("configurer"))
        self.assertEqual(res_cfg.status, 200)
        self.assertEqual([r["id"] for r in (await res_cfg.json())["automations"]], ["plain-rule"])

        # alice (has alarm.view) sees both rules.
        res_alice = await self.client.get("/api/automations", headers=self._headers("alice"))
        self.assertEqual([r["id"] for r in (await res_alice.json())["automations"]], ["hh-rule", "plain-rule"])

        # 3) configurer cannot create a new household rule, replace/disable hh-rule, turn plain-rule into household,
        #    or delete hh-rule (all 403), while editing plain-rule as a non-household rule works (200).
        for forbidden_rule in (
            {"id": "new-hh", "trigger": {"type": "household", "state": "empty"}, "actions": [LAMP_OFF]},
            {"id": "hh-rule", "enabled": False, "trigger": {"type": "time", "at": "09:00"}, "actions": [LAMP_OFF]},
            {
                "id": "plain-rule",
                "trigger": {"type": "time", "at": "11:00"},
                "conditions": [{"type": "household", "state": "occupied"}],
                "actions": [LAMP_OFF],
            },
        ):
            r = await self.client.post("/api/automations", data=json.dumps(forbidden_rule), headers=self._headers("configurer"))
            self.assertEqual(r.status, 403)

        r_del_hh = await self.client.post(
            "/api/automations/delete", data=json.dumps({"id": "hh-rule"}), headers=self._headers("configurer"),
        )
        self.assertEqual(r_del_hh.status, 403)

        r_ok = await self.client.post(
            "/api/automations",
            data=json.dumps({"id": "plain-rule", "trigger": {"type": "time", "at": "11:15"}, "actions": [LAMP_OFF]}),
            headers=self._headers("configurer"),
        )
        self.assertEqual(r_ok.status, 200)
        await self.client.post(
            "/api/automations",
            data=json.dumps({"id": "temp-plain", "trigger": {"type": "time", "at": "11:20"}, "actions": [LAMP_OFF]}),
            headers=self._headers("configurer"),
        )
        r_del_plain = await self.client.post(
            "/api/automations/delete",
            data=json.dumps({"id": "temp-plain"}),
            headers=self._headers("configurer"),
        )
        self.assertEqual(r_del_plain.status, 200)

        # 4) Audit feed privacy: record an ordinary firing row with detail=None (SQL NULL regression!),
        #    a household firing row, and then DELETE hh-rule as alice.
        gw = _FakeGatewaySession(self.rt)
        self.rt.sessions.append(gw)
        self.rt.engine.on_time(self.rt, datetime.datetime(2026, 3, 10, 11, 15))  # plain-rule fires with detail=None
        self.rt.engine.set_household_state("empty")
        await self.rt.engine.run_household(self.rt, datetime.datetime(2026, 3, 10, 11, 15), proxy._inject)
        self.rt.engine.set_household_state("occupied")
        await self.rt.engine.run_household(self.rt, datetime.datetime(2026, 3, 10, 11, 16), proxy._inject)
        await asyncio.sleep(0.05)

        r_alice_del = await self.client.post(
            "/api/automations/delete", data=json.dumps({"id": "hh-rule"}), headers=self._headers("alice"),
        )
        self.assertEqual(r_alice_del.status, 200)
        await asyncio.sleep(0.05)

        # Record a household MCP tool_call row owned by configurer to test calls filtering too.
        store_sql.append_audit(
            self.db_engine,
            actor="configurer",
            action=store_sql.AUDIT_TOOL_CALL,
            target="hh-rule",
            detail="tool=automation_update household=1",
            result="not_found",
            ts=1_770_000_100.0,
        )

        # configurer and auditor MUST STILL see automation:plain-rule (detail=None!) and NEVER see hh-rule's
        # firing or delete rows even after hh-rule was deleted!
        feed_cfg = await (await self.client.get("/api/audit", headers=self._headers("configurer"))).json()
        actors_cfg = [e["actor"] for e in feed_cfg["events"]]
        targets_cfg = [e["target"] for e in feed_cfg["events"]]
        self.assertIn("automation:plain-rule", actors_cfg)
        self.assertNotIn("automation:hh-rule", actors_cfg)
        self.assertNotIn("hh-rule", targets_cfg)

        # alice (has alarm.view) sees automation:hh-rule in /api/audit.
        feed_alice = await (await self.client.get("/api/audit", headers=self._headers("alice"))).json()
        self.assertIn("automation:hh-rule", [e["actor"] for e in feed_alice["events"]])

    async def test_web_helper_edge_branches_legacy_json_toctou_and_db_errors(self):
        # Legacy policy phase in _can_view_presence_in_session & _audit_feed, plus JSON mode and TOCTOU hooks.
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=authz.POLICY_PHASE_KEY, value=authz.POLICY_PHASE_LEGACY))
            session.get(db.User, "alice").role = "admin"
            session.get(db.User, "auditor").role = "viewer"
            self.assertTrue(web._can_view_presence_in_session(session, "alice"))
            self.assertFalse(web._can_view_presence_in_session(session, "auditor"))

        feed_viewer = await self.client.get("/api/audit", headers=self._headers("auditor"))
        self.assertEqual(feed_viewer.status, 200)

        # Restore custom phase and test TOCTOU PermissionError inside _commit_automation check_session / authorize_transition.
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=authz.POLICY_PHASE_KEY, value=authz.POLICY_PHASE_CUSTOM))

        # Simulate permission lost right before _commit_automation's authorize_transition / check_session runs:
        with mock.patch("hestia.web._request_may_view_presence", return_value=True):
            r_race = await self.client.post(
                "/api/automations",
                data=json.dumps({"id": "race-hh", "trigger": {"type": "household", "state": "empty"}, "actions": [LAMP_OFF]}),
                headers=self._headers("configurer"),
            )
            self.assertEqual(r_race.status, 403)

        auth_tr, _ = web._automation_presence_hooks(SimpleNamespace(get=lambda _k: "configurer"), False)
        with self.assertRaises(PermissionError):
            auth_tr(None, Rule.from_dict({"id": "x", "trigger": {"type": "household", "state": "empty"}, "actions": [LAMP_OFF]}))

        # Proxy _control_automation_set / _delete genuine OSError and PermissionError branches.
        bad_store = AutomationStore(Path(self.tmp.name) / "sub" / "auto.json", writer=lambda *_a: (_ for _ in ()).throw(OSError("disk full")))
        bad_rt = proxy.ProxyRuntime(engine=AutomationEngine(bad_store))
        err_set = await proxy._control_automation_set(
            bad_rt, {"op": "automation_set", "rule": {"id": "p", "trigger": {"type": "time", "at": "08:00"}, "actions": [LAMP_ON]}},
        )
        self.assertFalse(err_set["ok"])
        bad_store.rules["p"] = Rule.from_dict({"id": "p", "trigger": {"type": "time", "at": "08:00"}, "actions": [LAMP_ON]})
        err_del = await proxy._control_automation_delete(bad_rt, {"op": "automation_delete", "id": "p"})
        self.assertFalse(err_del["ok"])

        def fail_perm(_p, check=None):
            if check:
                try:
                    check(None)
                except Exception as exc:
                    raise OSError("db") from exc

        perm_store = AutomationStore(
            "unused.json",
            rules={"h": Rule.from_dict({"id": "h", "trigger": {"type": "household", "state": "empty"}, "actions": [LAMP_OFF]})},
            writer=fail_perm,
        )
        perm_rt = proxy.ProxyRuntime(engine=AutomationEngine(perm_store))
        with self.assertRaises(PermissionError):
            await proxy._control_automation_delete(
                perm_rt,
                {"op": "automation_delete", "id": "h"},
                authorize_transition=lambda _b, _a: True,
                check_session=lambda _s: (_ for _ in ()).throw(PermissionError("auth_forbidden")),
            )

        # _request_may_view_presence and _audit_feed auth-off, anonymous (fail-closed when auth is on), and JSON-mode branches.
        with mock.patch.object(web, "_AUTH_ENABLED", False):
            self.assertTrue(await web._request_may_view_presence({}))
            self.assertEqual((await self.client.get("/api/audit")).status, 200)
        self.assertFalse(await web._request_may_view_presence({}))
        with mock.patch.dict(os.environ, {"HESTIA_PERSIST": "json"}):
            self.assertTrue(await web._request_may_view_presence({web._USER_KEY: "u", web._ROLE_KEY: "admin"}))
            self.assertFalse(await web._request_may_view_presence({web._USER_KEY: "u", web._ROLE_KEY: "operator"}))

        # Bridge & DB error branches on _automations_list / _set / _delete / _audit_feed.
        for exc, expected_status in (
            (authz.PolicyPhaseUnsupported("unsupported"), 503),
            (sqlite3.OperationalError("db down"), 503),
        ):
            with mock.patch("hestia.web._request_may_view_presence", side_effect=exc):
                self.assertEqual((await self.client.get("/api/automations", headers=self._headers("alice"))).status, expected_status)
                self.assertEqual(
                    (await self.client.post("/api/automations", data="{}", headers=self._headers("alice"))).status,
                    expected_status,
                )
                self.assertEqual(
                    (await self.client.post("/api/automations/delete", data='{"id":"plain-rule"}', headers=self._headers("alice"))).status,
                    expected_status,
                )
        with mock.patch("hestia.store_sql.load_auth_state", side_effect=sqlite3.OperationalError("db down")):
            # middleware runs load_auth_state too; patch _presence_view_allowed directly for _audit_feed's own catch:
            pass
        with mock.patch("hestia.web._presence_view_allowed", side_effect=sqlite3.OperationalError("db down")):
            self.assertEqual((await self.client.get("/api/audit", headers=self._headers("alice"))).status, 503)


class HouseholdMcpTests(McpHttpBase):
    """Remote MCP tools with household rules, scope & permission gating, and audit marking."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # Activate custom policy phase with admin (has alarm.view) and configurer (ioc.configure only, no alarm.view).
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=store_sql._SESSION_PHASE_KEY, value=store_sql.SESSION_PHASE_V2))
            session.merge(db.AppMeta(key=authz.POLICY_PHASE_KEY, value=authz.POLICY_PHASE_CUSTOM))
            session.execute(db.PermissionGrant.__table__.delete())
            session.add(db.User(username="configurer", password_hash="unused", role="operator"))
            session.flush()
            for perm in ("ioc.view", "ioc.control", "ioc.configure", "alarm.view", "alarm.control", "system.manage_users"):
                session.add(db.PermissionGrant(username="admin", permission_id=perm, target_owner=None))
            for perm in ("ioc.view", "ioc.configure"):
                session.add(db.PermissionGrant(username="configurer", permission_id=perm, target_owner=None))
        reg = Registry(
            self.path.parent / "reg.json",
            nodes={"14": {"type": "light", "assistant": True}},
        )
        store = store_sql.load_automations(
            self.engine,
            self.path.parent / "auto.json",
            writer=store_sql.automations_db_writer(self.engine),
        )
        self.rt = proxy.ProxyRuntime(registry=reg, engine=AutomationEngine(store))
        self.rt.state.switches[14] = False
        self.rt.state.reported_switches.add(14)
        self.rt.audit_engine = self.engine
        alarm_api.attach_engine(self.rt, recover=True)
        self.addAsyncCleanup(self.rt.alarm_engine.shutdown)
        self.client.app[web._RT_KEY] = self.rt
        await proxy._control_automation_set(
            self.rt,
            {
                "op": "automation_set",
                "rule": {
                    "id": "hh-lamp",
                    "trigger": {"type": "household", "state": "occupied"},
                    "conditions": [DAY_WINDOW],
                    "actions": [LAMP_ON],
                },
            },
        )
        await proxy._control_automation_set(
            self.rt,
            {
                "op": "automation_set",
                "rule": {
                    "id": "plain-lamp",
                    "trigger": {"type": "time", "at": "09:00"},
                    "actions": [LAMP_OFF],
                },
            },
        )

    async def _call_tool(self, token: str, name: str, arguments: dict | None = None) -> dict:
        res = await self.client.post(
            "/api/mcp",
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        self.assertEqual(res.status, 200)
        return (await res.json())["result"]

    async def test_mcp_household_crud_scope_and_permission_isolation(self):
        client_id, secret = self.new_client(allow_automations=True)
        full_scopes = f"{ALL_SCOPES} hestia.automations.read hestia.automations.write"
        no_home_scopes = "hestia.automations.read hestia.automations.write"

        admin_full, _ = self.tokens(client_id, secret, user="admin", scope=full_scopes)
        admin_no_home, _ = self.tokens(client_id, secret, user="admin", scope=no_home_scopes)
        cfg_full, _ = self.tokens(client_id, secret, user="configurer", scope=full_scopes)

        # 1) Without hestia.home.read (or without alarm.view), automations_list hides hh-lamp without counting in not_listed,
        #    and automation_get / automation_update on hh-lamp answer not_found!
        for tok in (admin_no_home["access_token"], cfg_full["access_token"]):
            listed = (await self._call_tool(tok, "automations_list"))["structuredContent"]
            self.assertEqual([a["id"] for a in listed["automations"]], ["plain-lamp"])
            self.assertEqual(listed["not_listed"], 0)
            got = await self._call_tool(tok, "automation_get", {"id": "hh-lamp"})
            self.assertEqual(got["structuredContent"]["error"]["code"], "not_found")
            upd_hidden = await self._call_tool(
                tok,
                "automation_update",
                {"id": "hh-lamp", "expected_version": "any", "patch": {"enabled": False}},
            )
            self.assertEqual(upd_hidden["structuredContent"]["error"]["code"], "not_found")

        # 2) Turning plain-lamp into a household rule:
        #    - without hestia.home.read -> insufficient_scope (naming hestia.home.read)
        #    - with hestia.home.read but user lacks alarm.view -> forbidden
        plain_ver = (await self._call_tool(admin_no_home["access_token"], "automation_get", {"id": "plain-lamp"}))[
            "structuredContent"
        ]["version"]
        no_scope_res = await self._call_tool(
            admin_no_home["access_token"],
            "automation_update",
            {
                "id": "plain-lamp",
                "expected_version": plain_ver,
                "patch": {"conditions": [{"type": "household", "state": "empty"}]},
            },
        )
        self.assertEqual(no_scope_res["structuredContent"]["error"]["code"], "insufficient_scope")
        self.assertIn("hestia.home.read", no_scope_res["_meta"]["mcp/www_authenticate"][0])

        forb_res = await self._call_tool(
            cfg_full["access_token"],
            "automation_update",
            {
                "id": "plain-lamp",
                "expected_version": plain_ver,
                "patch": {"trigger": {"type": "household", "state": "empty"}},
            },
        )
        self.assertEqual(forb_res["structuredContent"]["error"]["code"], "forbidden")

        # 3) With BOTH hestia.home.read AND alarm.view (admin_full), reading and editing household triggers
        #    (including state='any' + time_window, and rejecting 'any' without time_window) works end-to-end!
        listed_admin = (await self._call_tool(admin_full["access_token"], "automations_list"))["structuredContent"]
        self.assertEqual([a["id"] for a in listed_admin["automations"]], ["hh-lamp", "plain-lamp"])

        hh_doc = (await self._call_tool(admin_full["access_token"], "automation_get", {"id": "hh-lamp"}))[
            "structuredContent"
        ]
        bad_any = await self._call_tool(
            admin_full["access_token"],
            "automation_update",
            {
                "id": "hh-lamp",
                "expected_version": hh_doc["version"],
                "patch": {"trigger": {"type": "household", "state": "any"}, "conditions": []},
            },
        )
        self.assertEqual(bad_any["structuredContent"]["error"]["code"], "invalid_arguments")
        self.assertEqual(bad_any["structuredContent"]["error"]["field"], "trigger.state")

        updated = await self._call_tool(
            admin_full["access_token"],
            "automation_update",
            {
                "id": "hh-lamp",
                "expected_version": hh_doc["version"],
                "patch": {
                    "trigger": {"type": "household", "state": "any"},
                    "conditions": [NIGHT_WINDOW, {"type": "household", "state": "empty"}],
                    "actions": [LAMP_OFF],
                },
            },
        )
        self.assertFalse(updated["isError"])
        self.assertEqual(
            updated["structuredContent"]["automation"]["trigger"],
            {"type": "household", "state": "any"},
        )

        # Verify the saved MCP audit row is marked household=1 so non-alarm.view users never see it.
        rows = store_sql.recent_audit(self.engine)
        mcp_set = next(r for r in rows if r["action"] == "automation_set" and r["target"] == "hh-lamp")
        self.assertTrue(is_household_audit(mcp_set))
        self.assertTrue(is_household_audit(mcp_automations.without_values(mcp_set)))

        # 4) Mid-flight revocation of alarm.view during _verify_alarm_allows is caught by the second _authorize check.
        hh_ver2 = updated["structuredContent"]["version"]
        calls = 0
        orig_auth = mcp_automations._authorize

        def revoke_on_second_check(access, perm, scope):
            nonlocal calls
            calls += 1
            if calls == 2:
                return False
            return orig_auth(access, perm, scope)

        with mock.patch("hestia.mcp_automations._authorize", side_effect=revoke_on_second_check):
            revoked_mid = await self._call_tool(
                admin_full["access_token"],
                "automation_update",
                {"id": "hh-lamp", "expected_version": hh_ver2, "patch": {"actions": [LAMP_ON]}},
            )
        self.assertEqual(revoked_mid["structuredContent"]["error"]["code"], "forbidden")

        # And revocation right before SQLite check(session) runs also aborts cleanly with forbidden,
        # and losing ioc.configure itself also raises 403 inside _verify.
        orig_verify = mcp_automations._verify

        def drop_in_session_then_real_verify(session, access, perm, scope, *, require_household=False):
            if require_household:
                session.execute(
                    db.PermissionGrant.__table__.delete().where(
                        db.PermissionGrant.username == "admin",
                        db.PermissionGrant.permission_id.in_(("alarm.view", "alarm.control")),
                    )
                )
            return orig_verify(session, access, perm, scope, require_household=require_household)

        with mock.patch("hestia.mcp_automations._verify", side_effect=drop_in_session_then_real_verify):
            revoked_tx = await self._call_tool(
                admin_full["access_token"],
                "automation_update",
                {"id": "hh-lamp", "expected_version": hh_ver2, "patch": {"actions": [LAMP_ON]}},
            )
        self.assertEqual(revoked_tx["structuredContent"]["error"]["code"], "forbidden")

        with self.sessions.begin() as session:
            session.execute(
                db.PermissionGrant.__table__.delete().where(
                    db.PermissionGrant.username == "configurer",
                    db.PermissionGrant.permission_id == "ioc.configure",
                )
            )
        lost_cfg = await self._call_tool(cfg_full["access_token"], "automations_list")
        self.assertEqual(lost_cfg["structuredContent"]["error"]["code"], "forbidden")


if __name__ == "__main__":
    unittest.main()
