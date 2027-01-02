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

from hestia import alarm, auth, authz, db, store_sql, web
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

    def test_budget_and_presence_devices_are_limited_apart(self):
        presence = {"presence_opt_in": True}

        def store(device, scope):
            with self.sessions.begin() as session:
                session.get(db.BudgetReceiptDeviceToken, device["token_id"]).issued_permissions = scope

        def refused(**request):
            with self.assertRaises(device_token.DeviceTokenError) as caught:
                self.exchange(**request)
            self.assertEqual((caught.exception.status, caught.exception.code), (409, "device_token_limit_reached"))

        phones = [self.exchange(name=f"Phone {number}", **presence) for number in range(5)]
        self.assertIn("presence.report", phones[0]["issued_permissions"])
        refused()
        store(phones[0], '["presence.report"]')  # what an owner's revoke may leave
        refused(**presence)  # the four others count too
        tablets = [self.exchange(name="Tablet 0")]
        refused()
        for phone in phones[1:]:
            store(phone, '["presence.report"]')
        with self.sessions.begin() as session:  # a device counts for its member, whichever ledger it was for
            session.get(db.BudgetReceiptDeviceToken, phones[4]["token_id"]).owner = "other"
        refused(**presence)
        tablets += [self.exchange(name=f"Tablet {number}") for number in range(1, 5)]
        refused()
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, tablets[4]["token_id"]).owner = "other"
        self.exchange(name="Tablet 5")  # each ledger has its own budget slots
        refused()
        # Rotation keeps what a device has. Only presence that it doesn't have yet needs a slot.
        rotated = self.exchange(prior=phones[0]["token"], **presence)
        self.assertEqual(rotated["issued_permissions"], ["presence.report"])
        rotated = self.exchange(prior=tablets[1]["token"], **presence)
        self.assertNotIn("presence.report", rotated["issued_permissions"])
        store(tablets[0], None)  # a token from before stored scopes never rotates into presence, so needs no slot
        rotated = self.exchange(prior=tablets[0]["token"], **presence)
        self.assertNotIn("presence.report", rotated["issued_permissions"])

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

    def grant_presence(self, *usernames):
        with self.sessions.begin() as session:
            for username in usernames:
                if session.scalar(select(db.PermissionGrant).where(
                    db.PermissionGrant.username == username,
                    db.PermissionGrant.permission_id == alarm.PERMISSION_REPORT,
                )) is None:
                    session.add(db.PermissionGrant(username=username, permission_id=alarm.PERMISSION_REPORT))

    def test_a_revoke_on_another_ledger_bars_a_new_reporting_phone_but_not_the_budget(self):
        self.grant_presence("owner")
        old = {"jti": "phone", **self.sign_in(self.moment)}
        phone = self.exchange(presence_opt_in=True, **old)
        self.assertIn(alarm.PERMISSION_REPORT, phone["issued_permissions"])
        self.moment += 60
        with self.sessions.begin() as session:   # the other ledger's owner revoked a phone of this person
            session.add(db.BudgetReceiptDeviceToken(
                id="elsewhere", owner="other", actor="owner", device_name="Phone", token_hmac="0" * 64,
                created_at=1, expires_at=2, hard_expires_at=3, sliding_written_at=1,
                revoked_at=self.moment, owner_revoked_at=self.moment,
            ))
            hard = session.get(db.BudgetReceiptDeviceToken, phone["token_id"]).hard_expires_at
        # The live phone goes on with its old limit, also if this very rotation cuts it down to presence.
        rotated = self.exchange(prior=phone["token"], presence_opt_in=True, extend_hard_ttl=True, **old)
        with mock.patch.object(device_token, "_resolve_exchange_target", return_value=("owner", None, frozenset())):
            rotated = self.exchange(
                prior=rotated["token"], presence_opt_in=True, extend_hard_ttl=True, presence_without_budget=True, **old,
            )
        self.assertEqual(rotated["issued_permissions"], [alarm.PERMISSION_REPORT])
        with self.sessions.begin() as session:
            row = session.get(db.BudgetReceiptDeviceToken, phone["token_id"])
            self.assertEqual(row.hard_expires_at, hard)
            row.expires_at = self.moment
        before = self.stored(phone)
        for label, extra in (("fresh", {}), ("ended", {"prior": rotated["token"], "renew": True})):
            with self.subTest(label), self.assertRaises(device_token.DeviceTokenError) as caught:
                self.exchange(presence_opt_in=True, **extra, **old)
            self.assertEqual((caught.exception.status, caught.exception.code), (401, "native_session_required"))
        self.assertEqual(self.stored(phone), before)
        self.assertIn("budget.view", self.exchange(name="Budget only", **old)["issued_permissions"])
        self.moment += 60
        new = {"jti": "new", **self.sign_in(self.moment)}
        renewed = self.exchange(prior=rotated["token"], renew=True, presence_opt_in=True, **new)
        self.assertIn(alarm.PERMISSION_REPORT, renewed["issued_permissions"])

    def stored(self, device):
        with self.sessions() as session:
            row = session.get(db.BudgetReceiptDeviceToken, device["token_id"])
            return row.token_hmac, row.issued_permissions, row.expires_at, row.renewed_to_id, row.revoked_at

    def test_an_owners_phone_that_only_reports_presence_is_no_new_budget_device(self):
        self.grant_presence("owner")
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter(
                db.PermissionGrant.username == "owner",
                db.PermissionGrant.permission_id.in_(authz.DEVICE_ELIGIBLE_PERMISSIONS),
            ).delete()
        with self.sessions() as session:
            self.assertEqual(authz.resolve_budget_target(session, "owner"), "owner")
        phone = self.exchange(presence_opt_in=True, **self.sign_in(self.moment))
        self.assertEqual((phone["owner"], phone["issued_permissions"]), ("owner", [alarm.PERMISSION_REPORT]))
        with self.sessions() as session:
            self.assertEqual(session.query(db.BudgetAnalyticsAudit).filter_by(subject_id=phone["token_id"]).count(), 0)

    def test_an_ended_or_revoked_token_gives_no_more_than_the_sign_in(self):
        session = self.sign_in(self.moment)
        phone = self.exchange(name="Phone", presence_opt_in=True, **session)
        renewal = {"prior": phone["token"], "presence_opt_in": True, "renew": True}
        self.moment += 60
        self.store.revoke("owner", phone["token_id"])
        with self.sessions.begin() as db_session:
            db_session.get(db.BudgetReceiptDeviceToken, phone["token_id"]).revoked_at = self.moment
        self.moment += 60
        with self.assertRaises(device_token.DeviceTokenError) as caught:
            self.exchange(**renewal, **session)   # a sign-in from before the revoke
        self.assertEqual((caught.exception.status, caught.exception.code), (401, "native_session_required"))
        session = self.sign_in(self.moment)
        renewed = self.exchange(**renewal, **session)
        self.assertEqual(renewed["issued_permissions"], self.exchange(**session)["issued_permissions"])
        self.assertNotIn("presence.report", renewed["issued_permissions"])
        # An ended phone needs a slot like a new one, for the budget and for presence.
        ended = self.exchange(name="Phone", presence_opt_in=True, **session)
        with self.sessions.begin() as db_session:
            db_session.get(db.BudgetReceiptDeviceToken, ended["token_id"]).expires_at = self.moment
        renewal["prior"] = ended["token"]
        for number in range(3):
            self.exchange(name=f"Tablet {number}", **session)
        with self.assertRaises(device_token.DeviceTokenError) as caught:
            self.exchange(**renewal, **session)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "device_token_limit_reached"))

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

    def enrolled(self):
        with self.sessions() as session:
            return sorted(session.scalars(select(db.AlarmPresence.device_id)))

    def test_several_phones_of_a_person_report_and_none_is_replaced(self):
        first = self.exchange(name="Phone 1", presence_opt_in=True)
        second = self.exchange(name="Phone 2", presence_opt_in=True)
        self.assertEqual(self.enrolled(), sorted([first["token_id"], second["token_id"]]))
        with self.sessions() as session:
            self.assertEqual([session.get(db.BudgetReceiptDeviceToken, device["token_id"]).presence_replaced_at
                              for device in (first, second)], [None, None])

    def test_a_phone_replaced_under_0_99_gets_presence_back_only_as_a_new_device(self):
        replaced = self.exchange(name="Phone", presence_opt_in=True)
        with self.sessions.begin() as session:  # as 0052 left it
            row = session.get(db.BudgetReceiptDeviceToken, replaced["token_id"])
            row.issued_permissions = json.dumps(sorted(set(replaced["issued_permissions"]) - {"presence.report"}))
            row.presence_replaced_at = self.moment
            session.delete(session.get(db.AlarmPresence, replaced["token_id"]))
        rotated = self.exchange(prior=replaced["token"], presence_opt_in=True)
        self.assertNotIn("presence.report", rotated["issued_permissions"])
        self.assertEqual(self.enrolled(), [])
        fresh = self.exchange(name="Phone", presence_opt_in=True)
        self.assertIn("presence.report", fresh["issued_permissions"])
        self.assertEqual(self.enrolled(), [fresh["token_id"]])

    def test_a_legacy_token_never_rotates_into_presence(self):
        legacy = self.store.redeem(self.store.issue_code("owner")["code"], "Vesta")
        exchanged = self.exchange(prior=legacy["token"], presence_opt_in=True)
        self.assertEqual(exchanged["token_id"], legacy["token_id"])
        self.assertNotIn("presence.report", exchanged["issued_permissions"])
        self.assertEqual(self.enrolled(), [])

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
                      if path.startswith("/api/budget/analytics/") and not path.endswith(("/categories", "/money"))
                      else None)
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

    async def test_presence_only_member_pairs_reports_pushes_renews_and_revokes_from_0_133_0(self):
        from hestia import alarm, api_contract

        store_sql.add_user("reporter", auth.hash_password("reporter password"), "viewer", path=self.path)
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
            session.add(db.PermissionGrant(username="reporter", permission_id=alarm.PERMISSION_REPORT))
            session.add(db.PermissionGrant(username="reporter", permission_id=alarm.PERMISSION_VIEW))
        login = await self.client.post("/api/login", json={
            "user": "reporter", "password": "reporter password", "bearer": True,
        })
        reporter_session = (await login.json())["token"]
        old_version = api_contract.ASSISTANT_MULTI_CHANNEL_VERSION_LABEL
        new_version = api_contract.PRESENCE_ONLY_EXCHANGE_VERSION_LABEL

        # Below 0.133.0 (or invalid header): features omit device_token_presence_only and exchange requires budget.
        f_bad = await (await self.client.get(
            "/api/auth/features", headers={"X-Hestia-Contract-Version": "not-a-version"},
        )).json()
        self.assertNotIn("device_token_presence_only", f_bad)
        f_073 = await (await self.client.get(
            "/api/auth/features",
            headers={
                "X-Hestia-Contract-Version": ".".join(
                    str(part) for part in api_contract.RECEIPT_DEVICE_TRANSACTION_SEARCH_VERSION
                ),
            },
        )).json()
        self.assertNotIn("receipt_device_evidence", f_073)
        f_old = await (await self.client.get(
            "/api/auth/features", headers={"X-Hestia-Contract-Version": old_version},
        )).json()
        self.assertNotIn("device_token_presence_only", f_old)
        f_new = await (await self.client.get(
            "/api/auth/features", headers={"X-Hestia-Contract-Version": new_version},
        )).json()
        api_contract.AuthFeatures.model_validate(f_new)
        self.assertIs(f_new["device_token_presence_only"], True)

        refused_old = await self.client.post(
            device_token.EXCHANGE_PATH,
            json={"device_name": "Reporter phone", "presence_opt_in": True},
            headers={"Authorization": f"Bearer {reporter_session}", "X-Hestia-Contract-Version": old_version},
        )
        self.assertEqual(refused_old.status, 403)
        self.assertEqual(await refused_old.json(), {"error": {"code": "budget_forbidden"}})

        # Without presence_opt_in, a non-budget account still gets 403 at 0.133.0.
        no_opt_in = await self.client.post(
            device_token.EXCHANGE_PATH,
            json={"device_name": "Reporter phone"},
            headers={"Authorization": f"Bearer {reporter_session}", "X-Hestia-Contract-Version": new_version},
        )
        self.assertEqual(no_opt_in.status, 403)

        # A foreign non-device grant (household.view alone) must never leak that foreign owner on a 0.133.0 presence token.
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(
                username="reporter", permission_id="household.view", target_owner="owner",
            ))

        # At 0.133.0 with presence_opt_in=True: self-bound presence-only credential issued with zero budget audit rows.
        paired_resp = await self.client.post(
            device_token.EXCHANGE_PATH,
            json={"device_name": "Reporter phone", "presence_opt_in": True},
            headers={"Authorization": f"Bearer {reporter_session}", "X-Hestia-Contract-Version": new_version},
        )
        self.assertEqual(paired_resp.status, 200, await paired_resp.text())
        paired = await paired_resp.json()
        api_contract.AuthDeviceTokenResult.model_validate(paired)
        self.assertEqual(paired["actor"], "reporter")
        self.assertEqual(paired["owner"], "reporter")
        self.assertEqual(paired["owner_key"], device_token.owner_key(self.secret, "reporter"))
        self.assertEqual(paired["scope"], "receipts")
        self.assertEqual(paired["issued_permissions"], [alarm.PERMISSION_REPORT])
        with self.sessions() as session:
            audits = session.scalar(select(func.count()).select_from(db.BudgetAnalyticsAudit))
            self.assertEqual(audits, 0)

        # Self-bound presence token reports presence, registers alarm push, and is denied every budget/receipt route.
        device_headers = {"Authorization": "Bearer " + paired["token"], "X-Hestia-Contract-Version": new_version}
        pres = await self.client.post(alarm.PATH_PRESENCE, json={"state": "away"}, headers=device_headers)
        self.assertEqual(pres.status, 200, await pres.text())
        push = await self.client.post(
            api_contract.ALARM_PUSH_PATH,
            json={"provider": "fcm", "device_install_id": paired["token_id"], "token": "synthetic-fcm-token-0185"},
            headers=device_headers,
        )
        self.assertEqual(push.status, 200, await push.text())
        unpush = await self.client.delete(
            api_contract.ALARM_PUSH_PATH,
            json={"device_install_id": paired["token_id"]},
            headers=device_headers,
        )
        self.assertEqual(unpush.status, 200, await unpush.text())
        for method, path, body in (
            ("GET", "/api/budget/status", None),
            ("POST", device_token.PARSE_PATH, {"text": "Synthetic shop\nSUMA PLN 1,00"}),
        ):
            denied = await self.client.request(method, path, json=body, headers=device_headers)
            self.assertEqual(denied.status, 403)

        # Live rotation at 0.133.0 keeps token_id, resets hard_expires_at, and writes zero budget audit rows.
        with self.sessions.begin() as session:
            row = session.get(db.BudgetReceiptDeviceToken, paired["token_id"])
            row.hard_expires_at -= 86400
            shrunk_hard = row.hard_expires_at
        rotated_resp = await self.client.post(
            device_token.EXCHANGE_PATH,
            json={"device_name": "Reporter phone", "prior_token": paired["token"], "presence_opt_in": True},
            headers={"Authorization": f"Bearer {reporter_session}", "X-Hestia-Contract-Version": new_version},
        )
        self.assertEqual(rotated_resp.status, 200, await rotated_resp.text())
        rotated = await rotated_resp.json()
        self.assertEqual(rotated["token_id"], paired["token_id"])
        with self.sessions() as session:
            self.assertGreater(
                session.get(db.BudgetReceiptDeviceToken, rotated["token_id"]).hard_expires_at, shrunk_hard,
            )
            self.assertEqual(session.scalar(select(func.count()).select_from(db.BudgetAnalyticsAudit)), 0)

        # Ended renewal + lost-answer retry + opt-out drop all work without a budget target.
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, rotated["token_id"]).expires_at = web._now() - 1
        renewed_resp = await self.client.post(
            device_token.EXCHANGE_PATH,
            json={"device_name": "Reporter phone", "prior_token": rotated["token"], "presence_opt_in": True},
            headers={"Authorization": f"Bearer {reporter_session}", "X-Hestia-Contract-Version": new_version},
        )
        self.assertEqual(renewed_resp.status, 200, await renewed_resp.text())
        renewed = await renewed_resp.json()
        self.assertNotEqual(renewed["token_id"], rotated["token_id"])
        retried_resp = await self.client.post(
            device_token.EXCHANGE_PATH,
            json={"device_name": "Reporter phone", "prior_token": rotated["token"], "presence_opt_in": True},
            headers={"Authorization": f"Bearer {reporter_session}", "X-Hestia-Contract-Version": new_version},
        )
        self.assertEqual(retried_resp.status, 200, await retried_resp.text())
        retried = await retried_resp.json()
        self.assertEqual(retried["token_id"], renewed["token_id"])
        # Opting out on the ended token drops the unused successor and answers 403 budget_forbidden.
        opt_out_resp = await self.client.post(
            device_token.EXCHANGE_PATH,
            json={"device_name": "Reporter phone", "prior_token": rotated["token"], "presence_opt_in": False},
            headers={"Authorization": f"Bearer {reporter_session}", "X-Hestia-Contract-Version": new_version},
        )
        self.assertEqual(opt_out_resp.status, 403)
        with self.sessions() as session:
            self.assertIsNotNone(session.get(db.BudgetReceiptDeviceToken, retried["token_id"]).revoked_at)
            self.assertIsNone(session.get(db.AlarmPresence, retried["token_id"]))

        # Even with budget HTTP and receipts disabled, 0.133.0 advertises exchange, issues presence-only, and self-revokes.
        with mock.patch.dict(os.environ, {"HESTIA_BUDGET_HTTP_ENABLED": "0", "HESTIA_BUDGET_RECEIPTS_ENABLED": "0"}):
            f_no_budget = await (await self.client.get(
                "/api/auth/features", headers={"X-Hestia-Contract-Version": new_version},
            )).json()
            api_contract.AuthFeatures.model_validate(f_no_budget)
            self.assertIn("device_exchange", f_no_budget["features"])
            self.assertNotIn("budget_native_read", f_no_budget["features"])
            self.assertIs(f_no_budget["device_token_presence_only"], True)
            self.assertIs(f_no_budget["device_token_renewal"], True)
            self.assertIs(f_no_budget["device_token_renewal_retry"], True)
            self.assertIs(f_no_budget["device_token_hard_ttl_renewal"], True)

            alarm_only_resp = await self.client.post(
                device_token.EXCHANGE_PATH,
                json={"device_name": "Alarm-only phone", "presence_opt_in": True},
                headers={"Authorization": f"Bearer {reporter_session}", "X-Hestia-Contract-Version": new_version},
            )
            self.assertEqual(alarm_only_resp.status, 200, await alarm_only_resp.text())
            alarm_only = await alarm_only_resp.json()
            self.assertEqual(alarm_only["issued_permissions"], [alarm.PERMISSION_REPORT])
            # Browser device endpoints stay 404 while disabled, whereas hdt1 self-revoke succeeds with 200.
            unauth_revoke = await self.client.post(device_token.REVOKE_PATH, json={"token_id": alarm_only["token_id"]})
            self.assertEqual(unauth_revoke.status, 404)
            self_revoke = await self.client.post(
                device_token.REVOKE_PATH,
                json={"token_id": alarm_only["token_id"]},
                headers={"Authorization": "Bearer " + alarm_only["token"], "X-Hestia-Contract-Version": new_version},
            )
            self.assertEqual(self_revoke.status, 200, await self_revoke.text())
            self.assertEqual(await self_revoke.json(), {"ok": True, "presence_kept": False})
            with self.sessions() as session:
                self.assertIsNotNone(session.get(db.BudgetReceiptDeviceToken, alarm_only["token_id"]).revoked_at)
                self.assertEqual(session.scalar(select(func.count()).select_from(db.BudgetAnalyticsAudit)), 0)

            # A budget owner's revoke bars a new reporting phone without any budget too, and the refusal writes nothing.
            with self.sessions.begin() as session:
                session.get(db.User, "owner").budget_owner = True
                session.add(db.BudgetReceiptDeviceToken(
                    id="00000000-0000-4000-8000-000000000736", owner="owner", actor="reporter", device_name="Old phone",
                    token_hmac="0" * 64, created_at=1, expires_at=2, hard_expires_at=3, sliding_written_at=1,
                ))
            device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=self.secret).revoke(
                "owner", "00000000-0000-4000-8000-000000000736",
            )

            def written():
                with self.sessions() as session:
                    return [session.scalar(select(func.count()).select_from(table)) for table in (
                        db.BudgetReceiptDeviceToken, db.AlarmPresence, db.BudgetAnalyticsAudit, db.Audit,
                    )]

            before = written()
            barred = await self.client.post(
                device_token.EXCHANGE_PATH,
                json={"device_name": "Alarm-only phone", "presence_opt_in": True},
                headers={"Authorization": f"Bearer {reporter_session}", "X-Hestia-Contract-Version": new_version},
            )
            self.assertEqual(barred.status, 401)
            self.assertEqual((await barred.json())["error"]["code"], "native_session_required")
            self.assertEqual(written(), before)

    async def test_presence_only_transitions_across_delegated_budget_grant_changes(self):
        from hestia import alarm

        store = device_token.DeviceTokenStore(
            self.sessions, clock=lambda: 1_700_000_000.0, session_secret=self.secret,
        )
        store_sql.add_user("member", auth.hash_password("member password"), "viewer", path=self.path)
        store_sql.add_user("second_owner", auth.hash_password("second password"), "viewer", path=self.path)
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
            session.get(db.User, "second_owner").budget_owner = True
            session.add(db.PermissionGrant(username="member", permission_id=alarm.PERMISSION_REPORT))

        flags = {
            "delegated": True, "edit": True, "presence_opt_in": True,
            "renew": True, "retry_renewal": True, "extend_hard_ttl": True, "presence_without_budget": True,
        }
        # 1. Self-bound presence-only phone rotates cleanly in place after member later receives delegated budget access,
        #    and renews onto the delegated budget once expired.
        self_bound = store.exchange("member", "Phone", generation=0, jti="j1", **flags)
        self.assertEqual((self_bound["owner"], self_bound["issued_permissions"]), ("member", [alarm.PERMISSION_REPORT]))
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="member", permission_id="budget.view", target_owner="owner"))
        rotated = store.exchange("member", "Phone", self_bound["token"], generation=0, jti="j1", **flags)
        self.assertEqual((rotated["token_id"], rotated["owner"], rotated["issued_permissions"]),
                         (self_bound["token_id"], "member", [alarm.PERMISSION_REPORT]))
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, rotated["token_id"]).expires_at = 1_699_999_999.0
        upgraded = store.exchange("member", "Phone", rotated["token"], generation=0, jti="j1", **flags)
        self.assertEqual(upgraded["owner"], "owner")
        self.assertEqual(upgraded["issued_permissions"], sorted(["budget.view", alarm.PERMISSION_REPORT]))

        # Cross-ledger non-presence-only budget token is still refused with 409 device_token_prior_invalid.
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(username="member", target_owner="owner").delete()
            session.add(db.PermissionGrant(username="member", permission_id="budget.view", target_owner="second_owner"))
        with self.assertRaises(device_token.DeviceTokenError) as cross_ledger:
            store.exchange("member", "Phone", upgraded["token"], generation=0, jti="j1", **flags)
        self.assertEqual((cross_ledger.exception.status, cross_ledger.exception.code), (409, "device_token_prior_invalid"))

        # 2. Live rotation or lost-renewal retry after losing delegated budget grants re-binds the slot to actor
        #    (self-bound presence-only, isolated from the former budget owner), and an owner-revoked kept-presence
        #    token rotated after losing budget grants preserves owner_revoked_at via a revoked tombstone row.
        live_delegated = store.exchange("member", "Phone Live", generation=0, jti="j_live", **flags)
        self.assertEqual(live_delegated["owner"], "second_owner")
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(username="member", target_owner="second_owner").delete()
        live_rebound = store.exchange(
            "member", "Phone Live", live_delegated["token"], generation=0, jti="j_live", **flags,
        )
        self.assertEqual(
            (live_rebound["token_id"], live_rebound["owner"], live_rebound["issued_permissions"]),
            (live_delegated["token_id"], "member", [alarm.PERMISSION_REPORT]),
        )
        self.assertEqual(live_rebound["owner_key"], device_token.owner_key(self.secret, "member"))
        with self.sessions.begin() as session:
            device_token.revoke_owner_tokens(session, "second_owner", moment=1_700_000_000.0)
        self.assertEqual(store.identify(live_rebound["token"], slide=False)["status"], "ok")
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="member", permission_id="budget.view", target_owner="second_owner"))

        delegated_phone = store.exchange("member", "Phone 2", generation=0, jti="j2", **flags)
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, delegated_phone["token_id"]).expires_at = 1_699_999_999.0
        lost_successor = store.exchange("member", "Phone 2", delegated_phone["token"], generation=0, jti="j2", **flags)
        self.assertEqual(lost_successor["owner"], "second_owner")
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(username="member", target_owner="second_owner").delete()
        # Below 0.133.0, without budget grants the retry cannot run; at 0.133.0 it rotates lost_successor to self-bound presence-only.
        retried_after_drop = store.exchange("member", "Phone 2", delegated_phone["token"], generation=0, jti="j2", **flags)
        self.assertEqual(retried_after_drop["token_id"], lost_successor["token_id"])
        self.assertEqual(retried_after_drop["owner"], "member")
        self.assertEqual(retried_after_drop["issued_permissions"], [alarm.PERMISSION_REPORT])
        # If the delegated grant is restored before the phone receives the self-bound retry answer, a further 0.133.0 retry
        # still rotates the unused self-bound presence-only successor in place (keeping presence and avoiding an orphan slot),
        # and an opt-out retry drops and revokes that successor instead of leaving it enrolled.
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="member", permission_id="budget.view", target_owner="second_owner"))
        pre_0_133 = {**flags, "presence_without_budget": False}
        retried_after_restore = store.exchange("member", "Phone 2", delegated_phone["token"], generation=0, jti="j2", **flags)
        self.assertEqual(
            (retried_after_restore["token_id"], retried_after_restore["owner"], retried_after_restore["issued_permissions"]),
            (lost_successor["token_id"], "member", [alarm.PERMISSION_REPORT]),
        )
        # Under < 0.133.0 (presence_without_budget=False), cross-owner self-bound successor reuse is not enabled.
        legacy_restore_retry = store.exchange(
            "member", "Phone 2", delegated_phone["token"], generation=0, jti="j2", **pre_0_133,
        )
        self.assertNotEqual(legacy_restore_retry["token_id"], lost_successor["token_id"])
        self.assertEqual(legacy_restore_retry["issued_permissions"], ["budget.view"])
        # Opting out of presence after grant restoration drops and revokes the unused self-bound successor before 403.
        with self.assertRaises(device_token.DeviceTokenError) as opt_out_restored:
            store.exchange(
                "member", "Phone 2", delegated_phone["token"], generation=0, jti="j2",
                **{**flags, "presence_opt_in": False},
            )
        self.assertEqual((opt_out_restored.exception.status, opt_out_restored.exception.code), (403, "budget_forbidden"))
        with self.sessions.begin() as session:
            self.assertIsNotNone(session.get(db.BudgetReceiptDeviceToken, lost_successor["token_id"]).revoked_at)
            self.assertIsNone(session.get(db.BudgetReceiptDeviceToken, delegated_phone["token_id"]).renewed_to_id)
            session.query(db.PermissionGrant).filter_by(username="member", target_owner="second_owner").delete()
        # Re-create an unused presence-only successor so we can verify both non-presence-only and foreign-owner rejection.
        fresh_ended = store.exchange("member", "Phone 2c", generation=0, jti="j2c", **flags)
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, fresh_ended["token_id"]).expires_at = 1_699_999_999.0
        rebound_unused = store.exchange("member", "Phone 2c", fresh_ended["token"], generation=0, jti="j2c", **flags)
        # A non-presence-only token owned by actor or a token owned by another user is never reused across ledgers.
        # Clear presence on the expired predecessor (matching a real completed renewal) so _classify_prior_exchange
        # enters _unused_renewal_successor for both negative subcases instead of returning early.
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="member", permission_id="budget.view", target_owner="owner"))
        owner_phone = store.exchange("member", "Phone 2b", generation=0, jti="j2b", **flags)
        with self.sessions.begin() as session:
            ended_owner_phone = session.get(db.BudgetReceiptDeviceToken, owner_phone["token_id"])
            ended_owner_phone.expires_at = 1_699_999_999.0
            ended_owner_phone.issued_permissions = '["budget.view"]'
            ended_owner_phone.renewed_to_id = rebound_unused["token_id"]
            rebound_row = session.get(db.BudgetReceiptDeviceToken, rebound_unused["token_id"])
            rebound_row.issued_permissions = '["alarm.presence.report", "budget.view"]'
        with mock.patch.object(
            device_token, "_unused_renewal_successor", wraps=device_token._unused_renewal_successor,
        ) as spy_successor:
            not_reused_budget = store.exchange("member", "Phone 2b", owner_phone["token"], generation=0, jti="j2b", **flags)
        spy_successor.assert_called_once()
        self.assertNotEqual(not_reused_budget["token_id"], rebound_unused["token_id"])
        with self.sessions.begin() as session:
            ended_owner_phone = session.get(db.BudgetReceiptDeviceToken, owner_phone["token_id"])
            ended_owner_phone.renewed_to_id = rebound_unused["token_id"]
            rebound_row = session.get(db.BudgetReceiptDeviceToken, rebound_unused["token_id"])
            rebound_row.issued_permissions = '["alarm.presence.report"]'
            rebound_row.owner = "second_owner"
        with mock.patch.object(
            device_token, "_unused_renewal_successor", wraps=device_token._unused_renewal_successor,
        ) as spy_successor:
            not_reused = store.exchange("member", "Phone 2b", owner_phone["token"], generation=0, jti="j2b", **flags)
        spy_successor.assert_called_once()
        self.assertNotEqual(not_reused["token_id"], rebound_unused["token_id"])

        # Owner-revoked kept-presence device rotated with pre-revoke session after losing budget grants does not extend hard TTL,
        # re-binds to actor, and leaves a revoked tombstone preserving owner_revoked_at for second_owner.
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(username="member", target_owner="owner").delete()
            session.add(db.PermissionGrant(username="member", permission_id="budget.view", target_owner="second_owner"))
        pre_revoke_exp = 1_700_000_000.0 + auth.SESSION_TTL
        kept_phone = store.exchange(
            "member", "Phone 3", generation=0, jti="j3", session_expires_at=pre_revoke_exp, **flags,
        )
        revoked = store.revoke("second_owner", kept_phone["token_id"])  # lacks alarm.control -> presence_kept=True
        self.assertIs(revoked["presence_kept"], True)
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(username="member", target_owner="second_owner").delete()
            row = session.get(db.BudgetReceiptDeviceToken, kept_phone["token_id"])
            row.hard_expires_at -= 86400
            capped_hard = row.hard_expires_at
        rotated_barred = store.exchange(
            "member", "Phone 3", kept_phone["token"], generation=0, jti="j3",
            session_expires_at=pre_revoke_exp, **flags,
        )
        self.assertEqual((rotated_barred["token_id"], rotated_barred["owner"]), (kept_phone["token_id"], "member"))
        self.assertEqual(store.identify(kept_phone["token"], slide=False)["status"], "revoked")
        with self.sessions() as session:
            rebound_row = session.get(db.BudgetReceiptDeviceToken, rotated_barred["token_id"])
            self.assertEqual(rebound_row.hard_expires_at, capped_hard)
            self.assertIsNone(rebound_row.owner_revoked_at)
        # A second rotation sees only the member's own ledger, but the same sign-in still moves no limit (#736).
        rotated_again = store.exchange(
            "member", "Phone 3", rotated_barred["token"], generation=0, jti="j3",
            session_expires_at=pre_revoke_exp, **flags,
        )
        self.assertEqual(rotated_again["token_id"], kept_phone["token_id"])
        with self.sessions() as session:
            self.assertEqual(
                session.get(db.BudgetReceiptDeviceToken, rotated_again["token_id"]).hard_expires_at, capped_hard,
            )
        # A sign-in from after the revoke starts the limit anew.
        rotated_later = store.exchange(
            "member", "Phone 3", rotated_again["token"], generation=0, jti="j4",
            session_expires_at=pre_revoke_exp + 1, **flags,
        )
        with self.sessions() as session:
            self.assertEqual(
                session.get(db.BudgetReceiptDeviceToken, rotated_later["token_id"]).hard_expires_at,
                1_700_000_000.0 + device_token.HARD_TTL,
            )
        # Re-granting second_owner budget still bars the pre-revoke session from minting a fresh budget device on second_owner.
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="member", permission_id="budget.view", target_owner="second_owner"))
        with self.assertRaises(device_token.DeviceTokenError) as still_barred:
            store.exchange("member", "Phone 4", generation=0, jti="j3", session_expires_at=pre_revoke_exp, **flags)
        self.assertEqual((still_barred.exception.status, still_barred.exception.code), (401, "native_session_required"))

    async def test_opt_out_drops_unused_presence_successor_across_owners_and_when_barred(self):
        from hestia import alarm

        now = 1_700_000_000.0
        store = device_token.DeviceTokenStore(self.sessions, clock=lambda: now, session_secret=self.secret)
        store_sql.add_user("member", auth.hash_password("member password"), "viewer", path=self.path)
        store_sql.add_user("second_owner", auth.hash_password("second password"), "viewer", path=self.path)
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
            session.get(db.User, "second_owner").budget_owner = True
            session.add(db.PermissionGrant(username="member", permission_id=alarm.PERMISSION_REPORT))
            session.add(db.PermissionGrant(username="member", permission_id="budget.view", target_owner="second_owner"))

        flags = {
            "delegated": True, "edit": True, "presence_opt_in": True,
            "renew": True, "retry_renewal": True, "extend_hard_ttl": True, "presence_without_budget": True,
        }
        opt_out = {**flags, "presence_opt_in": False}
        # 1. Ended Owner A token -> lost renewal creates member-owned presence-only successor -> member joins Owner B.
        prior_a = store.exchange("member", "Phone A", generation=0, jti="ja", **flags)
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, prior_a["token_id"]).expires_at = now - 1
            session.query(db.PermissionGrant).filter_by(username="member", target_owner="second_owner").delete()
        successor_self = store.exchange("member", "Phone A", prior_a["token"], generation=0, jti="ja", **flags)
        self.assertEqual((successor_self["owner"], successor_self["issued_permissions"]), ("member", [alarm.PERMISSION_REPORT]))
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="member", permission_id="budget.view", target_owner="owner"))
        with self.assertRaises(device_token.DeviceTokenError) as dropped:
            store.exchange("member", "Phone A", prior_a["token"], generation=0, jti="ja", **opt_out)
        self.assertEqual((dropped.exception.status, dropped.exception.code), (403, "budget_forbidden"))
        with self.sessions() as session:
            self.assertIsNotNone(session.get(db.BudgetReceiptDeviceToken, successor_self["token_id"]).revoked_at)
            self.assertIsNone(session.get(db.BudgetReceiptDeviceToken, prior_a["token_id"]).renewed_to_id)

        # Negative guards: ended cross-owner prior without an unused successor, and live cross-owner prior, stay 409.
        with self.assertRaises(device_token.DeviceTokenError) as no_succ:
            store.exchange("member", "Phone A", prior_a["token"], generation=0, jti="ja", **opt_out)
        self.assertEqual((no_succ.exception.status, no_succ.exception.code), (409, "device_token_prior_invalid"))
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(username="member", target_owner="owner").delete()
            session.add(db.PermissionGrant(username="member", permission_id="budget.view", target_owner="second_owner"))
        live_a = store.exchange("member", "Phone A Live", generation=0, jti="jal", **flags)
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(username="member", target_owner="second_owner").delete()
            session.add(db.PermissionGrant(username="member", permission_id="budget.view", target_owner="owner"))
        with self.assertRaises(device_token.DeviceTokenError) as live_refused:
            store.exchange("member", "Phone A Live", live_a["token"], generation=0, jti="jal", **opt_out)
        self.assertEqual((live_refused.exception.status, live_refused.exception.code), (409, "device_token_prior_invalid"))

        # 2. Barred pre-revoke session opting out of an ended token drops and revokes its unused successor.
        phone_b = store.exchange("member", "Phone B", generation=0, jti="jb", session_expires_at=int(now + 3600), **flags)
        other_b = store.exchange("member", "Phone B2", generation=0, jti="jb2", session_expires_at=int(now + 3600), **flags)
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, phone_b["token_id"]).expires_at = now - 1
        succ_b = store.exchange("member", "Phone B", phone_b["token"], generation=0, jti="jb",
                                session_expires_at=int(now + 3600), **flags)
        store.revoke("owner", other_b["token_id"])
        with self.assertRaises(device_token.DeviceTokenError) as barred_opt_out:
            store.exchange("member", "Phone B", phone_b["token"], generation=0, jti="jb",
                           session_expires_at=int(now + 3600), **opt_out)
        self.assertEqual((barred_opt_out.exception.status, barred_opt_out.exception.code), (403, "budget_forbidden"))
        with self.sessions() as session:
            succ_row = session.get(db.BudgetReceiptDeviceToken, succ_b["token_id"])
            self.assertEqual(json.loads(succ_row.issued_permissions), ["budget.view"])
            self.assertFalse(alarm.is_enrolled(session, succ_b["token_id"]))
            self.assertIsNone(session.get(db.BudgetReceiptDeviceToken, phone_b["token_id"]).renewed_to_id)


if __name__ == "__main__":
    unittest.main()
