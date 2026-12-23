"""A phone that pairs again by itself, with the last token it had: ended, withdrawn or revoked (#606)."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from sqlalchemy import select

from hestia import alarm, api_contract, db, store_sql, web
from hestia.budget import device_token
from tests import test_alarm_api

NEW = api_contract.PHONE_RENEWAL_VERSION_LABEL
OLD = "0.114.0"
PRESENCE = alarm.PERMISSION_REPORT


class PhoneRenewalTests(unittest.IsolatedAsyncioTestCase):
    # Reuse the alarm API fixture without importing the TestCase (unittest would run it twice).
    headers = test_alarm_api.AlarmApiTests.headers

    async def asyncSetUp(self):
        await test_alarm_api.AlarmApiTests.asyncSetUp(self)
        with self.sessions.begin() as session:
            session.add(db.User(username="other", password_hash="unused", role="admin", disabled=False))
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.activate_sessions_v2(path=self.path)

    def change(self, device, **values):
        with self.sessions.begin() as session:
            row = session.get(db.BudgetReceiptDeviceToken, device["token_id"])
            for name, value in values.items():
                setattr(row, name, value)

    def end(self, device, *, last_day=False):
        moment = web._now() - 1
        self.change(device, expires_at=moment, **({"hard_expires_at": moment} if last_day else {}))

    def presence_only(self, device):
        self.change(device, issued_permissions=json.dumps([PRESENCE]))

    def stored(self, device):
        with self.sessions() as session:
            row = session.get(db.BudgetReceiptDeviceToken, device["token_id"])
            return row.token_hmac, row.issued_permissions, row.expires_at, row.revoked_at

    def counted(self):
        return [device["device_id"] for device in self.rt.alarm_engine.list_devices()["devices"]]

    def journal(self):
        with self.sessions() as session:
            return [(row.actor, row.action, row.target)
                    for row in session.scalars(select(db.Audit).order_by(db.Audit.id))]

    async def pair(self, prior=None, *, user="admin", version=NEW, **request):
        body = {"device_name": "Phone", "presence_opt_in": True, **request}
        if prior is not None:
            body["prior_token"] = prior
        response = await self.client.post(device_token.EXCHANGE_PATH, json=body, headers={
            **self.headers(user), "X-Hestia-Contract-Version": version})
        return response.status, await response.json()

    async def paired(self, prior=None, **request):
        status, body = await self.pair(prior, **request)
        self.assertEqual(status, 200, body)
        return body

    async def assert_refused(self, status, code, prior, **request):
        self.assertEqual(await self.pair(prior, **request), (status, {"error": {"code": code}}))

    async def test_an_ended_phone_takes_its_own_place_again(self):
        phone = await self.paired()
        reported = await self.client.post(alarm.PATH_PRESENCE, json={"state": "away"}, headers={
            "Authorization": "Bearer " + phone["token"]})
        self.assertEqual(reported.status, 200)
        self.end(phone)
        before = self.stored(phone)
        await self.assert_refused(409, "device_token_prior_invalid", phone["token"], version=OLD)
        self.assertEqual((self.stored(phone), self.counted()), (before, [phone["token_id"]]))
        self.rt.alarm_engine.set_mode(alarm.MODE_AUTO, "admin")
        seen = len(self.journal())
        fresh = await self.paired(phone["token"])
        self.assertNotIn(fresh["token_id"], (None, phone["token_id"]))
        self.assertEqual(fresh["issued_permissions"], phone["issued_permissions"])
        self.assertIn(PRESENCE, fresh["issued_permissions"])
        # The person is counted once, by the new token, and unknown until it reports.
        self.assertEqual(self.counted(), [fresh["token_id"]])
        self.assertEqual(self.rt.alarm_engine.status()["members"], [{"username": "admin", "presence": "unknown"}])
        # Nobody is told: the journal only says that the ended token has left.
        self.assertEqual(self.journal()[seen:], [("system", alarm.AUDIT_DEVICE_UNENROLLED, phone["token_id"])])
        self.assertEqual(self.rt.alarm_engine.credential_warnings(), [])
        # Only the reporting has moved to the new token.
        left = json.dumps([name for name in json.loads(before[1]) if name != PRESENCE])
        self.assertEqual(self.stored(phone), (before[0], left, *before[2:]))

    async def test_it_does_not_matter_how_the_token_ended(self):
        for label, last_day in (("not used for 90 days", False), ("180 days old", True)):
            with self.subTest(label):
                phone = await self.paired()
                self.end(phone, last_day=last_day)
                fresh = await self.paired(phone["token"])
                self.assertEqual(fresh["issued_permissions"], phone["issued_permissions"])
                self.assertEqual(self.counted(), [fresh["token_id"]])
                self.rt.alarm_engine.remove_device(fresh["token_id"], "admin")

    async def test_a_phone_comes_back_next_to_another_one(self):
        # The live phone of the same person has taken the ended one off the alarm. Nobody has removed it.
        phone, second = await self.paired(), await self.paired()
        reported = await self.client.post(alarm.PATH_PRESENCE, json={"state": "home"}, headers={
            "Authorization": "Bearer " + second["token"]})
        self.assertEqual(reported.status, 200)
        self.end(phone)
        with self.sessions.begin() as session:
            self.rt.alarm_engine.occupancy(session)
        self.assertEqual(self.counted(), [second["token_id"]])
        fresh = await self.paired(phone["token"])
        self.assertIn(PRESENCE, fresh["issued_permissions"])
        self.assertCountEqual(self.counted(), [second["token_id"], fresh["token_id"]])

    async def test_a_member_of_a_shared_budget_renews_as_well(self):
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="operator", permission_id="budget.view", target_owner="admin"))
        phone = await self.paired(user="operator")
        self.assertEqual((phone["actor"], phone["owner"]), ("operator", "admin"))
        self.end(phone)
        fresh = await self.paired(phone["token"], user="operator")
        self.assertEqual({name: fresh[name] for name in ("actor", "owner", "issued_permissions")},
                         {name: phone[name] for name in ("actor", "owner", "issued_permissions")})
        self.assertIn(PRESENCE, fresh["issued_permissions"])
        self.rt.alarm_engine.remove_device(fresh["token_id"], "admin")
        self.end(fresh)
        self.assertEqual((await self.paired(fresh["token"], user="operator"))["issued_permissions"], ["budget.view"])

    async def test_a_renewal_without_presence_ends_the_reporting(self):
        phone = await self.paired()
        self.end(phone)
        seen = len(self.journal())
        self.assertNotIn(PRESENCE, (await self.paired(phone["token"], presence_opt_in=False))["issued_permissions"])
        self.assertEqual(self.counted(), [])
        self.assertEqual(self.journal()[seen], ("admin", alarm.AUDIT_DEVICE_UNENROLLED, phone["token_id"]))
        # The ended token can't turn it on again later.
        self.assertNotIn(PRESENCE, (await self.paired(phone["token"]))["issued_permissions"])
        self.assertEqual(self.counted(), [])

    async def test_a_token_from_before_presence_never_brings_it(self):
        old = test_alarm_api.AlarmApiTests._device(self)
        unscoped = await self.paired(presence_opt_in=False)
        self.change(unscoped, issued_permissions=None)
        for label, device in (("a token of the first kind", old), ("no stored permissions", unscoped)):
            with self.subTest(label):
                self.end(device)
                before = self.stored(device)
                fresh = await self.paired(device["token"])
                self.assertIn("budget.view", fresh["issued_permissions"])
                self.assertNotIn(PRESENCE, fresh["issued_permissions"])
                self.assertEqual((self.stored(device), self.counted()), (before, []))

    async def test_the_features_say_that_the_server_can_do_it(self):
        async def feature(version):
            response = await self.client.get("/api/auth/features", headers={"X-Hestia-Contract-Version": version})
            payload = await response.json()
            api_contract.AuthFeatures.model_validate(payload)
            return payload.get("device_token_renewal")

        self.assertEqual((await feature(OLD), await feature(NEW)), (None, True))
        with mock.patch.dict("os.environ", {device_token.FLAG: "0"}):
            self.assertIs(await feature(NEW), False)

    async def test_after_a_lost_answer_the_phone_stays_out(self):
        for only, removed in ((False, True), (False, False), (True, True), (True, False)):
            with self.subTest(presence_only=only, removed=removed):
                phone = await self.paired()
                if only:
                    self.presence_only(phone)
                self.end(phone)
                lost = await self.paired(phone["token"])
                self.assertIn(PRESENCE, lost["issued_permissions"])
                if removed:
                    self.rt.alarm_engine.remove_device(lost["token_id"], "admin")
                # The phone never got that token, so it asks with the ended one again.
                again = await self.paired(phone["token"])
                self.assertIn("budget.view", again["issued_permissions"])
                self.assertNotIn(PRESENCE, again["issued_permissions"])
                self.assertEqual(self.counted(), [] if removed else [lost["token_id"]])
                for device in (lost, again):
                    self.change(device, revoked_at=web._now())

    async def test_a_phone_that_left_the_alarm_does_not_come_back_by_itself(self):
        engine = self.rt.alarm_engine

        def removed(phone):
            engine.remove_device(phone["token_id"], "admin")

        def removed_after_the_end(phone):
            self.end(phone)
            engine.remove_device(phone["token_id"], "admin")

        def withdrawn(phone):
            engine.withdraw_presence(phone["token_id"], "admin")

        def new_password(_phone):
            self.assertTrue(store_sql.set_user_password("admin", "changed", path=self.path))

        def disabled_for_a_while(_phone):
            for disabled in (True, False):
                self.assertEqual(store_sql.set_user_disabled("admin", disabled, path=self.path), "ok")

        def another_role_for_a_while(_phone):
            for role in ("viewer", "admin"):
                self.assertEqual(store_sql.set_user_role("admin", role, path=self.path), "ok")

        for leave in (removed, removed_after_the_end, withdrawn, new_password, disabled_for_a_while,
                      another_role_for_a_while):
            for only in (False, True):
                with self.subTest(leave.__name__, presence_only=only):
                    phone = await self.paired()
                    if only:
                        self.presence_only(phone)
                    leave(phone)
                    self.end(phone)
                    self.assertEqual(self.counted(), [])
                    fresh = await self.paired(phone["token"])
                    self.assertIn("budget.view", fresh["issued_permissions"])
                    self.assertNotIn(PRESENCE, fresh["issued_permissions"])
                    self.assertEqual(self.counted(), [])
                    # The person turns it on again.
                    chosen = await self.paired()
                    self.assertIn(PRESENCE, chosen["issued_permissions"])
                    self.assertEqual(self.counted(), [chosen["token_id"]])
                    engine.remove_device(chosen["token_id"], "admin")
                    for device in (fresh, chosen):
                        self.change(device, revoked_at=web._now())

    async def test_nothing_is_left_for_a_removed_phone_that_only_reported_presence(self):
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(username="admin", target_owner="admin").delete()
        phone = await self.paired()
        self.assertEqual(phone["issued_permissions"], [PRESENCE])
        self.end(phone)
        phone = await self.paired(phone["token"])
        self.assertEqual(phone["issued_permissions"], [PRESENCE])
        self.rt.alarm_engine.remove_device(phone["token_id"], "admin")
        await self.assert_refused(403, "budget_forbidden", phone["token"])

    async def test_a_live_token_is_rotated_as_before(self):
        phone = await self.paired()
        rotated = await self.paired(phone["token"])
        self.assertEqual((rotated["token_id"], rotated["issued_permissions"]),
                         (phone["token_id"], phone["issued_permissions"]))
        self.assertEqual(self.counted(), [phone["token_id"]])
        # The rotation replaced the token, so the one before is unknown now, also once the phone has ended.
        await self.assert_refused(409, "device_token_prior_invalid", phone["token"])
        self.rt.alarm_engine.remove_device(phone["token_id"], "admin")
        self.assertNotIn(PRESENCE, (await self.paired(rotated["token"]))["issued_permissions"])

    async def test_a_token_that_is_not_this_phones_is_refused_in_every_state(self):
        phone, other, elsewhere = await self.paired(), await self.paired(user="other"), await self.paired()
        guest = await self.paired(user="other")
        self.change(elsewhere, owner="other")
        self.change(guest, owner="admin")
        for state in ({}, {"expires_at": 1.0}, {"revoked_at": 1.0}):
            for label, device in (("another person and budget", other), ("another budget", elsewhere),
                                  ("another person on this budget", guest)):
                with self.subTest(label, **state):
                    self.change(device, **state)
                    await self.assert_refused(409, "device_token_prior_invalid", device["token"])
        for unknown in (phone["token"] + "A", phone["token"][:-1] + "!", "synthetic"):
            with self.subTest(unknown=unknown[-1]):
                await self.assert_refused(409, "device_token_prior_invalid", unknown)
