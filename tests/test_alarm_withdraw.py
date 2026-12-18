"""A phone gives up only its own presence reporting: DELETE /api/alarm/presence (#483)."""
from __future__ import annotations

import json
import time
import unittest
from unittest import mock

from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from hestia import alarm, alarm_push, api_contract, db, store_sql, web
from hestia.budget import device_token
from tests import test_alarm_api

NEW = {"X-Hestia-Contract-Version": api_contract.PRESENCE_WITHDRAW_VERSION_LABEL}
OLD = {"X-Hestia-Contract-Version": api_contract.SEVERAL_REPORTERS_VERSION_LABEL}


class WithdrawTests(unittest.IsolatedAsyncioTestCase):
    # Reuse the alarm API fixture without importing the TestCase (unittest would run it twice).
    asyncSetUp = test_alarm_api.AlarmApiTests.asyncSetUp
    headers = test_alarm_api.AlarmApiTests.headers
    _device = test_alarm_api.AlarmApiTests._device
    _hdt1 = test_alarm_api.AlarmApiTests._hdt1
    _auth_device = test_alarm_api.AlarmApiTests._auth_device

    def _scope(self, device, *permissions):
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, device["token_id"]).issued_permissions = json.dumps(
                sorted(permissions))

    def _row(self, device):
        with self.sessions() as session:
            token = session.get(db.BudgetReceiptDeviceToken, device["token_id"])
            return (json.loads(token.issued_permissions), token.revoked_at is not None,
                    session.get(db.AlarmPresence, device["token_id"]) is not None)

    def _store(self):
        return device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=test_alarm_api.SECRET)

    def _rotate(self, device):
        return self._store().exchange("admin", "Vesta", device["token"], generation=0, presence_opt_in=True)

    def _audits(self):
        return [(row["actor"], row["target"], row["detail"]) for row in store_sql.recent_audit(self.engine_db)
                if row["action"] == "alarm_device_unenrolled"]

    async def _withdraw(self, device, extra=NEW):
        return await self.client.delete(alarm.PATH_PRESENCE, headers={**self._auth_device(device), **extra})

    async def _ok(self, device):
        response = await self._withdraw(device)
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        api_contract.AlarmPresenceWithdrawal.model_validate(body)
        return body

    async def _assert_refused(self, response, status, code):
        self.assertEqual((response.status, (await response.json())["error"]), (status, code))

    async def _report(self, device, state="home"):
        return await self.client.post(alarm.PATH_PRESENCE, json={"state": state}, headers=self._auth_device(device))

    async def test_a_phone_with_a_budget_scope_keeps_its_token(self):
        device = self._hdt1()
        left = sorted(set(device["issued_permissions"]) - {alarm.PERMISSION_REPORT})
        self.assertIn("budget.view", left)
        self.assertEqual((await self._report(device)).status, 200)
        self.assertEqual(await self._ok(device), {
            "ok": True, "withdrawn": True, "token_revoked": False, "issued_permissions": left})
        self.assertEqual(self._row(device), (left, False, False))
        self.assertEqual(self.rt.alarm_engine.status()["members"], [])
        self.assertEqual((await self._report(device)).status, 403)
        # A repeat, after a lost reply, changes nothing and is not audited again.
        self.assertEqual(await self._ok(device), {
            "ok": True, "withdrawn": False, "token_revoked": False, "issued_permissions": left})
        self.assertEqual(self._audits(), [("admin", device["token_id"], "admin")])

    async def test_a_presence_only_token_is_revoked(self):
        device = self._hdt1()
        self._scope(device, alarm.PERMISSION_REPORT)
        self.assertEqual(await self._ok(device), {
            "ok": True, "withdrawn": True, "token_revoked": True, "issued_permissions": []})
        self.assertEqual(self._row(device)[1:], (True, False))
        await self._assert_refused(await self._withdraw(device), 401, "device_token_revoked")
        self.assertEqual(self._audits(), [("admin", device["token_id"], "admin")])

    async def test_alarm_push_registrations_stay(self):
        for number, scope in enumerate((("budget.view", alarm.PERMISSION_REPORT), (alarm.PERMISSION_REPORT,)), 1):
            with self.subTest(scope=scope):
                device = self._hdt1()
                self._scope(device, *scope)
                with self.sessions.begin() as session:
                    session.add(db.PushToken(
                        username="admin", platform="ios", provider="apns", env="sandbox", token=str(number) * 64,
                        device_install_id=device["token_id"], last_seen_at=1.0))
                self.assertEqual((await self._ok(device))["token_revoked"], len(scope) == 1)
                self.assertIn(str(number) * 64, [row.token for row in alarm_push._destinations(("apns",))])

    async def test_lost_grants_never_refuse_the_phone(self):
        for scope, revoked, left in (
            ((alarm.PERMISSION_REPORT,), True, []),
            ((alarm.PERMISSION_REPORT, "budget.view"), False, ["budget.view"]),
        ):
            with self.subTest(scope=scope):
                device = self._hdt1()
                self._scope(device, *scope)
                with self.sessions.begin() as session:
                    session.query(db.PermissionGrant).filter_by(
                        username="admin", permission_id=alarm.PERMISSION_REPORT).delete()
                body = await self._ok(device)
                self.assertEqual((body["withdrawn"], body["token_revoked"], body["issued_permissions"]),
                                 (True, revoked, left))
                with self.sessions.begin() as session:
                    session.add(db.PermissionGrant(username="admin", permission_id=alarm.PERMISSION_REPORT))

    async def test_lost_budget_grants_are_not_listed(self):
        device = self._hdt1()
        self._scope(device, alarm.PERMISSION_REPORT, "budget.view", "budget.receipts.view")
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter(  # every grant that implies receipts access
                db.PermissionGrant.username == "admin", db.PermissionGrant.target_owner == "admin",
                db.PermissionGrant.permission_id != "budget.view").delete()
        self.assertEqual((await self._ok(device))["issued_permissions"], ["budget.view"])
        self.assertEqual(self._row(device), (["budget.view"], False, False))

    async def test_only_the_calling_phone_leaves_and_its_lease_is_not_renewed(self):
        first, second = self._hdt1(), self._hdt1()
        with self.sessions() as session:
            lease = session.get(db.BudgetReceiptDeviceToken, first["token_id"]).expires_at
        with mock.patch.object(web, "_now", return_value=web._now() + device_token.SLIDE_WRITE_INTERVAL + 1):
            await self._ok(first)
        with self.sessions() as session:
            row = session.get(db.BudgetReceiptDeviceToken, first["token_id"])
            self.assertEqual((row.expires_at, row.last_used_at), (lease, None))
        self.assertTrue(self._row(second)[2])
        self.assertEqual((await self._report(second)).status, 200)

    async def test_callers_without_a_modern_token_or_version_are_refused(self):
        legacy = self._device()
        await self._assert_refused(await self._withdraw(legacy), 403, "budget_forbidden")
        device = self._hdt1()
        before = self._row(device)
        for extra in ({}, OLD, {"X-Hestia-Contract-Version": "nope"}):
            with self.subTest(extra=extra):
                await self._assert_refused(await self._withdraw(device, extra), 400, "contract_version_invalid")
        session_call = await self.client.delete(alarm.PATH_PRESENCE, headers={**self.headers("admin"), **NEW})
        await self._assert_refused(session_call, 401, "auth_unauthenticated")
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(
                username="viewer", permission_id=alarm.PERMISSION_REPORT).delete()
        ungranted = await self.client.delete(alarm.PATH_PRESENCE, headers={**self.headers("viewer"), **NEW})
        await self._assert_refused(ungranted, 401, "auth_unauthenticated")
        with mock.patch.object(alarm, "take_quota", return_value=7):
            limited = await self._withdraw(device)
            await self._assert_refused(limited, 429, "alarm_rate_limited")
            self.assertEqual(limited.headers["Retry-After"], "7")
        with mock.patch.object(self.rt.alarm_engine, "withdraw_presence",
                               side_effect=OperationalError("synthetic", {}, Exception("locked"))):
            await self._assert_refused(await self._withdraw(device), 503, "alarm_unavailable")
        self.assertEqual(self._row(device), before)

    async def _withdraw_after(self, device, change):
        """Withdraw with ``change`` committed after ingress accepted the token."""
        engine = self.rt.alarm_engine
        withdraw = engine.withdraw_presence

        def changed(*args):
            change()
            return withdraw(*args)

        with mock.patch.object(engine, "withdraw_presence", side_effect=changed):
            return await self._withdraw(device)

    async def test_a_rotation_that_wins_the_race_is_not_undone(self):
        device = self._hdt1()
        rotated = {}
        refused = await self._withdraw_after(device, lambda: rotated.update(self._rotate(device)))
        await self._assert_refused(refused, 401, "device_token_invalid")
        self.assertTrue(self._row(device)[2])
        # The phone calls again with the token the rotation gave it.
        self.assertTrue((await self._ok(rotated))["withdrawn"])
        self.assertFalse(self._row(device)[2])

    async def test_a_rotation_that_loses_the_race_cannot_enrol_the_phone_again(self):
        device = self._hdt1()
        await self._ok(device)
        self.assertNotIn(alarm.PERMISSION_REPORT, self._rotate(device)["issued_permissions"])
        self.assertFalse(self._row(device)[2])
        last = self._hdt1()
        self._scope(last, alarm.PERMISSION_REPORT)
        await self._ok(last)
        with self.assertRaises(device_token.DeviceTokenError) as caught:
            self._rotate(last)
        self.assertEqual(caught.exception.code, "device_token_prior_invalid")
        self.assertEqual(self._row(last)[1:], (True, False))

    async def test_a_report_in_flight_cannot_enrol_the_phone_again(self):
        engine = self.rt.alarm_engine
        report = engine.report_presence
        for scope in (("budget.view", alarm.PERMISSION_REPORT), (alarm.PERMISSION_REPORT,)):
            with self.subTest(scope=scope):
                device = self._hdt1()
                self._scope(device, *scope)

                def withdraw_then_report(*args, device=device):
                    engine.withdraw_presence(device["token_id"], "admin")
                    return report(*args)

                with mock.patch.object(engine, "report_presence", side_effect=withdraw_then_report):
                    await self._assert_refused(await self._report(device), 403, "alarm_device_forbidden")
                self.assertFalse(self._row(device)[2])

    async def test_changes_after_ingress_are_seen_under_the_lock(self):
        device = self._hdt1()

        def revoke():
            with self.sessions.begin() as session:
                session.get(db.BudgetReceiptDeviceToken, device["token_id"]).revoked_at = web._now()

        await self._assert_refused(await self._withdraw_after(device, revoke), 401, "device_token_revoked")

        def expire():
            with self.sessions.begin() as session:
                session.get(db.BudgetReceiptDeviceToken, device["token_id"]).expires_at = 1.0

        device = self._hdt1()
        await self._assert_refused(await self._withdraw_after(device, expire), 401, "device_token_expired")

        def disable():
            with self.sessions.begin() as session:
                session.get(db.User, "admin").disabled = True

        device = self._hdt1()
        await self._assert_refused(await self._withdraw_after(device, disable), 401, "device_token_invalid")

    async def test_a_held_write_lock_is_refused_at_once(self):
        device = self._hdt1()
        with self.sessions() as writer:
            writer.execute(text("BEGIN IMMEDIATE"))
            started = time.monotonic()
            busy = await self._withdraw(device)
            self.assertLess(time.monotonic() - started, 2.5)  # the usual wait is 5 s
            await self._assert_refused(busy, 503, "alarm_unavailable")
            with self.sessions() as session:  # its connection goes back to the pool with the usual wait
                with self.assertRaises(OperationalError):
                    alarm._begin_immediate_or_fail(session)
                self.assertEqual(session.scalar(text("PRAGMA busy_timeout")), 5000)
            writer.rollback()
        self.assertTrue(self._row(device)[2])
        self.assertTrue((await self._ok(device))["withdrawn"])

    async def test_the_quorum_is_settled_once(self):
        engine = self.rt.alarm_engine
        for scope in (("budget.view", alarm.PERMISSION_REPORT), (alarm.PERMISSION_REPORT,)):
            with self.subTest(scope=scope):
                device = self._hdt1()
                self._scope(device, *scope)
                with mock.patch.object(engine, "_settle", wraps=engine._settle) as settle:
                    await self._ok(device)
                settle.assert_called_once()

    def _pending(self, event_id):
        with self.sessions.begin() as session:
            session.add(alarm.AlarmEventRow(id=event_id, node=18, kind="door", occurred_at=web._now(),
                                            state=alarm.EVENT_PENDING, fire_at=web._now() + 600))

    def _event_state(self, event_id):
        with self.sessions() as session:
            return session.get(alarm.AlarmEventRow, event_id).state

    async def test_leaving_cancels_a_pending_alarm_but_a_repeat_touches_nothing(self):
        device = self._hdt1()
        self.assertTrue((await (await self._report(device, "away")).json())["effective_armed"])
        self._pending("first")
        await self._ok(device)  # nobody is left to report, so Auto mode is no longer armed
        self.assertEqual(self._event_state("first"), alarm.EVENT_CANCELLED)
        self._pending("second")
        self.assertFalse((await self._ok(device))["withdrawn"])
        self.assertEqual(self._event_state("second"), alarm.EVENT_PENDING)

    async def test_the_alarm_is_evaluated_again(self):
        engine = self.rt.alarm_engine
        home, away = self._hdt1(), self._hdt1()
        with self.sessions.begin() as session:  # the second phone is another person's
            session.get(db.BudgetReceiptDeviceToken, away["token_id"]).actor = "operator"
            session.get(db.AlarmPresence, away["token_id"]).username = "operator"
        self.assertEqual((await self._report(home)).status, 200)
        engine.report_presence(away["token_id"], "operator", "away")
        self.assertFalse(engine.status()["effective_armed"])
        body = await self._ok(home)
        self.assertNotIn("effective_armed", body)
        status = engine.status()  # the person at home is no longer counted, so Auto waits for them (#525)
        self.assertEqual((status["effective_armed"], status["auto_idle_reason"]), (False, "member_not_counted"))


if __name__ == "__main__":
    unittest.main()
