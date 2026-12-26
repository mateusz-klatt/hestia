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
RETRY = api_contract.PHONE_RENEWAL_RETRY_VERSION_LABEL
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


class PhoneRenewalRetryTests(unittest.IsolatedAsyncioTestCase):
    headers = test_alarm_api.AlarmApiTests.headers
    asyncSetUp = PhoneRenewalTests.asyncSetUp
    change = PhoneRenewalTests.change
    end = PhoneRenewalTests.end
    presence_only = PhoneRenewalTests.presence_only
    counted = PhoneRenewalTests.counted
    journal = PhoneRenewalTests.journal
    paired = PhoneRenewalTests.paired
    assert_refused = PhoneRenewalTests.assert_refused

    async def pair(self, prior=None, *, user="admin", version=RETRY, **request):
        body = {"device_name": "Phone", "presence_opt_in": True, **request}
        if prior is not None:
            body["prior_token"] = prior
        response = await self.client.post(device_token.EXCHANGE_PATH, json=body, headers={
            **self.headers(user), "X-Hestia-Contract-Version": version})
        return response.status, await response.json()

    def renewed_to(self, device):
        with self.sessions() as session:
            return session.get(db.BudgetReceiptDeviceToken, device["token_id"]).renewed_to_id

    def revoked_at(self, device):
        with self.sessions() as session:
            return session.get(db.BudgetReceiptDeviceToken, device["token_id"]).revoked_at

    def drop_budget_grants(self, username="admin"):
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(username=username, target_owner=username).delete()

    async def test_features_advertise_retry_only_from_0_126_0(self):
        async def feature(version):
            response = await self.client.get("/api/auth/features", headers={"X-Hestia-Contract-Version": version})
            payload = await response.json()
            api_contract.AuthFeatures.model_validate(payload)
            return payload.get("device_token_renewal_retry")

        self.assertEqual((await feature(NEW), await feature(RETRY)), (None, True))
        with mock.patch.dict("os.environ", {device_token.FLAG: "0"}):
            self.assertIs(await feature(RETRY), False)

    async def test_lost_renewal_answer_retry_rotates_unused_successor(self):
        for only in (False, True):
            with self.subTest(presence_only=only):
                phone = await self.paired()
                if only:
                    self.presence_only(phone)
                self.end(phone)
                lost = await self.paired(phone["token"])
                self.assertEqual(self.renewed_to(phone), lost["token_id"])
                self.assertIn(PRESENCE, lost["issued_permissions"])
                retried = await self.paired(phone["token"])
                self.assertEqual(retried["token_id"], lost["token_id"])
                self.assertNotEqual(retried["token"], lost["token"])
                self.assertEqual(retried["issued_permissions"], lost["issued_permissions"])
                self.assertEqual(self.counted(), [lost["token_id"]])
                # The answer nobody got is no longer valid.
                used_lost = await self.client.post(alarm.PATH_PRESENCE, json={"state": "home"}, headers={
                    "Authorization": "Bearer " + lost["token"]})
                self.assertEqual(used_lost.status, 401)
                # Losing the retry answer too still rotates the same successor.
                third = await self.paired(phone["token"])
                self.assertEqual(third["token_id"], lost["token_id"])
                self.assertNotEqual(third["token"], retried["token"])
                self.assertEqual(self.counted(), [lost["token_id"]])
                self.rt.alarm_engine.remove_device(third["token_id"], "admin")
                self.change(third, revoked_at=web._now())

    async def test_retry_succeeds_when_all_device_slots_are_full(self):
        phone = await self.paired()
        self.end(phone)
        lost = await self.paired(phone["token"])
        siblings = [await self.paired() for _ in range(device_token.MAX_ACTIVE_TOKENS - 1)]
        retried = await self.paired(phone["token"])
        self.assertEqual(retried["token_id"], lost["token_id"])
        self.assertIn(PRESENCE, retried["issued_permissions"])
        self.assertCountEqual(self.counted(), [lost["token_id"], *(s["token_id"] for s in siblings)])

    async def test_lost_renewal_answer_then_manager_removes_phone_stays_out(self):
        for only in (False, True):
            with self.subTest(presence_only=only):
                phone = await self.paired()
                if only:
                    self.presence_only(phone)
                self.end(phone)
                lost = await self.paired(phone["token"])
                self.rt.alarm_engine.remove_device(lost["token_id"], "admin")
                again = await self.paired(phone["token"])
                self.assertNotIn(PRESENCE, again["issued_permissions"])
                self.assertNotEqual(again["token_id"], lost["token_id"])
                self.assertEqual(self.counted(), [])
                for device in (lost, again):
                    self.change(device, revoked_at=web._now())

    async def test_retry_after_successor_cannot_be_reused_gets_no_presence(self):
        def mark_used(lost):
            return self.client.post(alarm.PATH_PRESENCE, json={"state": "home"},
                                    headers={"Authorization": "Bearer " + lost["token"]})

        def withdraw(lost):
            return self.client.delete(alarm.PATH_PRESENCE, headers={
                "Authorization": "Bearer " + lost["token"], "X-Hestia-Contract-Version": RETRY})

        def revoke(lost):
            self.change(lost, revoked_at=web._now())

        def expire(lost):
            self.end(lost)

        def replace(lost):
            self.change(lost, presence_replaced_at=web._now())

        def unenroll(lost):
            with self.sessions.begin() as session:
                alarm.drop_enrollment(session, lost["token_id"])

        def wrong_owner(lost):
            self.change(lost, owner="other")

        def wrong_actor(lost):
            self.change(lost, actor="other")

        for case in ("used", "withdraw", "revoke", "expire", "replace", "unenroll", "wrong_owner", "wrong_actor"):
            with self.subTest(case):
                phone = await self.paired()
                self.end(phone)
                lost = await self.paired(phone["token"])
                if case == "used":
                    self.assertEqual((await mark_used(lost)).status, 200)
                elif case == "withdraw":
                    self.assertEqual((await withdraw(lost)).status, 200)
                elif case == "revoke":
                    revoke(lost)
                elif case == "expire":
                    expire(lost)
                elif case == "replace":
                    replace(lost)
                elif case == "unenroll":
                    unenroll(lost)
                elif case == "wrong_owner":
                    wrong_owner(lost)
                else:
                    wrong_actor(lost)
                again = await self.paired(phone["token"])
                self.assertNotIn(PRESENCE, again["issued_permissions"])
                self.assertNotEqual(again["token_id"], lost["token_id"])
                for device in (lost, again):
                    with self.sessions.begin() as session:
                        alarm.drop_enrollment(session, device["token_id"])
                    self.change(device, revoked_at=web._now())

    async def test_direct_live_rotation_clears_renewed_to(self):
        phone = await self.paired()
        self.end(phone)
        successor = await self.paired(phone["token"])
        self.assertEqual(self.renewed_to(phone), successor["token_id"])
        rotated = await self.paired(successor["token"])
        self.assertEqual(rotated["token_id"], successor["token_id"])
        self.assertIsNone(self.renewed_to(phone))
        again = await self.paired(phone["token"])
        self.assertNotIn(PRESENCE, again["issued_permissions"])
        self.assertNotEqual(again["token_id"], successor["token_id"])

    async def test_retry_under_0_115_0_keeps_old_behavior(self):
        phone = await self.paired()
        self.end(phone)
        lost = await self.paired(phone["token"])
        again = await self.paired(phone["token"], version=NEW)
        self.assertNotEqual(again["token_id"], lost["token_id"])
        self.assertNotIn(PRESENCE, again["issued_permissions"])
        self.assertEqual(self.counted(), [lost["token_id"]])

    async def test_renewal_without_presence_opt_in_does_not_record_renewed_to(self):
        phone = await self.paired()
        self.end(phone)
        fresh = await self.paired(phone["token"], presence_opt_in=False)
        self.assertNotIn(PRESENCE, fresh["issued_permissions"])
        self.assertIsNone(self.renewed_to(phone))
        self.assertEqual(self.counted(), [])

    async def test_retry_without_presence_opt_in_ends_reporting_on_unused_successor(self):
        phone = await self.paired()
        self.end(phone)
        lost = await self.paired(phone["token"])
        seen = len(self.journal())
        opted_out = await self.paired(phone["token"], presence_opt_in=False)
        self.assertEqual(opted_out["token_id"], lost["token_id"])
        self.assertNotIn(PRESENCE, opted_out["issued_permissions"])
        self.assertIsNone(self.renewed_to(phone))
        self.assertEqual(self.counted(), [])
        self.assertEqual(self.journal()[seen], ("admin", alarm.AUDIT_DEVICE_UNENROLLED, lost["token_id"]))

    async def test_retry_when_installation_lost_presence_journals_system_unenroll(self):
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="operator", permission_id="budget.view", target_owner="admin"))
        phone = await self.paired(user="operator")
        self.end(phone)
        lost = await self.paired(phone["token"], user="operator")
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(username="operator", permission_id=PRESENCE).delete()
        seen = len(self.journal())
        retried = await self.paired(phone["token"], user="operator")
        self.assertEqual(retried["token_id"], lost["token_id"])
        self.assertEqual(retried["issued_permissions"], ["budget.view"])
        self.assertEqual(self.counted(), [])
        self.assertEqual(self.journal()[seen], ("system", alarm.AUDIT_DEVICE_UNENROLLED, lost["token_id"]))
        with self.sessions() as session:
            row = session.scalar(select(db.Audit).where(
                db.Audit.action == alarm.AUDIT_DEVICE_UNENROLLED, db.Audit.target == lost["token_id"]))
            self.assertEqual(row.result, alarm.UNENROLLED_REVOKED)

    async def test_ended_presence_only_phone_opts_out_before_403(self):
        self.drop_budget_grants()
        phone = await self.paired()
        self.assertEqual(phone["issued_permissions"], [PRESENCE])
        # A live presence-only phone keeps its enrollment (it uses DELETE /api/alarm/presence).
        await self.assert_refused(403, "budget_forbidden", phone["token"], presence_opt_in=False)
        self.assertEqual(self.counted(), [phone["token_id"]])
        self.end(phone)
        # Under 0.115.0 the old behavior stays: 403 before reading prior_token.
        await self.assert_refused(403, "budget_forbidden", phone["token"], version=NEW, presence_opt_in=False)
        self.assertEqual(self.counted(), [phone["token_id"]])
        # Under 0.126.0 a foreign token returns 403 (never 409) and leaves this phone enrolled.
        await self.assert_refused(403, "budget_forbidden", "unknown-synthetic", presence_opt_in=False)
        self.assertEqual(self.counted(), [phone["token_id"]])
        seen = len(self.journal())
        await self.assert_refused(403, "budget_forbidden", phone["token"], presence_opt_in=False)
        self.assertEqual(self.counted(), [])
        self.assertIsNotNone(self.revoked_at(phone))
        self.assertEqual(self.journal()[seen], ("admin", alarm.AUDIT_DEVICE_UNENROLLED, phone["token_id"]))
        with self.sessions() as session:
            row = session.scalar(select(db.Audit).where(
                db.Audit.action == alarm.AUDIT_DEVICE_UNENROLLED, db.Audit.target == phone["token_id"]))
            self.assertEqual(row.result, alarm.UNENROLLED_WITHDRAWN)
        # Repeating on the already-revoked token is a clean 403.
        await self.assert_refused(403, "budget_forbidden", phone["token"], presence_opt_in=False)
        # If the ended phone still had budget.view in its mask when the user lost budget grants, it is unenrolled
        # without being revoked.
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="admin", permission_id="budget.view", target_owner="admin"))
        budget_phone = await self.paired()
        self.drop_budget_grants()
        self.end(budget_phone)
        await self.assert_refused(403, "budget_forbidden", budget_phone["token"], presence_opt_in=False)
        self.assertEqual(self.counted(), [])
        self.assertIsNone(self.revoked_at(budget_phone))

    async def test_presence_only_opt_out_after_lost_renewal_handles_unused_and_used_successor(self):
        self.drop_budget_grants()
        # Unused successor: dropped and revoked before 403.
        phone = await self.paired()
        self.end(phone)
        lost = await self.paired(phone["token"])
        self.assertEqual(self.renewed_to(phone), lost["token_id"])
        await self.assert_refused(403, "budget_forbidden", phone["token"], presence_opt_in=False)
        self.assertEqual(self.counted(), [])
        self.assertIsNotNone(self.revoked_at(lost))
        self.assertIsNone(self.renewed_to(phone))
        # Used successor: left untouched and enrolled.
        second = await self.paired()
        self.end(second)
        active = await self.paired(second["token"])
        reported = await self.client.post(alarm.PATH_PRESENCE, json={"state": "home"}, headers={
            "Authorization": "Bearer " + active["token"]})
        self.assertEqual(reported.status, 200)
        await self.assert_refused(403, "budget_forbidden", second["token"], presence_opt_in=False)
        self.assertEqual(self.counted(), [active["token_id"]])
        self.assertIsNone(self.revoked_at(active))

    async def test_presence_only_retry_opt_out_after_gaining_budget_grant_drops_successor(self):
        self.drop_budget_grants()
        phone = await self.paired()
        self.end(phone)
        lost = await self.paired(phone["token"])
        self.assertEqual(lost["issued_permissions"], [PRESENCE])
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="admin", permission_id="budget.view", target_owner="admin"))
        await self.assert_refused(403, "budget_forbidden", phone["token"], presence_opt_in=False)
        self.assertEqual(self.counted(), [])
        self.assertIsNotNone(self.revoked_at(lost))
        self.assertIsNone(self.renewed_to(phone))

    async def test_presence_only_opt_out_barred_session_leaves_enrollment(self):
        self.drop_budget_grants()
        phone = await self.paired()
        self.end(phone)
        # Mark a device of admin on this ledger as owner-revoked after the session sign-in.
        self.change(phone, owner_revoked_at=web._now() + 1)
        await self.assert_refused(403, "budget_forbidden", phone["token"], presence_opt_in=False)
        self.assertEqual(self.counted(), [phone["token_id"]])
        self.assertIsNone(self.revoked_at(phone))

    async def test_retry_from_session_predating_owner_revoke_is_refused(self):
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="operator", permission_id="budget.view", target_owner="admin"))
        phone = await self.paired(user="operator")
        other = await self.paired(user="operator")
        self.end(phone)
        lost = await self.paired(phone["token"], user="operator")
        with self.sessions() as session:
            before_hmac = session.get(db.BudgetReceiptDeviceToken, lost["token_id"]).token_hmac
        # Owner revokes another phone of operator after the current session signed in.
        self.change(other, revoked_at=web._now(), owner_revoked_at=web._now() + 1)
        await self.assert_refused(401, "native_session_required", phone["token"], user="operator")
        await self.assert_refused(401, "native_session_required", phone["token"], user="operator", version=NEW)
        with self.sessions() as session:
            after_hmac = session.get(db.BudgetReceiptDeviceToken, lost["token_id"]).token_hmac
        self.assertEqual(after_hmac, before_hmac)
        self.assertEqual(self.counted(), [lost["token_id"]])


class PhoneHardLimitRenewalTests(unittest.IsolatedAsyncioTestCase):
    headers = test_alarm_api.AlarmApiTests.headers
    end = PhoneRenewalTests.end
    presence_only = PhoneRenewalTests.presence_only
    asyncSetUp = PhoneRenewalTests.asyncSetUp
    change = PhoneRenewalTests.change
    counted = PhoneRenewalTests.counted
    paired = PhoneRenewalTests.paired
    RENEW_LIMIT = api_contract.CREDENTIAL_RENEW_LIMIT_VERSION_LABEL

    async def pair(self, prior=None, *, user="admin", version=RENEW_LIMIT, **request):
        body = {"device_name": "Phone", "presence_opt_in": True, **request}
        if prior is not None:
            body["prior_token"] = prior
        response = await self.client.post(device_token.EXCHANGE_PATH, json=body, headers={
            **self.headers(user), "X-Hestia-Contract-Version": version})
        return response.status, await response.json()

    def _row(self, device):
        with self.sessions() as session:
            return session.get(db.BudgetReceiptDeviceToken, device["token_id"])

    async def test_features_advertise_hard_ttl_renewal_only_from_0_129_0(self):
        async def feature(version):
            response = await self.client.get("/api/auth/features", headers={"X-Hestia-Contract-Version": version})
            payload = await response.json()
            api_contract.AuthFeatures.model_validate(payload)
            return payload.get("device_token_hard_ttl_renewal")

        self.assertEqual((await feature(RETRY), await feature(self.RENEW_LIMIT)), (None, True))
        with mock.patch.dict("os.environ", {device_token.FLAG: "0"}):
            self.assertIs(await feature(self.RENEW_LIMIT), False)

    async def test_live_rotation_under_0_129_0_resets_hard_limit_audits_and_resets_warnings(self):
        from hestia import credential_warnings

        now = web._now()
        phone = await self.paired()
        # Advance the credential close to its 180-day limit and mark stage 21 told.
        old_hard = now + 10 * 86400
        self.change(phone, expires_at=old_hard, hard_expires_at=old_hard)
        engine = alarm.AlarmEngine(sessions=self.sessions, clock=lambda: now)
        warning, = engine.credential_warnings()
        self.assertEqual(warning.days, 21)
        warning.idle_notice_sent(warning.notice, "")
        self.assertEqual(engine.credential_warnings(), [])

        with mock.patch.object(web, "_now", return_value=now), \
                mock.patch.object(device_token, "now", return_value=now):
            rotated = await self.paired(phone["token"], version=self.RENEW_LIMIT)
        self.assertEqual(rotated["token_id"], phone["token_id"])
        self.assertEqual(self.counted(), [phone["token_id"]])
        row = self._row(rotated)
        # 180 days from renewal time, nothing of the old 10 days added.
        self.assertAlmostEqual(row.hard_expires_at, now + device_token.HARD_TTL, delta=1.0)
        self.assertAlmostEqual(row.expires_at, now + device_token.SLIDE_TTL, delta=1.0)
        # Audit row records the renewal under its own action so the inbox "new device" alert stays visible (#552).
        with self.sessions() as session:
            audit = session.query(db.BudgetAnalyticsAudit).filter_by(
                subject_id=rotated["token_id"], action=device_token.DEVICE_RENEW,
            ).one()
            self.assertEqual(json.loads(audit.before_json), {"hard_expires_at": old_hard})
            after = json.loads(audit.after_json)
            self.assertTrue(after["renewed"])
            self.assertAlmostEqual(after["hard_expires_at"], row.hard_expires_at, delta=0.01)
            self.assertAlmostEqual(after["expires_at"], row.expires_at, delta=0.01)
            from hestia.budget.analytics_views import BudgetAnalyticsViews
            inbox_entries = BudgetAnalyticsViews._inbox_device_entries(session, "admin")
            self.assertIn(rotated["token_id"], [entry["ref"]["token_id"] for entry in inbox_entries])
        # Stages told start anew once the end date moved out (#555 point 4).
        self.assertEqual(engine.credential_warnings(), [])
        with self.sessions() as session:
            meta = json.loads(session.get(db.AppMeta, credential_warnings._KEY).value)
            self.assertEqual(meta[rotated["token_id"]]["told"], [])

    async def test_a_retried_renewal_keeps_the_hard_limit_of_its_successor(self):
        phone = await self.paired()
        self.end(phone)
        lost = await self.paired(phone["token"], version=self.RENEW_LIMIT)
        hard = web._now() + 10 * 86400
        self.change(lost, expires_at=hard, hard_expires_at=hard)
        retried = await self.paired(phone["token"], version=self.RENEW_LIMIT)
        self.assertEqual(retried["token_id"], lost["token_id"])
        # The retry proves the ended token only (#736).
        self.assertEqual(self._row(retried).hard_expires_at, hard)
        rotated = await self.paired(retried["token"], version=self.RENEW_LIMIT)
        self.assertEqual(rotated["token_id"], lost["token_id"])
        self.assertAlmostEqual(self._row(rotated).hard_expires_at, web._now() + device_token.HARD_TTL, delta=2.0)

    async def test_an_owners_phone_that_only_reports_presence_is_no_new_budget_device(self):
        phone = await self.paired()
        self.presence_only(phone)
        self.end(phone)

        def alerts():
            with self.sessions() as session:
                return session.query(db.BudgetAnalyticsAudit).filter_by(action=device_token.NEW_DEVICE_LOGIN).count()

        before = alerts()
        resolved = ("admin", "admin", frozenset())
        with mock.patch.object(device_token, "_resolve_exchange_target", return_value=resolved):
            renewed = await self.paired(phone["token"])
        self.assertEqual(renewed["issued_permissions"], [PRESENCE])
        self.assertEqual(alerts(), before)

    async def test_live_rotation_under_older_contract_keeps_old_hard_limit(self):
        phone = await self.paired()
        old_hard = web._now() + 10 * 86400
        self.change(phone, expires_at=old_hard, hard_expires_at=old_hard)
        rotated = await self.paired(phone["token"], version=RETRY)
        self.assertEqual(rotated["token_id"], phone["token_id"])
        self.assertEqual(self._row(rotated).hard_expires_at, old_hard)
        with self.sessions() as session:
            self.assertEqual(session.query(db.BudgetAnalyticsAudit).filter_by(
                subject_id=rotated["token_id"], action=device_token.DEVICE_RENEW,
            ).count(), 0)

    async def test_live_token_alone_cannot_extend_hard_limit_without_session(self):
        phone = await self.paired()
        old_hard = web._now() + 10 * 86400
        self.change(phone, expires_at=old_hard, hard_expires_at=old_hard)
        response = await self.client.post(
            device_token.EXCHANGE_PATH,
            json={"device_name": "Phone", "prior_token": phone["token"], "presence_opt_in": True},
            headers={
                "Authorization": "Bearer " + phone["token"],
                "X-Hestia-Contract-Version": self.RENEW_LIMIT,
            },
        )
        # Device token bearer alone is forbidden on /api/auth/device-token.
        self.assertEqual(response.status, 403)
        self.assertEqual((await response.json())["error"]["code"], "budget_forbidden")
        # No session at all is refused with 401 native_session_required.
        no_auth = await self.client.post(
            device_token.EXCHANGE_PATH,
            json={"device_name": "Phone", "prior_token": phone["token"], "presence_opt_in": True},
            headers={"X-Hestia-Contract-Version": self.RENEW_LIMIT},
        )
        self.assertEqual(no_auth.status, 401)
        self.assertEqual((await no_auth.json())["error"]["code"], "native_session_required")
        self.assertEqual(self._row(phone).hard_expires_at, old_hard)

    async def test_removed_phone_stays_removed_when_hard_limit_renews(self):
        phone = await self.paired()
        old_hard = web._now() + 10 * 86400
        self.change(phone, expires_at=old_hard, hard_expires_at=old_hard)
        self.rt.alarm_engine.remove_device(phone["token_id"], "admin")
        rotated = await self.paired(phone["token"], version=self.RENEW_LIMIT)
        self.assertNotIn(PRESENCE, rotated["issued_permissions"])
        self.assertEqual(self.counted(), [])
        self.assertAlmostEqual(self._row(rotated).hard_expires_at, web._now() + device_token.HARD_TTL, delta=2.0)

    async def test_barred_session_rotates_live_token_without_extending_hard_limit(self):
        # Issue a native session predating an owner's revoke, and pair two live phones with it.
        now = web._now()
        old_headers = self.headers("admin")
        first = await self.paired()
        second = await self.paired()
        old_hard = now + 10 * 86400
        self.change(first, expires_at=old_hard, hard_expires_at=old_hard)
        # Owner revokes the second phone, barring the pre-revoke session from pairing or renewing hard TTL.
        with mock.patch.object(device_token, "now", return_value=now + 1):
            device_token.DeviceTokenStore(self.sessions, clock=lambda: now + 1, session_secret=test_alarm_api.SECRET)\
                .revoke("admin", second["token_id"])
        response = await self.client.post(
            device_token.EXCHANGE_PATH,
            json={"device_name": "Phone", "prior_token": first["token"], "presence_opt_in": True},
            headers={**old_headers, "X-Hestia-Contract-Version": self.RENEW_LIMIT},
        )
        self.assertEqual(response.status, 200, await response.text())
        rotated = await response.json()
        self.assertEqual(rotated["token_id"], first["token_id"])
        self.assertEqual(self._row(rotated).hard_expires_at, old_hard)
        with self.sessions() as session:
            self.assertEqual(session.query(db.BudgetAnalyticsAudit).filter_by(
                subject_id=first["token_id"], action=device_token.DEVICE_RENEW,
            ).count(), 0)
