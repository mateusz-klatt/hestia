"""#408 PR2: v2 envelopes accept an optional ``jti`` and a revoked ``jti`` is refused everywhere.

Production mints a random ``jti`` since PR3, so these tests re-sign a normally minted envelope with a
chosen ``jti``, or without one for a pre-PR3 session (test-only helper below). All users, secrets and ids
are synthetic.
"""
import asyncio
import hashlib
import hmac
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from hestia import auth, auth_qr, authz, db, proxy, store_sql, web
from hestia.budget import device_token
from tests.app_startup import quiet_startup

_SECRET = b"revocation-check-secret"
_DROP = object()


def _jti(fill: int) -> str:
    return auth._b64u_encode(bytes([fill]) * auth.SESSION_JTI_BYTES)


def _resign(token: str, secret: bytes = _SECRET, **changes) -> str:
    """Test-only: re-sign a v2 envelope after changing (or, with ``_DROP``, removing) payload fields."""
    _, payload_b64, _ = token.split(".")
    data = json.loads(auth._b64u_decode(payload_b64))
    for key, value in changes.items():
        if value is _DROP:
            data.pop(key, None)
        else:
            data[key] = value
    payload = auth._b64u_encode(json.dumps(data, separators=(",", ":")).encode("utf-8"))
    mac = hmac.new(secret, auth._V2_MAC_PREFIX + payload.encode("ascii"), hashlib.sha256).digest()
    return f"v2.{payload}.{auth._b64u_encode(mac)}"


def _v2(username="owner", *, purpose=auth.SESSION_PURPOSE_NATIVE, jti=None, generation=0, now=None, ttl=None):
    kwargs = {} if ttl is None else {"ttl": ttl}
    token = auth.make_session(
        username, now=web._now() if now is None else now, secret=_SECRET,
        generation=generation, purpose=purpose, **kwargs,
    )
    return _resign(token, jti=_DROP if jti is None else jti)


class EnvelopeJtiTests(unittest.TestCase):
    def test_jti_less_v2_and_v1_decode_unchanged(self):
        envelope = auth.decode_session(_v2(now=100.0), now=101.0, secret=_SECRET)
        self.assertEqual((envelope.version, envelope.jti), (2, None))
        legacy = auth.decode_session(auth.make_session("owner", now=100.0, secret=_SECRET), now=101.0, secret=_SECRET)
        self.assertEqual((legacy.version, legacy.username, legacy.jti), (1, "owner", None))

    def test_valid_jti_round_trips(self):
        jti = _jti(1)
        envelope = auth.decode_session(_v2(jti=jti, now=100.0), now=101.0, secret=_SECRET)
        self.assertEqual((envelope.username, envelope.version, envelope.jti), ("owner", 2, jti))

    def test_malformed_jti_rejects_the_envelope(self):
        canonical = _jti(1)
        cases = {
            "int": 7,
            "null": None,
            "short": canonical[:21],
            "long": canonical + "A",
            "padded": canonical[:20] + "==",
            "bad alphabet": canonical[:21] + "+",
            "non-canonical tail": canonical[:21] + "x",
            "non-ascii": canonical[:21] + "é",
            "empty": "",
        }
        for name, value in cases.items():
            with self.subTest(name=name):
                token = _v2(jti=value, now=100.0) if value is not None else _resign(_v2(now=100.0), jti=None)
                self.assertIsNone(auth.decode_session(token, now=101.0, secret=_SECRET))

    def test_is_session_jti(self):
        self.assertTrue(auth.is_session_jti(_jti(255)))
        for value in (None, 1, b"A" * 22, "A" * 21, "A" * 23, "A" * 21 + "=", "A" * 21 + "B"):
            with self.subTest(value=value):
                self.assertFalse(auth.is_session_jti(value))

    def test_unknown_fields_and_mac_still_strict(self):
        self.assertIsNone(auth.decode_session(
            _resign(_v2(now=100.0), jti=_jti(1), extra=1), now=101.0, secret=_SECRET,
        ))
        self.assertIsNone(auth.decode_session(
            _resign(_v2(now=100.0), purpose=_DROP, jti=_jti(1)), now=101.0, secret=_SECRET,
        ))
        # Adding or stripping a jti without the secret breaks the MAC.
        plain = _v2(now=100.0)
        added = _resign(plain, secret=b"attacker", jti=_jti(1))
        self.assertIsNone(auth.decode_session(added, now=101.0, secret=_SECRET))
        stripped = _resign(_v2(jti=_jti(1), now=100.0), secret=b"attacker", jti=_DROP)
        self.assertIsNone(auth.decode_session(stripped, now=101.0, secret=_SECRET))
        # Splicing a jti-bearing payload under a jti-less MAC fails too.
        _, jti_payload, _ = _v2(jti=_jti(1), now=100.0).split(".")
        _, _, plain_mac = plain.split(".")
        self.assertIsNone(auth.decode_session(f"v2.{jti_payload}.{plain_mac}", now=101.0, secret=_SECRET))


class _SqliteCase(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(self._dir.name) / "revocation.db"
        env = mock.patch.dict(os.environ, {"HESTIA_PERSIST": "sqlite", "HESTIA_DB": str(self.path)})
        env.start()
        self.addCleanup(env.stop)
        self.engine, self.sessions = db.init_db(self.path)
        store_sql.cutover_users(self.engine, {"owner": "h-owner", "member": "h-member"})

    def revoke(self, jti, username="owner"):
        with self.sessions.begin() as session:
            session.add(db.AuthSessionRevocation(
                jti=jti, username=username, expires_at=4_000_000_000, revoked_at=1.0,
            ))


class RevocationStoreTests(_SqliteCase):
    def test_is_session_revoked_in_read_and_write_sessions(self):
        self.revoke(_jti(1))
        with self.sessions() as session:
            self.assertFalse(store_sql.is_session_revoked(session, None))
            self.assertFalse(store_sql.is_session_revoked(session, _jti(2)))
            self.assertTrue(store_sql.is_session_revoked(session, _jti(1)))
        with self.sessions.begin() as session:   # also usable inside a write transaction (#410 helper)
            self.assertTrue(store_sql.is_session_revoked(session, _jti(1)))

    def test_load_auth_state_reports_revoked_only_for_that_jti_in_v2_phase(self):
        self.revoke(_jti(1), username="owner")
        with mock.patch.object(store_sql, "is_session_revoked", wraps=store_sql.is_session_revoked) as lookup:
            legacy = store_sql.load_auth_state("owner", jti=_jti(1))
        self.assertFalse(legacy.revoked)
        lookup.assert_not_called()            # legacy phase: no lookup at all
        store_sql.activate_sessions_v2(path=self.path)
        self.assertTrue(store_sql.load_auth_state("owner", jti=_jti(1)).revoked)
        self.assertFalse(store_sql.load_auth_state("owner", jti=_jti(2)).revoked)
        self.assertFalse(store_sql.load_auth_state("owner").revoked)
        # User A's revoked row never affects user B's sessions.
        self.assertFalse(store_sql.load_auth_state("member", jti=_jti(3)).revoked)
        self.assertTrue(store_sql.load_auth_state("member").enabled)

    def test_lookup_runs_in_the_auth_state_snapshot(self):
        store_sql.activate_sessions_v2(path=self.path)
        real_phase = authz.require_supported_policy_phase
        real_lookup = store_sql.is_session_revoked
        seen = {"phase": [], "lookup": []}

        def interleave(session):
            seen["phase"].append(session)
            result = real_phase(session)
            if len(seen["phase"]) == 1:
                self.revoke(_jti(4))           # committed by another connection mid-snapshot
            return result

        def lookup(session, jti):
            seen["lookup"].append(session)
            return real_lookup(session, jti)

        with mock.patch("hestia.authz.require_supported_policy_phase", side_effect=interleave), \
             mock.patch.object(store_sql, "is_session_revoked", side_effect=lookup):
            first = store_sql.load_auth_state("owner", jti=_jti(4))
            second = store_sql.load_auth_state("owner", jti=_jti(4))
        self.assertFalse(first.revoked)        # the snapshot predates the concurrent revoke
        self.assertTrue(second.revoked)
        self.assertIs(seen["lookup"][0], seen["phase"][0])
        self.assertIs(seen["lookup"][1], seen["phase"][1])

    def test_unsupported_phase_still_raises(self):
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key="auth_session_phase", value="future"))
        with self.assertRaises(store_sql.SessionPhaseUnsupported):
            store_sql.load_auth_state("owner", jti=_jti(1))


class RevocationWebTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(self._dir.name) / "revocation-web.db"
        env = mock.patch.dict(os.environ, {
            "HESTIA_PERSIST": "sqlite", "HESTIA_DB": str(self.path),
            "HESTIA_BUDGET_HTTP_ENABLED": "1", "HESTIA_BUDGET_RECEIPTS_ENABLED": "1",
            "HESTIA_PUBLIC_ORIGIN": "https://hestia.example",
        })
        env.start()
        self.addCleanup(env.stop)
        for patch in (mock.patch.object(web, "_AUTH_ENABLED", True),
                      mock.patch.object(web, "_SESSION_SECRET", _SECRET)):
            patch.start()
            self.addCleanup(patch.stop)
        engine, self.sessions = db.init_db(self.path)
        store_sql.cutover_users(engine, {"owner": "h-owner", "member": "h-member"})
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.activate_sessions_v2(path=self.path)
        device_token.reset_limits()
        self.addCleanup(device_token.reset_limits)
        app = web.make_app(SimpleNamespace(audit_engine=None))
        app[web._RT_KEY].event_bus = proxy.EventBus()
        self.client = TestClient(TestServer(app))
        with quiet_startup():
            await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def revoke(self, jti, username="owner"):
        with self.sessions.begin() as session:
            session.add(db.AuthSessionRevocation(
                jti=jti, username=username, expires_at=4_000_000_000, revoked_at=1.0,
            ))

    @staticmethod
    def _carrier(token, purpose):
        if purpose == auth.SESSION_PURPOSE_BROWSER:
            return {"Cookie": f"hestia_session={token}", "Origin": "https://hestia.example"}
        return {"Authorization": f"Bearer {token}"}

    async def _call(self, path, token, purpose):
        headers = self._carrier(token, purpose)
        if path == "/api/whoami":
            response = await self.client.get(path, headers=headers)
        elif path == auth_qr.CODE_PATH:
            response = await self.client.post(path, json={"origin": "https://hestia.example"}, headers=headers)
        else:
            response = await self.client.post(path, json={"device_name": "Synthetic"}, headers=headers)
        return response.status, await response.read(), response.headers.get("Cache-Control")

    async def test_revoked_jti_gets_the_identical_401_on_every_path(self):
        expired_now = web._now() - 120
        routes = (
            ("/api/whoami", auth.SESSION_PURPOSE_NATIVE),
            ("/api/whoami", auth.SESSION_PURPOSE_BROWSER),
            (auth_qr.CODE_PATH, auth.SESSION_PURPOSE_BROWSER),
            (device_token.EXCHANGE_PATH, auth.SESSION_PURPOSE_NATIVE),
        )
        for index, (path, purpose) in enumerate(routes, start=1):
            with self.subTest(path=path, purpose=purpose):
                live = _jti(index)
                ok_status, ok_body, _ = await self._call(path, _v2(purpose=purpose, jti=live), purpose)
                self.assertEqual(ok_status, 200, ok_body)
                legacy_status, _, _ = await self._call(path, _v2(purpose=purpose), purpose)
                self.assertEqual(legacy_status, 200)
                revoked_jti = _jti(100 + index)
                self.revoke(revoked_jti)
                revoked = await self._call(path, _v2(purpose=purpose, jti=revoked_jti), purpose)
                expired = await self._call(path, _v2(purpose=purpose, jti=live, now=expired_now, ttl=60), purpose)
                malformed = await self._call(path, _v2(purpose=purpose, jti="A" * 21), purpose)
                self.assertEqual(revoked[0], 401)
                self.assertEqual(revoked, expired)
                self.assertEqual(revoked, malformed)
                # The non-revoked session of the same user stays valid.
                still_ok, _, _ = await self._call(path, _v2(purpose=purpose, jti=live), purpose)
                self.assertEqual(still_ok, 200)

    async def test_revoked_bearer_on_budget_routes_answers_like_an_expired_one(self):
        expired_now = web._now() - 120
        live = _jti(40)
        revoked_jti = _jti(41)
        self.revoke(revoked_jti)
        routes = (
            ("GET", "/api/budget/status"),
            ("POST", device_token.LIST_RECEIPTS_PATH),
        )
        for method, path in routes:
            with self.subTest(path=path):
                async def call(token):
                    response = await self.client.request(
                        method, path, headers={"Authorization": f"Bearer {token}"},
                        **({"json": {}} if method == "POST" else {}),
                    )
                    return response.status, await response.read(), response.headers.get("Cache-Control")

                live_status, live_body, _ = await call(_v2(jti=live))
                self.assertEqual(live_status, 403, live_body)   # a live native bearer: browser session required
                self.assertIn(b"budget_browser_session_required", live_body)
                revoked = await call(_v2(jti=revoked_jti))
                expired = await call(_v2(jti=live, now=expired_now, ttl=60))
                self.assertEqual(revoked[0], 401)
                self.assertEqual(revoked, expired)

    def test_live_session_treats_an_unreadable_phase_as_live(self):
        token = _v2(jti=_jti(42))
        self.revoke(_jti(42))
        self.assertFalse(device_token.live_session(token, web._now(), _SECRET))
        self.assertFalse(device_token.live_session("garbage", web._now(), _SECRET))
        self.assertTrue(device_token.live_session(_v2(), web._now(), _SECRET))
        for error in (authz.PolicyPhaseUnsupported("x"), store_sql.SessionPhaseUnsupported("x")):
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(store_sql, "load_auth_state", side_effect=error):
                self.assertTrue(device_token.live_session(token, web._now(), _SECRET))

    async def test_revocation_for_one_user_does_not_affect_another(self):
        self.revoke(_jti(9), username="owner")
        member = await self.client.get("/api/whoami", headers=self._carrier(_v2("member", jti=_jti(10)), "native"))
        self.assertEqual(member.status, 200)
        self.assertEqual((await member.json())["user"], "member")
        owner = await self.client.get("/api/whoami", headers=self._carrier(_v2("owner", jti=_jti(9)), "native"))
        self.assertEqual(owner.status, 401)

    async def test_open_sse_stream_closes_after_revocation(self):
        jti = _jti(20)
        headers = self._carrier(_v2(purpose=auth.SESSION_PURPOSE_BROWSER, jti=jti), auth.SESSION_PURPOSE_BROWSER)
        with mock.patch.multiple(web, SSE_IDLE_TIMEOUT=0.05, SSE_MAX_LIFETIME=30):
            response = await self.client.get("/api/events", headers=headers)
            self.assertEqual(response.status, 200)
            chunk, _ = await asyncio.wait_for(response.content.readchunk(), 2)
            self.assertTrue(chunk)
            self.revoke(jti)
            await asyncio.wait_for(response.read(), 5)
        reconnect = await self.client.get("/api/events", headers=headers)
        self.assertEqual(reconnect.status, 401)

    async def test_in_handler_recheck_refuses_a_session_revoked_after_ingress(self):
        jti = _jti(30)
        token = _v2(purpose=auth.SESSION_PURPOSE_NATIVE, jti=jti)
        ctx = web.ValidatedSessionContext(
            username="owner", role="admin", carrier="bearer", version=2,
            purpose=auth.SESSION_PURPOSE_NATIVE, generation=0, expiry=0,
            session_phase=store_sql.SESSION_PHASE_V2, policy_phase=authz.POLICY_PHASE_COMPAT,
            raw_token=token, jti=jti,
        )
        self.assertTrue(await asyncio.to_thread(web._session_credential_current, ctx))
        self.revoke(jti)
        self.assertFalse(await asyncio.to_thread(web._session_credential_current, ctx))

    async def test_middleware_exposes_jti_on_the_session_context(self):
        seen = []
        real = web._session_credential_current

        def capture(ctx):
            seen.append(ctx.jti)
            return real(ctx)

        with mock.patch.object(web, "_session_credential_current", side_effect=capture):
            for jti in (_jti(40), None):
                token = _v2(purpose=auth.SESSION_PURPOSE_NATIVE, jti=jti)
                status, _, _ = await self._call(device_token.EXCHANGE_PATH, token, auth.SESSION_PURPOSE_NATIVE)
                self.assertEqual(status, 200)
        self.assertEqual(seen, [_jti(40), None])


if __name__ == "__main__":
    unittest.main()
