import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import func, select

from hestia import auth, authz, db, store_sql, web
from hestia.budget import device_token
from tests.app_startup import quiet_startup


class DeviceExchangeStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(self.temp.name) / "exchange.db"
        self.secret = b"native-device-exchange-secret"
        self.key_path = Path(self.temp.name) / "rule.key"
        self.key_path.write_bytes(bytes(range(32)))
        self.key_path.chmod(0o600)
        self.env = mock.patch.dict(os.environ, {
            "HESTIA_PERSIST": "sqlite", "HESTIA_DB": str(self.path),
            "HESTIA_BUDGET_HTTP_ENABLED": "1", "HESTIA_BUDGET_RECEIPTS_ENABLED": "1",
            device_token._RULE_KEY_FILE: str(self.key_path),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        engine, self.sessions = db.init_db(self.path)
        store_sql.cutover_users(engine, {"owner": "h", "other": "h2"})
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.activate_sessions_v2(path=self.path)
        self.moment = 1_700_000_000.0
        self.store = device_token.DeviceTokenStore(
            self.sessions, clock=lambda: self.moment, session_secret=self.secret,
        )

    def exchange(self, actor="owner", name="Vesta", prior=None, **negotiated):
        return self.store.exchange(actor, name, prior, generation=0, **negotiated)

    def test_self_exchange_native_read_and_persistent_narrowing(self):
        issued = self.exchange()
        self.assertEqual(set(issued), {
            "token", "token_id", "scope", "actor", "owner", "owner_key", "issued_permissions", "expires_at",
        })
        self.assertEqual((issued["actor"], issued["owner"], issued["scope"]), ("owner", "owner", "device"))
        self.assertTrue(issued["token"].startswith(device_token.DEVICE_TOKEN_PREFIX))
        self.assertNotIn("owner", issued["owner_key"])
        self.assertEqual(len(issued["owner_key"]), 43)
        self.assertEqual(issued["owner_key"], device_token.owner_key(self.secret, "owner"))
        self.assertIn("budget.view", issued["issued_permissions"])
        found = self.store.identify(issued["token"], slide=False)
        self.assertEqual(found["status"], "ok")
        self.assertEqual(set(found["permissions"]), set(issued["issued_permissions"]))
        with self.sessions.begin() as session:
            row = session.scalar(select(db.PermissionGrant).where(
                db.PermissionGrant.username == "owner",
                db.PermissionGrant.permission_id == "budget.receipts.edit",
            ))
            session.delete(row)
        narrowed = self.store.identify(issued["token"], slide=False)
        self.assertNotIn("budget.receipts.edit", narrowed["permissions"])
        with self.sessions() as session:
            row = session.get(db.BudgetReceiptDeviceToken, issued["token_id"])
            self.assertNotIn("budget.receipts.edit", json.loads(row.issued_permissions))
            alerts = session.scalar(select(func.count()).select_from(db.BudgetAnalyticsAudit).where(
                db.BudgetAnalyticsAudit.action == device_token.NEW_DEVICE_LOGIN,
            ))
            self.assertEqual(alerts, 1)
            alert = session.scalar(select(db.BudgetAnalyticsAudit).where(
                db.BudgetAnalyticsAudit.subject_id == issued["token_id"],
                db.BudgetAnalyticsAudit.action == device_token.NEW_DEVICE_LOGIN,
            ))
            self.assertEqual(json.loads(alert.after_json), {
                "actor": "owner", "device_name": "Vesta", "token_id": issued["token_id"],
            })
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(
                username="owner", permission_id="budget.receipts.edit", target_owner="owner",
            ))
        rotated = self.exchange(name="Renamed", prior=issued["token"])
        self.assertEqual(rotated["token_id"], issued["token_id"])
        self.assertNotIn("budget.receipts.edit", rotated["issued_permissions"])
        self.assertNotEqual(rotated["token"], issued["token"])
        self.assertEqual(self.store.identify(issued["token"], slide=False)["status"], "unknown")
        self.assertEqual(self.store.identify(rotated["token"], slide=False)["status"], "ok")
        with self.sessions() as session:
            alerts = session.scalar(select(func.count()).select_from(db.BudgetAnalyticsAudit).where(
                db.BudgetAnalyticsAudit.action == device_token.NEW_DEVICE_LOGIN,
            ))
            self.assertEqual(alerts, 1)

    def test_budget_devices_are_limited_and_presence_needs_no_slot(self):
        presence = {"presence_opt_in": True}

        def refused(**request):
            with self.assertRaises(device_token.DeviceTokenError) as caught:
                self.exchange(**request)
            self.assertEqual((caught.exception.status, caught.exception.code), (409, "device_token_limit_reached"))

        phones = [self.exchange(name=f"Phone {number}", **presence) for number in range(5)]
        refused()
        refused(**presence)  # presence takes no slot of its own, but the budget part still needs one
        with self.sessions.begin() as session:  # a device cut down to presence takes no budget slot
            session.get(db.BudgetReceiptDeviceToken, phones[4]["token_id"]).issued_permissions = '["presence.report"]'
        self.exchange(name="Tablet")
        refused()
        with self.sessions.begin() as session:  # a device counts for its member, whichever ledger it was for
            session.get(db.BudgetReceiptDeviceToken, phones[3]["token_id"]).owner = "other"
        self.exchange(name="Tablet 2")  # each ledger has its own budget slots
        refused()

    def reporting(self):
        with self.sessions() as session:
            enrolled = sorted(session.scalars(select(db.AlarmPresence.device_id)))
            replaced = session.execute(select(db.Audit.target, db.Audit.detail, db.Audit.actor).where(
                db.Audit.action == "alarm_device_replaced").order_by(db.Audit.id)).all()
        return enrolled, [tuple(row) for row in replaced]

    def row(self, device):
        with self.sessions() as session:
            row = session.get(db.BudgetReceiptDeviceToken, device["token_id"])
            return json.loads(row.issued_permissions), row.revoked_at, row.presence_replaced_at

    def test_a_presence_opt_in_replaces_the_persons_other_reporting_phones(self):
        presence = {"presence_opt_in": True}
        first = self.exchange(name="Phone 1", **presence)
        budget_only = self.exchange(name="Tablet")
        self.assertEqual(self.reporting(), ([first["token_id"]], []))
        self.moment += 1
        second = self.exchange(name="Phone 2", **presence)
        self.assertEqual(self.reporting(), ([second["token_id"]], [(first["token_id"], second["token_id"], "owner")]))
        permissions, revoked_at, replaced_at = self.row(first)
        self.assertEqual((revoked_at, replaced_at), (None, self.moment))  # it keeps its budget scopes
        self.assertEqual(sorted(permissions), sorted(set(first["issued_permissions"]) - {"presence.report"}))
        self.assertEqual(self.row(budget_only)[2], None)
        found = self.store.identify(first["token"], slide=False)
        self.assertEqual((found["status"], found["presence_replaced"]), ("ok", True))
        self.assertFalse(self.store.identify(second["token"], slide=False)["presence_replaced"])
        # Neither rotating the reporting phone, nor rotating the replaced one, nor an exchange without presence
        # replaces anything.
        self.moment += 1
        self.exchange(prior=second["token"], **presence)
        rotated = self.exchange(prior=first["token"], **presence)
        self.assertNotIn("presence.report", rotated["issued_permissions"])
        self.exchange(name="Tablet 2")
        self.assertEqual(self.reporting(), ([second["token_id"]], [(first["token_id"], second["token_id"], "owner")]))

    def test_a_replaced_presence_only_phone_is_revoked_and_others_are_untouched(self):
        with self.sessions.begin() as session:
            session.execute(db.PermissionGrant.__table__.delete().where(
                db.PermissionGrant.username == "owner", db.PermissionGrant.target_owner == "owner"))
            other = db.BudgetReceiptDeviceToken(
                id="other-phone", owner="other", actor=None, device_name="Synthetic", token_hmac="b" * 64,
                issued_permissions='["presence.report"]', created_at=self.moment, expires_at=self.moment + 60,
                hard_expires_at=self.moment + 60, sliding_written_at=self.moment)
            session.add_all([other, db.AlarmPresence(device_id="other-phone", username="other")])
        first = self.exchange(name="Phone 1", presence_opt_in=True)
        self.assertEqual(first["issued_permissions"], ["presence.report"])
        self.moment += 1
        second = self.exchange(name="Phone 2", presence_opt_in=True)
        self.assertEqual(self.row(first), ([], self.moment, self.moment))
        found = self.store.identify(first["token"], slide=False)
        self.assertEqual((found["status"], found["presence_replaced"]), ("revoked", True))
        self.assertEqual(self.reporting()[0], sorted(["other-phone", second["token_id"]]))
        with self.sessions() as session:
            other = session.get(db.BudgetReceiptDeviceToken, "other-phone")
            self.assertEqual((other.revoked_at, other.presence_replaced_at), (None, None))

    def test_tokenless_and_revoked_enrollments_are_dropped(self):
        with self.sessions.begin() as session:
            session.add(db.AlarmPresence(device_id="tokenless", username="owner"))
        first = self.exchange(name="Phone 1", presence_opt_in=True)
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, first["token_id"]).revoked_at = self.moment - 1
        second = self.exchange(name="Phone 2", presence_opt_in=True)
        self.assertEqual(self.row(first)[1:], (self.moment - 1, self.moment))
        self.assertEqual(self.reporting(), ([second["token_id"]], [
            ("tokenless", first["token_id"], "owner"), (first["token_id"], second["token_id"], "owner")]))

    def test_a_phone_holding_presence_without_an_enrollment_is_replaced_too(self):
        first = self.exchange(name="Phone 1", presence_opt_in=True)
        with self.sessions.begin() as session:
            session.delete(session.get(db.AlarmPresence, first["token_id"]))
        second = self.exchange(name="Phone 2", presence_opt_in=True)
        self.assertNotIn("presence.report", self.row(first)[0])
        self.assertEqual(self.reporting(), ([second["token_id"]], [(first["token_id"], second["token_id"], "owner")]))

    def test_an_exchange_for_presence_alone_needs_no_budget_slot(self):
        for number in range(5):
            self.exchange(name=f"Tablet {number}")
        with self.sessions.begin() as session:
            session.execute(db.PermissionGrant.__table__.delete().where(
                db.PermissionGrant.username == "owner", db.PermissionGrant.target_owner == "owner"))
        self.assertEqual(self.exchange(name="Phone", presence_opt_in=True)["issued_permissions"], ["presence.report"])

    def test_slots_invalid_proofs_and_empty_intersection(self):
        for index in range(5):
            self.exchange(name=f"Vesta {index}")
        with self.assertRaises(device_token.DeviceTokenError) as caught:
            self.exchange(name="Sixth")
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "device_token_limit_reached"))
        other = self.exchange("other", "Other")
        for proof in (None, "bad", "A" * 43, other["token"]):
            if proof is None:
                continue
            with self.subTest(proof=proof), self.assertRaises(device_token.DeviceTokenError) as caught:
                self.exchange("owner", "Proof", proof)
            self.assertEqual(caught.exception.code, "device_token_prior_invalid")
        self.assertEqual(self.store.identify(other["token"], slide=False)["status"], "ok")
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, other["token_id"]).revoked_at = self.moment
        with self.assertRaises(device_token.DeviceTokenError) as caught:
            self.exchange("other", "Revoked", other["token"])
        self.assertEqual(caught.exception.code, "device_token_prior_invalid")
        fresh = self.store.exchange("other", "Fresh", generation=0)
        self.moment = fresh_time = self.moment + device_token.HARD_TTL
        with self.assertRaises(device_token.DeviceTokenError) as caught:
            self.store.exchange("other", "Expired", fresh["token"], generation=0)
        self.assertEqual(caught.exception.code, "device_token_prior_invalid")
        self.moment = fresh_time - device_token.HARD_TTL
        depleted = self.exchange("other", "Depleted")
        with self.sessions.begin() as session:
            session.execute(db.PermissionGrant.__table__.delete().where(
                db.PermissionGrant.username == "other",
            ))
        denied = self.store.identify(depleted["token"], slide=False)
        self.assertEqual(denied["status"], "forbidden")
        with self.sessions() as session:
            self.assertIsNotNone(session.get(db.BudgetReceiptDeviceToken, depleted["token_id"]).revoked_at)
        with self.assertRaises(device_token.DeviceTokenError) as caught:
            self.exchange("other", "No grants")
        self.assertEqual(caught.exception.code, "budget_forbidden")

    def test_stale_self_revoke_proof_cannot_revoke_rotation_replacement(self):
        original = self.exchange(name="Before")
        with self.sessions() as session:
            old_proof = session.get(db.BudgetReceiptDeviceToken, original["token_id"]).token_hmac
        rotated = self.exchange(name="After", prior=original["token"])
        with self.assertRaises(device_token.DeviceTokenError) as stale:
            self.store.revoke(
                "owner", original["token_id"], actor_token_id=original["token_id"], actor_token_proof=old_proof,
            )
        self.assertEqual(stale.exception.status, 403)
        with self.sessions() as session:
            current = session.get(db.BudgetReceiptDeviceToken, rotated["token_id"])
            self.assertIsNone(current.revoked_at)
            proof = current.token_hmac
        self.assertEqual(self.store.revoke(
            "owner", rotated["token_id"], actor_token_id=rotated["token_id"], actor_token_proof=proof,
        ), {"ok": True, "presence_kept": False})

    def test_legacy_migration_and_read_allowlist(self):
        legacy = base64.urlsafe_b64encode(bytes(range(32))).rstrip(b"=").decode("ascii")
        with self.sessions.begin() as session:
            session.add(db.BudgetReceiptDeviceToken(
                id="11111111-1111-4111-8111-111111111111", owner="owner", actor=None,
                device_name="Legacy", token_hmac=device_token._mac(bytes(range(32)), device_token._TOKEN_DOMAIN, legacy),
                created_at=self.moment, expires_at=self.moment + 1000, hard_expires_at=self.moment + 2000,
                sliding_written_at=self.moment,
            ))
        migrated = self.exchange(prior=legacy)
        self.assertEqual(migrated["token_id"], "11111111-1111-4111-8111-111111111111")
        self.assertEqual(migrated["scope"], "device")
        self.assertIn("budget.view", migrated["issued_permissions"])
        with self.sessions.begin() as session:  # an unscoped token never gains budget.edit by rotation (#432)
            session.get(db.BudgetReceiptDeviceToken, migrated["token_id"]).issued_permissions = None
        revocable = {"edit": True, "jti": auth.new_session_jti()}
        migrated = self.exchange(prior=migrated["token"], **revocable)
        self.assertIn("budget.view", migrated["issued_permissions"])
        self.assertNotIn("budget.edit", migrated["issued_permissions"])
        self.assertIn("budget.edit", self.exchange(name="Fresh", **revocable)["issued_permissions"])
        self.assertEqual(self.store.identify(legacy, slide=False)["status"], "unknown")
        with mock.patch.object(device_token, "_rule_key", side_effect=device_token.BudgetConfigError("missing")):
            with self.assertRaises(device_token.DeviceTokenError) as caught:
                self.exchange(prior=legacy)
            self.assertEqual(caught.exception.code, "device_token_prior_invalid")
        view_only_legacy = base64.urlsafe_b64encode(bytes(reversed(range(32)))).rstrip(b"=").decode("ascii")
        with self.sessions.begin() as session:
            session.add(db.BudgetReceiptDeviceToken(
                id="22222222-2222-4222-8222-222222222222", owner="other", actor=None,
                device_name="View only", token_hmac=device_token._mac(
                    bytes(range(32)), device_token._TOKEN_DOMAIN, view_only_legacy,
                ), created_at=self.moment, expires_at=self.moment + 1000,
                hard_expires_at=self.moment + 2000, sliding_written_at=self.moment,
            ))
            session.execute(db.PermissionGrant.__table__.delete().where(
                db.PermissionGrant.username == "other", db.PermissionGrant.target_owner == "other",
                db.PermissionGrant.permission_id != "budget.view",
            ))
        view_only = self.exchange("other", "View only", view_only_legacy)
        self.assertEqual(view_only["scope"], "device")
        self.assertEqual(view_only["issued_permissions"], ["budget.view"])
        native = self.exchange(name="Native")
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, native["token_id"]).issued_permissions = "[]"
        with self.assertRaises(device_token.DeviceTokenError) as caught:
            self.exchange(prior=native["token"])
        self.assertEqual((caught.exception.status, caught.exception.code), (403, "budget_forbidden"))
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, native["token_id"]).issued_permissions = json.dumps(
                native["issued_permissions"],
            )
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(
                username="other", permission_id="budget.receipts.add", target_owner="other",
            ))
            session.execute(db.PermissionGrant.__table__.delete().where(
                db.PermissionGrant.username == "other", db.PermissionGrant.target_owner == "other",
                db.PermissionGrant.permission_id == "budget.view",
            ))
        receipt_only = self.exchange("other", "Receipt only")
        with mock.patch.dict(os.environ, {"HESTIA_SESSION_SECRET": self.secret.decode()}):
            for route in sorted(device_token.NATIVE_READ_ALLOWED):
                with self.subTest(route=route):
                    allowed = device_token.decide(*route, {"Authorization": "Bearer " + native["token"]},
                        {}, self.secret, self.moment)
                    self.assertEqual(allowed["action"], "accept")
            migrated_read = device_token.decide("GET", "/api/budget/status", {"Authorization": "Bearer " + migrated["token"]},
                {}, self.secret, self.moment)
            self.assertEqual(migrated_read["action"], "accept")
            denied = device_token.decide("GET", "/api/budget/status", {"Authorization": "Bearer " + receipt_only["token"]},
                {}, self.secret, self.moment)
            self.assertEqual((denied["action"], denied["code"]), ("response", "budget_forbidden"))
            forbidden = device_token.decide("POST", "/api/budget/refresh", {"Authorization": "Bearer " + migrated["token"]},
                {}, self.secret, self.moment)
            self.assertEqual(forbidden["status"], 403)

    def test_a_session_that_logout_cannot_revoke_never_yields_edit(self):
        exchanged = self.exchange(edit=True)  # a v2 session minted before session ids (#408)
        self.assertIn("budget.view", exchanged["issued_permissions"])
        self.assertNotIn("budget.edit", exchanged["issued_permissions"])

    def sign_in(self, at):
        return {"session_expires_at": int(at + auth.SESSION_TTL)}

    def test_owner_revoke_bars_every_earlier_sign_in_until_a_new_one(self):
        old, older = self.sign_in(self.moment), self.sign_in(self.moment - 86400)
        phone = self.exchange(jti="phone", **old)
        tablet = self.exchange(name="Tablet", jti="tablet", **older)
        self.moment += 60
        self.assertEqual(self.store.revoke("owner", phone["token_id"]), {"ok": True, "presence_kept": False})
        self.moment += 60
        for label, session in (("same session", {"jti": "phone", **old}), ("a second session", {"jti": "x", **older}),
                               ("a session without a jti", old), ("a session of unknown age", {})):
            for extra in ({}, {"name": "Renamed"}, {"presence_opt_in": True}):
                with self.subTest(label, **extra), self.assertRaises(device_token.DeviceTokenError) as caught:
                    self.exchange(**session, **extra)
                self.assertEqual((caught.exception.status, caught.exception.code), (401, "native_session_required"))
        # A token with no stored scope would gain permissions by rotating, so that counts as a new one too.
        with self.sessions.begin() as db_session:
            stored = db_session.get(db.BudgetReceiptDeviceToken, tablet["token_id"])
            scope, stored.issued_permissions = stored.issued_permissions, None
        with self.assertRaises(device_token.DeviceTokenError) as caught:
            self.exchange(name="Tablet", prior=tablet["token"], jti="tablet", **older)
        self.assertEqual((caught.exception.status, caught.exception.code), (401, "native_session_required"))
        with self.sessions.begin() as db_session:
            db_session.get(db.BudgetReceiptDeviceToken, tablet["token_id"]).issued_permissions = scope
        # A device the owner left alone keeps working and rotating, and a new sign-in is free.
        rotated = self.exchange(name="Tablet", prior=tablet["token"], jti="tablet", **older)
        self.assertEqual(rotated["token_id"], tablet["token_id"])
        new = {"jti": "new", **self.sign_in(self.moment)}
        self.assertIn("budget.view", self.exchange(**new)["issued_permissions"])
        self.moment += 60
        self.store.revoke("owner", phone["token_id"])   # a repeated revoke doesn't reach the new sign-in
        self.assertIn("budget.view", self.exchange(**new)["issued_permissions"])

    def test_only_the_owners_revoke_of_this_member_and_ledger_bars(self):
        session = self.sign_in(self.moment)
        self.moment += 60
        issued = self.exchange(**session)
        self.store.revoke("owner", issued["token_id"], actor_token_id=issued["token_id"])
        self.exchange(**session)   # the app dropped its own token
        with self.sessions.begin() as db_session:   # a member's device on this ledger, and the owner's on another
            for index, (owner, actor) in enumerate((("owner", "other"), ("other", "owner"))):
                db_session.add(db.BudgetReceiptDeviceToken(
                    id=f"elsewhere-{index}", owner=owner, actor=actor, device_name="Phone", token_hmac=f"{index:064x}",
                    created_at=1, expires_at=2, hard_expires_at=3, sliding_written_at=1,
                    revoked_at=self.moment, owner_revoked_at=self.moment,
                ))
        self.exchange(**session)
        # The owner removing the device that had already dropped itself still bars it.
        self.store.revoke("owner", issued["token_id"])
        with self.assertRaises(device_token.DeviceTokenError):
            self.exchange(**session)

    def test_session_expiry_is_compared_with_the_clock_under_the_lock(self):
        expiry = self.moment + 10
        self.assertEqual(self.exchange(session_expires_at=expiry)["scope"], "device")
        real = self.store._transaction

        @contextmanager
        def slow_lock():
            with real() as session:
                self.moment = expiry  # the session ended while this exchange waited for the lock
                yield session

        with mock.patch.object(self.store, "_transaction", slow_lock), \
                self.assertRaises(device_token.DeviceTokenError) as caught:
            self.exchange(name="Late", session_expires_at=expiry)
        self.assertEqual((caught.exception.status, caught.exception.code), (401, "native_session_required"))
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(db.BudgetReceiptDeviceToken)), 1)

    def device_row(self, token_id):
        with self.sessions() as session:
            row = session.get(db.BudgetReceiptDeviceToken, token_id)
            return row.expires_at, row.last_used_at, row.sliding_written_at

    def test_a_token_that_expires_while_waiting_for_the_renewal_lock_is_not_renewed(self):
        issued = self.exchange()
        before = self.device_row(issued["token_id"])
        times = iter((self.moment, before[0]))  # the first check, then the check that holds the lock
        with mock.patch.dict(os.environ, {"HESTIA_SESSION_SECRET": self.secret.decode()}):
            decision = device_token.decide(
                "GET", "/api/budget/status", {"Authorization": "Bearer " + issued["token"]}, {}, self.secret,
                self.moment, clock=lambda: next(times),
            )
        self.assertEqual((decision["status"], decision["code"]), (401, "device_token_expired"))
        self.assertEqual(self.device_row(issued["token_id"]), before)

    def test_a_refused_route_does_not_renew_the_lease(self):
        issued = self.exchange()  # carries budget.view but not budget.edit
        before = self.device_row(issued["token_id"])
        headers = {"Authorization": "Bearer " + issued["token"]}
        for route in sorted(device_token.NATIVE_WRITE_ALLOWED) + [("POST", "/api/alarm/presence")]:
            with self.subTest(route=route):
                decision = device_token.decide(*route, headers, {}, self.secret, self.moment + 10)
                self.assertEqual((decision["status"], decision["code"]), (403, "budget_forbidden"))
        self.assertEqual(self.device_row(issued["token_id"]), before)
        accepted = device_token.decide("GET", "/api/budget/status", headers, {}, self.secret, self.moment + 10)
        self.assertEqual(accepted["action"], "accept")
        self.assertEqual(self.device_row(issued["token_id"])[1], self.moment + 10)

    def test_issued_legacy_token_can_exchange_with_only_budget_view(self):
        pair = self.store.issue_code("owner")
        legacy = self.store.redeem(pair["code"], "Vesta")
        with self.sessions.begin() as session:
            row = session.get(db.BudgetReceiptDeviceToken, legacy["token_id"])
            self.assertEqual(row.actor, "owner")
            self.assertIsNone(row.issued_permissions)
            session.execute(db.PermissionGrant.__table__.delete().where(
                db.PermissionGrant.username == "owner", db.PermissionGrant.target_owner == "owner",
                db.PermissionGrant.permission_id != "budget.view",
            ))

        exchanged = self.exchange(prior=legacy["token"])
        self.assertEqual(exchanged["token_id"], legacy["token_id"])
        self.assertEqual(exchanged["scope"], "device")
        self.assertEqual(exchanged["issued_permissions"], ["budget.view"])

    def test_a_rotation_never_takes_reporting_over(self):
        first = self.exchange(name="Phone 1", presence_opt_in=True)
        second = self.exchange(name="Phone 2", presence_opt_in=True)
        with self.sessions.begin() as session:  # a credential left scoped but unenrolled from before 0052
            row = session.get(db.BudgetReceiptDeviceToken, first["token_id"])
            row.issued_permissions = json.dumps(first["issued_permissions"])
            row.presence_replaced_at = None
        self.moment += 1
        rotated = self.exchange(prior=first["token"], presence_opt_in=True)
        self.assertNotIn("presence.report", rotated["issued_permissions"])
        self.assertEqual(self.row(first)[1:], (None, self.moment))
        self.assertEqual(self.reporting()[0], [second["token_id"]])

    def test_a_legacy_token_never_rotates_into_presence(self):
        reporter = self.exchange(name="Phone", presence_opt_in=True)
        legacy = self.store.redeem(self.store.issue_code("owner")["code"], "Vesta")
        exchanged = self.exchange(prior=legacy["token"], presence_opt_in=True)
        self.assertEqual(exchanged["token_id"], legacy["token_id"])
        self.assertNotIn("presence.report", exchanged["issued_permissions"])
        self.assertEqual(self.reporting(), ([reporter["token_id"]], []))

    def test_exchange_validation_actor_state_and_session_generation(self):
        for name in (None, "", "x" * 65, "bad\n"):
            with self.subTest(name=name), self.assertRaises(device_token.DeviceTokenError) as caught:
                self.exchange(name=name)
            self.assertEqual(caught.exception.code, "budget_invalid_request")
        with self.assertRaises(device_token.DeviceTokenError) as caught:
            self.store.exchange("ghost", "Vesta", generation=0)
        self.assertEqual(caught.exception.code, "budget_forbidden")
        with self.sessions.begin() as session:
            session.get(db.User, "owner").disabled = True
        with self.assertRaises(device_token.DeviceTokenError):
            self.exchange()
        with self.sessions.begin() as session:
            user = session.get(db.User, "owner")
            user.disabled = False
            user.credential_generation = 1
        with self.assertRaises(device_token.DeviceTokenError) as caught:
            self.exchange()
        self.assertEqual(caught.exception.status, 401)
        with self.sessions.begin() as session:
            session.get(db.AppMeta, store_sql._SESSION_PHASE_KEY).value = store_sql.SESSION_PHASE_LEGACY
        with self.assertRaises(device_token.DeviceTokenError) as caught:
            self.store.exchange("owner", "Vesta", generation=1)
        self.assertEqual(caught.exception.status, 401)
        empty_secret = device_token.DeviceTokenStore(self.sessions, clock=lambda: self.moment)
        with self.assertRaises(device_token.DeviceTokenError):
            empty_secret.exchange("owner", "Vesta", generation=1)


class DeviceExchangeWebTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(self.temp.name) / "exchange-web.db"
        self.secret = b"exchange-web-secret"
        self.env = mock.patch.dict(os.environ, {
            "HESTIA_PERSIST": "sqlite", "HESTIA_DB": str(self.path),
            "HESTIA_BUDGET_HTTP_ENABLED": "1", "HESTIA_BUDGET_RECEIPTS_ENABLED": "1",
            "HESTIA_BUDGET_ANALYTICS_ENABLED": "1",
            "HESTIA_PUBLIC_ORIGIN": "https://hestia.example",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        for patch in (mock.patch.object(web, "_AUTH_ENABLED", True),
                      mock.patch.object(web, "_SESSION_SECRET", self.secret)):
            patch.start()
            self.addCleanup(patch.stop)
        engine, self.sessions = db.init_db(self.path)
        store_sql.cutover_users(engine, {"owner": auth.hash_password("owner password")})
        store_sql.add_user("viewer", auth.hash_password("viewer password"), "viewer", path=self.path)
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.activate_sessions_v2(path=self.path)
        self.client = TestClient(TestServer(web.make_app(SimpleNamespace(audit_engine=None))))
        with quiet_startup():
            await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        login = await self.client.post("/api/login", json={
            "user": "owner", "password": "owner password", "bearer": True,
        })
        self.token = (await login.json())["token"]
        self.client.session.cookie_jar.clear()

    async def test_native_http_exchange_features_and_budget_read(self):
        response = await self.client.post(device_token.EXCHANGE_PATH, json={"device_name": "Vesta"},
            headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(response.status, 200, await response.text())
        result = await response.json()
        self.assertEqual(result["scope"], "device")
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        features = await (await self.client.get("/api/auth/features")).json()
        self.assertIn("device_exchange", features["features"])
        self.assertIn("budget_native_read", features["features"])
        for method, path in sorted(device_token.NATIVE_READ_ALLOWED):
            params = ({"period": "2026-11", "currency": "PLN"}
                      if path.startswith("/api/budget/analytics/") and not path.endswith("/categories") else None)
            read = await self.client.request(method, path, params=params,
                headers={"Authorization": "Bearer " + result["token"]})
            self.assertEqual(read.status, 200, f"{path}: {await read.text()}")
        forbidden = await self.client.post("/api/budget/refresh", json={},
            headers={"Authorization": "Bearer " + result["token"]})
        self.assertEqual(forbidden.status, 403)
        ambiguous = await self.client.get("/api/budget/status", headers={
            "Authorization": "Bearer " + result["token"], "Cookie": "hestia_session=invalid",
        })
        self.assertEqual(ambiguous.status, 400)
        unrelated_cookie = await self.client.get("/api/budget/status", headers={
            "Authorization": "Bearer " + result["token"], "Cookie": "unrelated=1",
        })
        self.assertEqual(unrelated_cookie.status, 400)
        legacy_login = await self.client.post(device_token.LOGIN_PATH, json={
            "username": "owner", "password": "owner password", "device_name": "Other",
        }, headers={"Authorization": "Bearer " + result["token"]})
        self.assertEqual(legacy_login.status, 403)
        self.assertEqual(await legacy_login.json(), {"ok": False, "error": "budget_forbidden"})

    async def test_native_requirement_input_flags_and_forbidden_actor(self):
        browser = await self.client.post("/api/login", json={"user": "owner", "password": "owner password"})
        cookie = browser.cookies["hestia_session"].value
        self.client.session.cookie_jar.clear()
        for headers in ({"Cookie": f"hestia_session={cookie}"}, {
            "Authorization": "Bearer " + auth.make_session("owner", now=web._now(), secret=self.secret),
        }):
            response = await self.client.post(device_token.EXCHANGE_PATH, json={"device_name": "Vesta"}, headers=headers)
            self.assertEqual(response.status, 401)
            self.assertEqual(await response.json(), {"error": {"code": "native_session_required"}})
        for body in ({}, {"device_name": "Vesta", "extra": True}, {"device_name": "Vesta", "prior_token": 1}):
            response = await self.client.post(device_token.EXCHANGE_PATH, json=body,
                headers={"Authorization": f"Bearer {self.token}"})
            self.assertEqual(response.status, 400)
        malformed = await self.client.post(device_token.EXCHANGE_PATH, data="{", headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
        })
        self.assertEqual(malformed.status, 400)
        self.assertEqual(await malformed.json(), {"error": {"code": "budget_invalid_request"}})
        from hestia.budget.views import BudgetUsersBackendRequired
        with mock.patch.object(device_token, "open_store", side_effect=BudgetUsersBackendRequired):
            unavailable = await self.client.post(device_token.EXCHANGE_PATH, json={"device_name": "Vesta"},
                headers={"Authorization": f"Bearer {self.token}"})
            self.assertEqual(unavailable.status, 403)
        with mock.patch.object(device_token, "open_store", side_effect=authz.PolicyPhaseUnsupported("future")):
            incompatible = await self.client.post(device_token.EXCHANGE_PATH, json={"device_name": "Vesta"},
                headers={"Authorization": f"Bearer {self.token}"})
            self.assertEqual(incompatible.status, 503)
        with mock.patch.object(store_sql, "authorization_snapshot", side_effect=store_sql.SessionPhaseUnsupported("future")):
            features = await (await self.client.get("/api/auth/features")).json()
            self.assertNotIn("device_exchange", features["features"])
            self.assertIsNone(features["qr_origin"])
        viewer = await self.client.post("/api/login", json={
            "user": "viewer", "password": "viewer password", "bearer": True,
        })
        viewer_token = (await viewer.json())["token"]
        denied = await self.client.post(device_token.EXCHANGE_PATH, json={"device_name": "Vesta"},
            headers={"Authorization": f"Bearer {viewer_token}"})
        self.assertEqual(denied.status, 403)
        with mock.patch.dict(os.environ, {"HESTIA_BUDGET_RECEIPTS_ENABLED": "0"}):
            disabled = await self.client.post(device_token.EXCHANGE_PATH, json={"device_name": "Vesta"},
                headers={"Authorization": f"Bearer {self.token}"})
            self.assertEqual(disabled.status, 404)
            features = await (await self.client.get("/api/auth/features")).json()
            self.assertNotIn("device_exchange", features["features"])
        with mock.patch.dict(os.environ, {"HESTIA_BUDGET_HTTP_ENABLED": "0"}):
            disabled = await self.client.post(device_token.EXCHANGE_PATH, json={"device_name": "Vesta"},
                headers={"Authorization": f"Bearer {self.token}"})
            self.assertEqual(disabled.status, 404)

    async def test_missing_expired_and_stale_native_sessions_use_exchange_error_envelope(self):
        expired = auth.make_session(
            "owner", now=web._now() - 60, secret=self.secret, ttl=30,
            generation=0, purpose=auth.SESSION_PURPOSE_NATIVE,
        )
        store_sql.set_user_db("owner", auth.hash_password("updated password"), path=self.path)
        for case, headers in (
            ("missing", {}),
            ("expired", {"Authorization": f"Bearer {expired}"}),
            ("stale generation", {"Authorization": f"Bearer {self.token}"}),
        ):
            with self.subTest(case=case):
                response = await self.client.post(
                    device_token.EXCHANGE_PATH, json={"device_name": "Vesta"}, headers=headers,
                )
                self.assertEqual(response.status, 401)
                self.assertEqual(await response.json(), {"error": {"code": "native_session_required"}})
                self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_native_expiry_during_upload_cannot_issue(self):
        expiring = auth.make_session(
            "owner", now=web._now(), secret=self.secret, ttl=30,
            generation=0, purpose=auth.SESSION_PURPOSE_NATIVE,
        )
        now = web._now()
        with mock.patch.object(web, "_now", side_effect=[now, now, now + 31]):
            response = await self.client.post(device_token.EXCHANGE_PATH, json={"device_name": "Vesta"},
                headers={"Authorization": f"Bearer {expiring}"})
        self.assertEqual(response.status, 401)
        self.assertEqual(await response.json(), {"error": {"code": "native_session_required"}})
        with self.sessions() as session:
            self.assertEqual(session.query(db.BudgetReceiptDeviceToken).count(), 0)

    async def test_native_expiry_after_the_last_ingress_check_cannot_issue(self):
        expiring = auth.make_session(
            "owner", now=web._now(), secret=self.secret, ttl=30,
            generation=0, purpose=auth.SESSION_PURPOSE_NATIVE,
        )
        late = web._now() + 31
        with mock.patch.object(device_token, "now", return_value=late):  # only the issuance lock's clock
            response = await self.client.post(device_token.EXCHANGE_PATH, json={"device_name": "Vesta"},
                headers={"Authorization": f"Bearer {expiring}"})
        self.assertEqual(response.status, 401)
        self.assertEqual(await response.json(), {"error": {"code": "native_session_required"}})
        with self.sessions() as session:
            self.assertEqual(session.query(db.BudgetReceiptDeviceToken).count(), 0)

    async def test_device_lease_is_checked_with_the_current_time_under_the_lock(self):
        with mock.patch.object(device_token, "decide", wraps=device_token.decide) as decide:
            await self.client.get("/api/budget/status", headers={"Authorization": "Bearer synthetic"})
        self.assertIs(decide.call_args.kwargs["clock"], web._now)


if __name__ == "__main__":
    unittest.main()
