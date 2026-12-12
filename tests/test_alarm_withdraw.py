"""A phone gives up only its own presence reporting: DELETE /api/alarm/presence (#483)."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from sqlalchemy.exc import OperationalError

from hestia import alarm, api_contract, db, store_sql, web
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
    _replaced = test_alarm_api.AlarmApiTests._replaced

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

    async def test_alarm_push_ends_even_for_a_phone_replaced_under_0_99(self):
        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                device = self._hdt1()
                if replaced:
                    self._replaced(device)
                self.assertTrue(self._store().identify(device["token"], slide=False)["alarm_push"])
                self.assertEqual((await self._ok(device))["withdrawn"], not replaced)
                self.assertFalse(self._store().identify(device["token"], slide=False)["alarm_push"])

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

        def disable():
            with self.sessions.begin() as session:
                session.get(db.User, "admin").disabled = True

        device = self._hdt1()
        await self._assert_refused(await self._withdraw_after(device, disable), 401, "device_token_invalid")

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
        self.assertTrue(engine.status()["effective_armed"])


if __name__ == "__main__":
    unittest.main()
