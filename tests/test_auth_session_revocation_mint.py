"""#408 PR3: every v2 session carries a fresh ``jti`` and logout revokes the presented sessions.

End-to-end: real logins mint the tokens and real logouts revoke them. All users, passwords, secrets
and ids are synthetic.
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
from sqlalchemy import select

from hestia import auth, auth_qr, db, proxy, store_sql, web
from hestia.budget import consent_context, device_token
from tests.app_startup import quiet_startup

_SECRET = b"revocation-mint-secret"
_PASSWORD = "synthetic owner password"
_ORIGIN = "https://hestia.example"


def _jti(fill: int) -> str:
    return auth._b64u_encode(bytes([fill]) * auth.SESSION_JTI_BYTES)


def _drop_jti(token: str) -> str:
    """Test-only: re-sign a minted v2 envelope without its ``jti`` (a pre-PR3, jti-less session)."""
    _, payload_b64, _ = token.split(".")
    data = json.loads(auth._b64u_decode(payload_b64))
    data.pop("jti")
    payload = auth._b64u_encode(json.dumps(data, separators=(",", ":")).encode("utf-8"))
    mac = hmac.new(_SECRET, auth._V2_MAC_PREFIX + payload.encode("ascii"), hashlib.sha256).digest()
    return f"v2.{payload}.{auth._b64u_encode(mac)}"


class MintTests(unittest.TestCase):
    def test_every_v2_envelope_carries_a_fresh_canonical_jti(self):
        tokens = {
            auth.make_session("owner", now=100.0, secret=_SECRET, generation=3, purpose=purpose)
            for purpose in sorted(auth.SESSION_PURPOSES) for _ in range(2)
        }
        self.assertEqual(len(tokens), 2 * len(auth.SESSION_PURPOSES))
        jtis = set()
        for token in tokens:
            envelope = auth.decode_session(token, now=101.0, secret=_SECRET)
            self.assertEqual((envelope.version, envelope.generation, envelope.expiry),
                             (2, 3, int(100.0 + auth.SESSION_TTL)))
            self.assertTrue(auth.is_session_jti(envelope.jti))
            jtis.add(envelope.jti)
        self.assertEqual(len(jtis), len(tokens))

    def test_jti_uses_sixteen_random_bytes(self):
        with mock.patch("hestia.auth.secrets.token_bytes", return_value=b"\x01" * 16) as token_bytes:
            token = auth.make_session("owner", now=100.0, secret=_SECRET, generation=0,
                                      purpose=auth.SESSION_PURPOSE_NATIVE)
        token_bytes.assert_called_once_with(16)
        self.assertEqual(auth.decode_session(token, now=101.0, secret=_SECRET).jti, _jti(1))

    def test_v1_tokens_are_unchanged(self):
        first = auth.make_session("owner", now=100.0, secret=_SECRET)
        self.assertEqual(first, auth.make_session("owner", now=100.0, secret=_SECRET))
        self.assertIsNone(auth.decode_session(first, now=101.0, secret=_SECRET).jti)


class RevokeSessionsStoreTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(self._dir.name) / "revoke.db"
        env = mock.patch.dict(os.environ, {"HESTIA_PERSIST": "sqlite", "HESTIA_DB": str(self.path)})
        env.start()
        self.addCleanup(env.stop)
        _, self.sessions = db.init_db(self.path)

    def rows(self):
        with self.sessions() as session:
            return {row.jti: (row.username, row.expires_at, row.revoked_at)
                    for row in session.scalars(select(db.AuthSessionRevocation))}

    def test_insert_is_idempotent_and_keeps_the_first_revocation(self):
        store_sql.revoke_sessions([(_jti(1), "owner", 5000)], now=1000.0, path=self.path)
        store_sql.revoke_sessions([(_jti(1), "owner", 5000), (_jti(2), "member", 6000)], now=2000.0,
                                  path=self.path)
        self.assertEqual(self.rows(), {_jti(1): ("owner", 5000, 1000.0), _jti(2): ("member", 6000, 2000.0)})

    def test_prune_keeps_rows_for_the_retention_margin_past_expiry(self):
        keep = store_sql.REVOCATION_RETENTION
        self.assertGreaterEqual(keep, 86_400)
        store_sql.revoke_sessions([(_jti(1), "owner", 999), (_jti(2), "owner", 1000), (_jti(3), "owner", 1001)],
                                  now=500.0, path=self.path)
        self.assertEqual(set(self.rows()), {_jti(1), _jti(2), _jti(3)})
        # Just past expiry (a clock stepping back, or a lookup racing the prune) the rows still exist.
        store_sql.revoke_sessions([(_jti(4), "owner", 900_000)], now=999.0 + keep - 1, path=self.path)
        self.assertEqual(set(self.rows()), {_jti(1), _jti(2), _jti(3), _jti(4)})
        store_sql.revoke_sessions([(_jti(5), "owner", 900_000)], now=1000.0 + keep, path=self.path)
        self.assertEqual(set(self.rows()), {_jti(3), _jti(4), _jti(5)})

    def test_failure_rolls_back_every_insert(self):
        with self.assertRaises(Exception):
            store_sql.revoke_sessions([(_jti(1), "owner", 5000), ("not-a-jti", "owner", 5000)],
                                      now=1000.0, path=self.path)
        self.assertEqual(self.rows(), {})

    def test_uses_begin_immediate(self):
        statements = []
        real = store_sql._immediate_engine

        def engine(path=None):
            created = real(path)
            store_sql.event.listen(created, "before_cursor_execute",
                                   lambda *args: statements.append(args[2]))
            store_sql.event.listen(created, "begin", lambda conn: statements.append("BEGIN IMMEDIATE"))
            return created

        with mock.patch.object(store_sql, "_immediate_engine", side_effect=engine):
            store_sql.revoke_sessions([(_jti(1), "owner", 5000)], now=1000.0, path=self.path)
        self.assertEqual(statements[0], "BEGIN IMMEDIATE")
        self.assertTrue(any("ON CONFLICT" in sql and "DO NOTHING" in sql for sql in statements))

    def test_json_persistence_fails_closed_without_opening_sqlite(self):
        with mock.patch.dict(os.environ, {"HESTIA_PERSIST": "json"}), \
                mock.patch.object(store_sql, "_immediate_engine") as engine:
            with self.assertRaises(store_sql.SessionRevocationUnavailable):
                store_sql.revoke_sessions([(_jti(1), "owner", 5000)], now=1000.0)
        engine.assert_not_called()


class LogoutRevocationWebTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(self._dir.name) / "revocation-mint.db"
        env = mock.patch.dict(os.environ, {
            "HESTIA_PERSIST": "sqlite", "HESTIA_DB": str(self.path),
            "HESTIA_BUDGET_HTTP_ENABLED": "1", "HESTIA_BUDGET_RECEIPTS_ENABLED": "1",
            "HESTIA_PUBLIC_ORIGIN": _ORIGIN, consent_context.TRUSTED_PROXY_ENV: "127.0.0.1/32",
        })
        env.start()
        self.addCleanup(env.stop)
        for patch in (mock.patch.object(web, "_AUTH_ENABLED", True),
                      mock.patch.object(web, "_SESSION_SECRET", _SECRET)):
            patch.start()
            self.addCleanup(patch.stop)
        engine, self.sessions = db.init_db(self.path)
        store_sql.cutover_users(engine, {"owner": auth.hash_password(_PASSWORD)})
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.activate_sessions_v2(path=self.path)
        device_token.reset_limits()
        self.addCleanup(device_token.reset_limits)
        app = web.make_app(SimpleNamespace(audit_engine=None))
        app[web._RT_KEY].event_bus = proxy.EventBus()
        self.client = TestClient(TestServer(app), headers={"X-Forwarded-For": "192.0.2.1"})
        with quiet_startup():
            await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def login(self, *, native):
        body = {"user": "owner", "password": _PASSWORD, **({"bearer": True} if native else {})}
        response = await self.client.post("/api/login", json=body)
        self.assertEqual(response.status, 200, await response.text())
        token = (await response.json())["token"] if native else response.cookies["hestia_session"].value
        self.client.session.cookie_jar.clear()
        return token

    @staticmethod
    def bearer(token):
        return {"Authorization": f"Bearer {token}"}

    @staticmethod
    def cookie(token):
        return {"Cookie": f"hestia_session={token}", "Origin": _ORIGIN}

    async def logout(self, headers):
        response = await self.client.post("/api/logout", json={}, headers=headers)
        self.client.session.cookie_jar.clear()
        return response

    def rows(self):
        with self.sessions() as session:
            return {row.jti: (row.username, row.expires_at)
                    for row in session.scalars(select(db.AuthSessionRevocation))}

    async def status(self, method, path, headers, **kwargs):
        response = await self.client.request(method, path, headers=headers, **kwargs)
        if path == "/api/events":
            response.close()   # an accepted SSE stream never ends; the status is all we need
        else:
            await response.read()
        return response.status

    async def assert_native_access(self, token, expected):
        headers = self.bearer(token)
        self.assertEqual(await self.status("GET", "/api/whoami", headers), expected)
        self.assertEqual(await self.status("POST", device_token.EXCHANGE_PATH, headers,
                                           json={"device_name": "Synthetic"}), expected)
        self.assertEqual(await self.status("GET", "/api/events", headers), expected)

    async def assert_browser_access(self, token, expected):
        headers = self.cookie(token)
        self.assertEqual(await self.status("GET", "/api/whoami", headers), expected)
        self.assertEqual(await self.status("POST", auth_qr.CODE_PATH, headers, json={"origin": _ORIGIN}), expected)

    async def test_two_logins_in_the_same_second_get_different_tokens(self):
        with mock.patch.object(web, "_now", return_value=web._now()):
            bearers = [await self.login(native=True) for _ in range(2)]
            cookies = [await self.login(native=False) for _ in range(2)]
            envelopes = [auth.decode_session(token, now=web._now(), secret=_SECRET) for token in bearers + cookies]
        self.assertEqual(len(set(bearers)), 2)
        self.assertEqual(len(set(cookies)), 2)
        self.assertEqual(len({envelope.expiry for envelope in envelopes}), 1)
        self.assertEqual(len({envelope.jti for envelope in envelopes}), 4)
        self.assertTrue(all(auth.is_session_jti(envelope.jti) for envelope in envelopes))
        # Revoking one of the same-second bearers leaves the other one valid.
        self.assertEqual((await self.logout(self.bearer(bearers[0]))).status, 200)
        await self.assert_native_access(bearers[0], 401)
        await self.assert_native_access(bearers[1], 200)

    async def test_logout_revokes_the_bearer_on_rest_sse_and_device_exchange(self):
        token = await self.login(native=True)
        other = await self.login(native=True)
        await self.assert_native_access(token, 200)
        response = await self.logout(self.bearer(token))
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), {"ok": True})
        envelope = auth.decode_session(token, now=web._now(), secret=_SECRET)
        self.assertEqual(self.rows(), {envelope.jti: ("owner", envelope.expiry)})
        await self.assert_native_access(token, 401)
        await self.assert_native_access(other, 200)

    async def test_logout_revokes_the_cookie_on_rest_qr_and_closes_an_open_stream(self):
        token = await self.login(native=False)
        await self.assert_browser_access(token, 200)
        with mock.patch.multiple(web, SSE_IDLE_TIMEOUT=0.05, SSE_MAX_LIFETIME=30):
            stream = await self.client.get("/api/events", headers=self.cookie(token))
            self.assertEqual(stream.status, 200)
            chunk, _ = await asyncio.wait_for(stream.content.readchunk(), 2)
            self.assertTrue(chunk)
            response = await self.logout(self.cookie(token))
            self.assertEqual(response.status, 200)
            self.assertEqual(response.cookies["hestia_session"].value, "")
            await asyncio.wait_for(stream.read(), 5)
        self.assertEqual(await self.status("GET", "/api/events", self.cookie(token)), 401)
        await self.assert_browser_access(token, 401)

    async def test_cookie_and_bearer_are_revoked_together(self):
        bearer = await self.login(native=True)
        cookie = await self.login(native=False)
        response = await self.logout({**self.bearer(bearer), **self.cookie(cookie)})
        self.assertEqual(response.status, 200)
        expected = {}
        for token in (bearer, cookie):
            envelope = auth.decode_session(token, now=web._now(), secret=_SECRET)
            expected[envelope.jti] = ("owner", envelope.expiry)
        self.assertEqual(self.rows(), expected)
        await self.assert_native_access(bearer, 401)
        await self.assert_browser_access(cookie, 401)

    async def test_repeated_logout_gets_the_invalid_session_response(self):
        token = await self.login(native=True)
        first = await self.logout(self.bearer(token))
        rows = self.rows()
        repeated = await self.logout(self.bearer(token))
        garbage = await self.logout(self.bearer("v2.garbage.token"))
        for response in (first, repeated, garbage):
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.json(), {"ok": True})
        self.assertEqual(self.rows(), rows)
        self.assertEqual(len(rows), 1)

    async def test_jti_less_session_logs_out_the_old_way(self):
        cookie = _drop_jti(await self.login(native=False))
        bearer = _drop_jti(await self.login(native=True))
        with mock.patch.object(store_sql, "revoke_sessions") as revoke:
            response = await self.logout({**self.bearer(bearer), **self.cookie(cookie)})
        revoke.assert_not_called()
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), {"ok": True})
        self.assertEqual(response.cookies["hestia_session"].value, "")
        self.assertEqual(self.rows(), {})
        # Not individually revocable: the token stays valid until it expires (documented).
        await self.assert_native_access(bearer, 200)
        await self.assert_browser_access(cookie, 200)

    async def test_storage_failure_returns_503_and_keeps_the_cookie(self):
        bearer = await self.login(native=True)
        cookie = await self.login(native=False)
        with mock.patch.object(store_sql, "_immediate_engine", side_effect=RuntimeError("synthetic outage")), \
                self.assertLogs("hestia.web", "WARNING") as logs:
            response = await self.logout({**self.bearer(bearer), **self.cookie(cookie)})
        self.assertEqual(response.status, 503)
        self.assertEqual(await response.json(), {"ok": False, "error": "logout_unavailable"})
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertEqual(logs.output, ["WARNING:hestia.web:logout revocation unavailable: RuntimeError"])
        self.assertEqual(self.rows(), {})
        await self.assert_native_access(bearer, 200)
        await self.assert_browser_access(cookie, 200)
        # A retry once storage is back revokes both.
        self.assertEqual((await self.logout({**self.bearer(bearer), **self.cookie(cookie)})).status, 200)
        await self.assert_native_access(bearer, 401)
        await self.assert_browser_access(cookie, 401)

    async def test_auth_off_logout_never_writes_rows(self):
        forged = auth.make_session("owner", now=web._now(), secret=b"", generation=0,
                                   purpose=auth.SESSION_PURPOSE_NATIVE)
        with mock.patch.object(web, "_AUTH_ENABLED", False), \
                mock.patch.object(web, "_SESSION_SECRET", b""):
            response = await self.logout(self.bearer(forged))
        self.assertEqual(response.status, 200)
        self.assertEqual(self.rows(), {})

    async def test_a_revocable_cookie_needs_the_core_origin_and_fails_closed(self):
        cookie = await self.login(native=False)
        for label, headers in {
            "no origin": {"Cookie": f"hestia_session={cookie}"},
            "sibling origin": {"Cookie": f"hestia_session={cookie}", "Origin": "https://sibling.hestia.example"},
        }.items():
            with self.subTest(label), mock.patch.object(web.consent_api, "auth_transition") as consent:
                response = await self.logout(headers)
                self.assertEqual(response.status, 403)
                self.assertEqual(await response.json(), {"ok": False, "error": "origin_required"})
                self.assertNotIn("Set-Cookie", response.headers)
                consent.assert_not_called()
                self.assertEqual(self.rows(), {})
        with mock.patch.dict(os.environ, {"HESTIA_PUBLIC_ORIGIN": "not an origin"}):
            misconfigured = await self.logout(self.cookie(cookie))
        self.assertEqual(misconfigured.status, 503)
        self.assertNotIn("Set-Cookie", misconfigured.headers)
        await self.assert_browser_access(cookie, 200)
        # A jti-less or garbage cookie needs no Origin (nothing to revoke), nor does a bearer.
        garbage = await self.logout({"Cookie": "hestia_session=garbage"})
        self.assertEqual(garbage.status, 200)
        bearer = await self.login(native=True)
        self.assertEqual((await self.logout(self.bearer(bearer))).status, 200)
        await self.assert_native_access(bearer, 401)
        self.assertEqual((await self.logout(self.cookie(cookie))).status, 200)
        await self.assert_browser_access(cookie, 401)

    async def test_a_consent_fence_failure_leaves_the_session_unrevoked(self):
        cookie = await self.login(native=False)
        with mock.patch.object(web.consent_api, "auth_transition", side_effect=RuntimeError("synthetic")), \
                mock.patch.object(store_sql, "revoke_sessions") as revoke:
            response = await self.logout(self.cookie(cookie))
        revoke.assert_not_called()
        self.assertNotEqual(response.status, 200)
        self.assertNotIn("Set-Cookie", response.headers)
        await self.assert_browser_access(cookie, 200)

    async def test_json_persistence_with_a_jti_session_returns_503(self):
        token = await self.login(native=False)
        with mock.patch.dict(os.environ, {"HESTIA_PERSIST": "json"}), \
                self.assertLogs("hestia.web", "WARNING"):
            response = await self.logout(self.cookie(token))
        self.assertEqual(response.status, 503)
        self.assertEqual(await response.json(), {"ok": False, "error": "logout_unavailable"})
        self.assertNotIn("Set-Cookie", response.headers)


if __name__ == "__main__":
    unittest.main()
