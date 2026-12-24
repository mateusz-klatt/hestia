"""Gating, discovery, and the OAuth authorize/token/revoke endpoints of the remote MCP connector."""
from __future__ import annotations

import base64
import gzip
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
from urllib.parse import quote_plus, urlencode

from aiohttp import web as aioweb
from sqlalchemy import text
from yarl import URL

from hestia import auth, db, mcp_api, mcp_oauth, web
from hestia.budget import consent_context
from tests.mcp_fixture import (CALLBACK, ORIGIN, RESOURCE, VERIFIER, McpHttpBase, authorize_params,
                               query_value)

FORM = {"Content-Type": "application/x-www-form-urlencoded"}
_RESERVED_SECRET = "hmcs1.a+b:c%d&e=f/g hé"


def basic(client_id, secret):
    raw = f"{quote_plus(client_id)}:{quote_plus(secret)}".encode()
    return {"Authorization": "Basic " + base64.b64encode(raw).decode()}


class GatingTests(McpHttpBase):
    async def test_authorize_document_disallows_framing(self):
        with TemporaryDirectory() as directory:
            Path(directory, "index.html").write_text("<!doctype html><title>Synthetic shell</title>")
            with mock.patch.dict(os.environ, {"HESTIA_UI_DIST": directory}):
                for method in ("GET", "HEAD"):
                    with self.subTest(method=method):
                        response = await self.client.request(method, mcp_oauth.CONSENT_PAGE)
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
                        self.assertEqual(response.headers["Content-Security-Policy"], "frame-ancestors 'none'")
                        self.assertNotIn("Strict-Transport-Security", response.headers)

    async def test_every_connector_path_is_an_empty_404_while_off(self):
        paths = ("/api/mcp/token", "/.well-known/oauth-authorization-server/api/mcp", "/api/mcp-oauth/consent",
                 "/api/mcp/authorize", mcp_oauth.CONSENT_PAGE)
        credentials = {"Authorization": "Bearer hmcp1.synthetic", "Cookie": "hestia_session=synthetic"}
        with TemporaryDirectory() as directory:
            Path(directory, "index.html").write_text("<!doctype html><title>synthetic shell</title>")
            with mock.patch.dict(os.environ, {"HESTIA_UI_DIST": directory}):
                shell = await self.client.get(mcp_oauth.CONSENT_PAGE)
                self.assertEqual(shell.status, 200)
                self.assertEqual(shell.headers["Cache-Control"], "no-store")
                self.assertEqual(shell.headers["Referrer-Policy"], "no-referrer")
                other = await self.client.get("/privacy-policy.html")
                self.assertNotEqual(other.headers.get("Cache-Control"), "no-store")
                self.assertIn("synthetic shell", await shell.text())
                for changes in ({mcp_oauth.FLAG: "0"}, {"HESTIA_PUBLIC_ORIGIN": "http://hestia.example.test"}):
                    with mock.patch.dict(os.environ, changes):
                        for path in paths:
                            for headers in ({}, credentials):
                                with self.subTest(changes=changes, path=path, headers=headers):
                                    response = await self.client.get(path, headers=headers)
                                    self.assertEqual((response.status, await response.read()), (404, b""))
                                    self.assertEqual(response.headers["Cache-Control"], "no-store")
        with mock.patch.object(web, "_AUTH_ENABLED", False):
            self.assertEqual((await self.client.get(paths[1])).status, 404)

    async def test_enabled_consent_page_without_bundle_is_a_no_store_404(self):
        with TemporaryDirectory() as directory, mock.patch.dict(os.environ, {"HESTIA_UI_DIST": directory}):
            for method in ("GET", "HEAD"):
                with self.subTest(method=method):
                    response = await self.client.request(method, mcp_oauth.CONSENT_PAGE)
                    self.assertEqual((response.status, await response.read()), (404, b""))
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
            other = await self.client.get("/privacy-policy.html")
            self.assertEqual(other.status, 404)
            self.assertNotIn("Cache-Control", other.headers)

    async def test_raised_http_errors_on_own_auth_paths_are_no_store(self):
        async def handler(_request):
            raise aioweb.HTTPRequestEntityTooLarge(max_size=1, actual_size=2)

        with self.assertRaises(aioweb.HTTPRequestEntityTooLarge) as raised:
            await mcp_api.own_auth(object(), handler)
        self.assertEqual(raised.exception.headers["Cache-Control"], "no-store")

    async def test_router_fallbacks_on_own_auth_paths_are_no_store(self):
        for method, path, status in (("GET", "/api/mcp/token", 405), ("GET", "/api/mcp/unknown", 404),
                                     ("PUT", mcp_api.PATH_SERVER_METADATA, 405)):
            with self.subTest(method=method, path=path):
                response = await self.client.request(method, path)
                self.assertEqual(response.status, status)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(response.headers["Pragma"], "no-cache")

    async def test_session_prefix_still_needs_a_session_when_on(self):
        response = await self.client.get("/api/mcp-oauth/unknown")
        self.assertEqual(response.status, 401)

    def test_route_classification(self):
        for path in ("/api/mcp", "/api/mcp/", "/api/mcp/token", "/.well-known/openid-configuration",
                     mcp_api.PATH_RESOURCE_METADATA):
            self.assertTrue(web._is_public_route("POST", path), path)
        self.assertFalse(mcp_api.own_auth_path("/api/mcp-oauth/consent"))
        self.assertTrue(mcp_api.gated_path("/api/mcp-oauth/consent"))
        self.assertTrue(mcp_api.gated_path(mcp_oauth.CONSENT_PAGE))
        self.assertFalse(mcp_api.own_auth_path(mcp_oauth.CONSENT_PAGE))
        self.assertFalse(mcp_api.gated_path("/api/mcpx"))
        self.assertEqual(web._PUBLIC_DOCUMENTS[mcp_oauth.CONSENT_PAGE], "index.html")


class DiscoveryTests(McpHttpBase):
    async def test_metadata_documents(self):
        for path in (mcp_api.PATH_RESOURCE_METADATA, "/api/mcp/.well-known/oauth-protected-resource"):
            response = await self.client.get(path)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(await response.json(), {
                "resource": RESOURCE, "authorization_servers": [RESOURCE],
                "scopes_supported": ["hestia.budget.read", "hestia.home.read", "hestia.devices.read",
                                     "hestia.devices.write",
                                     "hestia.automations.read", "hestia.automations.write", "offline_access"],
                "bearer_methods_supported": ["header"], "resource_name": "Hestia"})
        for path in (mcp_api.PATH_SERVER_METADATA, "/api/mcp/.well-known/oauth-authorization-server"):
            body = await (await self.client.get(path)).json()
            self.assertEqual(body["issuer"], RESOURCE)
            self.assertEqual(body["authorization_endpoint"], RESOURCE + "/authorize")
            self.assertEqual(body["token_endpoint"], RESOURCE + "/token")
            self.assertEqual(body["revocation_endpoint"], RESOURCE + "/revoke")
            self.assertEqual(body["code_challenge_methods_supported"], ["S256"])
            self.assertEqual(body["token_endpoint_auth_methods_supported"],
                             ["client_secret_basic", "client_secret_post"])
            self.assertTrue(body["authorization_response_iss_parameter_supported"])
            self.assertNotIn("registration_endpoint", body)
        with mock.patch.dict(os.environ, {"HESTIA_BUDGET_HTTP_ENABLED": "1", "HESTIA_BUDGET_RECEIPTS_ENABLED": "1"}):
            for path in (mcp_api.PATH_RESOURCE_METADATA, mcp_api.PATH_SERVER_METADATA):
                body = await (await self.client.get(path)).json()
                self.assertEqual(body["scopes_supported"], list(mcp_oauth.SCOPES_SUPPORTED))
        for path in ("/.well-known/openid-configuration", "/.well-known/openid-configuration/api/mcp",
                     "/api/mcp/.well-known/openid-configuration", "/api/mcp/register"):
            for method in ("GET", "POST"):
                response = await self.client.request(method, path)
                self.assertEqual((response.status, await response.json()), (404, {"error": "not_found"}))


class AuthorizeHttpTests(McpHttpBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.client_id, self.secret = self.new_client()

    async def authorize(self, query):
        return await self.client.get("/api/mcp/authorize?" + query, allow_redirects=False)

    async def test_redirects_and_refusals(self):
        response = await self.authorize(urlencode(authorize_params(self.client_id)))
        self.assertEqual(response.status, 302)
        self.assertTrue(response.headers["Location"].startswith(ORIGIN + "/oauth/authorize#request=hmcq1."))
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        refused = await self.authorize(urlencode(authorize_params(self.client_id, scope="hestia.admin")))
        self.assertEqual(query_value(refused.headers["Location"], "error"), "invalid_scope")
        untrusted = await self.authorize(urlencode(authorize_params(self.client_id, redirect_uri=CALLBACK + "x")))
        self.assertEqual((untrusted.status, await untrusted.json()), (400, {"error": "invalid_request"}))

    async def test_long_states_survive_the_real_request_line(self):
        for state, approve in (("s" * 4096, True), ("&" * 1365, False), ("a+b/c=" * 300, True)):
            with self.subTest(state=state[:6]):
                response = await self.authorize(urlencode(authorize_params(self.client_id, state=state)))
                raw = response.headers["Location"].partition("#request=")[2]
                target, _grant, _client = mcp_oauth.decide(raw, username="admin", approve=approve)
                self.assertEqual(query_value(target, "state"), state)
        # Unescaped punctuation fits the request line but not the limit once encoded.
        query = urlencode(authorize_params(self.client_id, state=None)) + "&state=" + "!" * 3000
        refused = await self.client.get(URL("/api/mcp/authorize?" + query, encoded=True), allow_redirects=False)
        self.assertEqual(query_value(refused.headers["Location"], "error"), "invalid_request")
        self.assertIsNone(query_value(refused.headers["Location"], "state"))

    async def test_login_limiter_and_unverifiable_source(self):
        query = urlencode(authorize_params(self.client_id, response_type="token"))
        statuses = [(await self.authorize(query)).status for _ in range(11)]
        self.assertEqual(statuses[:10], [302] * 10)
        limited = await self.authorize(query)
        self.assertEqual(limited.status, 429)
        self.assertGreater(int(limited.headers["Retry-After"]), 0)
        with mock.patch.object(consent_context, "login_ip", side_effect=ValueError("synthetic")):
            response = await self.authorize(query)
        self.assertEqual((response.status, await response.json()), (400, {"error": "invalid_request"}))

    async def test_store_failure_is_sanitized(self):
        with db.init_db(self.path)[0].begin() as conn:
            conn.execute(text("CREATE TRIGGER synthetic_full BEFORE INSERT ON mcp_oauth_requests "
                              "BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END"))
        state = "synthetic-confidential-state"
        with self.assertLogs(level="DEBUG") as logs:
            response = await self.authorize(urlencode(authorize_params(self.client_id, state=state)))
        self.assertEqual((response.status, await response.json()), (500, {"error": "server_error"}))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        # The production runner has no access log (web.main: access_log=None); the test server's is skipped.
        captured = "\n".join(record.getMessage() for record in logs.records if record.name != "aiohttp.access")
        self.assertIn("MCP OAuth store failure: IntegrityError", captured)
        for secret in (state, CALLBACK, "INSERT"):
            self.assertNotIn(secret, captured)


class TokenHttpTests(McpHttpBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.client_id, self.secret = self.new_client()

    async def post(self, path, data, headers=None):
        body = data if isinstance(data, (bytes, str)) else urlencode(data)
        return await self.client.post(path, data=body, headers={**FORM, **(headers or {})})

    def code_form(self, raw_code, **extra):
        return {"grant_type": "authorization_code", "code": raw_code, "redirect_uri": CALLBACK,
                "code_verifier": VERIFIER, "resource": RESOURCE, **extra}

    async def test_post_and_basic_client_authentication(self):
        raw_code, _ = self.code(self.client_id)
        response = await self.post("/api/mcp/token", self.code_form(raw_code, client_id=self.client_id,
                                                                    client_secret=self.secret))
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["Pragma"], "no-cache")
        body = await response.json()
        self.assertEqual(set(body), {"access_token", "token_type", "expires_in", "scope", "refresh_token"})
        basic_id, basic_secret = self.new_client(method="client_secret_basic")
        raw_code, _ = self.code(basic_id)
        response = await self.post("/api/mcp/token", self.code_form(raw_code, client_id=basic_id),
                                   basic(basic_id, basic_secret))
        self.assertEqual(response.status, 200, await response.text())
        wrong = await self.post("/api/mcp/token", self.code_form(raw_code), basic(basic_id, "wrong"))
        self.assertEqual((wrong.status, await wrong.json()), (401, {"error": "invalid_client"}))
        self.assertEqual(wrong.headers["WWW-Authenticate"], 'Basic realm="hestia-mcp"')
        posted = await self.post("/api/mcp/token", self.code_form(raw_code, client_id=basic_id, client_secret="x"))
        self.assertEqual(posted.status, 401)
        self.assertNotIn("WWW-Authenticate", posted.headers)

    async def test_malformed_requests(self):
        unlimited = mock.patch.object(auth.LoginLimiter, "take", return_value=None)
        unlimited.start()
        self.addCleanup(unlimited.stop)
        form = {"client_id": self.client_id, "client_secret": self.secret, "grant_type": "authorization_code"}
        cases = [
            (urlencode(form), {"Content-Type": "application/json"}, 400, "invalid_request"),
            (b"", {}, 400, "invalid_request"),
            ("x" * 8193, {}, 400, "invalid_request"),
            (b"a=\xff", {}, 400, "invalid_request"),
            ("a", {}, 400, "invalid_request"),
            (urlencode(form) + "&grant_type=x", {}, 400, "invalid_request"),
            (urlencode({**form, "client_secret": "x"}), basic(self.client_id, self.secret), 400, "invalid_request"),
            (urlencode({"grant_type": "x"}), {"Authorization": "Basic !!!"}, 401, "invalid_client"),
            (urlencode({"grant_type": "x"}), {"Authorization": "Basic " + base64.b64encode(b"\xff").decode()}, 401,
             "invalid_client"),
            (urlencode({"grant_type": "x"}), {"Authorization": "Basic " + base64.b64encode(b"nosep").decode()},
             401, "invalid_client"),
            (urlencode({"grant_type": "x"}), {"Authorization": "Basic été"}, 401, "invalid_client"),
            (urlencode({"grant_type": "x"}), basic("", "x"), 401, "invalid_client"),
            (urlencode({"grant_type": "x", "client_id": "other"}), basic(self.client_id, self.secret), 401,
             "invalid_client"),
            (urlencode(form), {"Authorization": "Bearer x"}, 401, "invalid_client"),
            (urlencode({"client_secret": "x"}), {}, 401, "invalid_client"),
            (urlencode({"client_id": self.client_id}), {}, 401, "invalid_client"),
            (urlencode({**form, "grant_type": "password"}), {}, 400, "unsupported_grant_type"),
        ]
        for data, headers, status, code in cases:
            with self.subTest(data=data[:40], headers=headers):
                response = await self.post("/api/mcp/token", data, headers)
                self.assertEqual((response.status, await response.json()), (status, {"error": code}))
        twice = await self.client.post("/api/mcp/token", data=urlencode(form),
                                       headers=[("Content-Type", FORM["Content-Type"]), ("Authorization", "a"),
                                                ("Authorization", "b")])
        self.assertEqual(await twice.json(), {"error": "invalid_request"})

    async def test_form_cap_applies_to_decoded_bytes(self):
        credentials = {"client_id": self.client_id, "client_secret": self.secret}
        bomb = gzip.compress(urlencode({**credentials, "token": "x" * 20000}).encode())
        self.assertLess(len(bomb), mcp_api.MAX_FORM)
        for size in (mcp_api.MAX_FORM - 1, len(bomb)):
            body = bomb if size == len(bomb) else gzip.compress(
                urlencode({**credentials, "token": "x" * (size - len(urlencode({**credentials, "token": ""})))}).encode())
            with self.subTest(size=size):
                response = await self.client.post("/api/mcp/revoke", data=body,
                                                  headers={**FORM, "Content-Encoding": "gzip"})
                expected = (400, {"error": "invalid_request"}) if body is bomb else (200, {})
                self.assertEqual((response.status, await response.json()), expected)
                self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_undecodable_body_is_invalid_request(self):
        for path in ("/api/mcp/token", "/api/mcp/revoke"):
            with self.subTest(path=path):
                # The server drops a connection whose body failed to decode, so none is reused.
                response = await self.client.post(path, data=b"\x1f\x8b\x08\x00synthetic-corrupt-gzip",
                                                  headers={**FORM, "Content-Encoding": "gzip", "Connection": "close"})
                self.assertEqual((response.status, await response.json()), (400, {"error": "invalid_request"}))
                self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_non_ascii_basic_credentials_are_invalid_client(self):
        for value in ("Basic été", "Basic ąYWJj"):
            with self.subTest(value=value):
                response = await self.post("/api/mcp/token", {"grant_type": "authorization_code"},
                                           {"Authorization": value})
                self.assertEqual((response.status, await response.json()), (401, {"error": "invalid_client"}))
                self.assertEqual(response.headers["WWW-Authenticate"], 'Basic realm="hestia-mcp"')
                self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_form_encoded_credentials_with_reserved_characters(self):
        basic_id, _ = self.new_client(method="client_secret_basic")
        with db.init_db(self.path)[1].begin() as session:
            for client_id in (self.client_id, basic_id):
                session.get(db.McpOAuthClient, client_id).secret_hash = mcp_oauth.digest(_RESERVED_SECRET)
        posted = await self.post("/api/mcp/revoke", {"client_id": self.client_id, "client_secret": _RESERVED_SECRET,
                                                     "token": "unknown"})
        self.assertEqual((posted.status, await posted.json()), (200, {}))
        header = await self.post("/api/mcp/revoke", {"token": "unknown"}, basic(basic_id, _RESERVED_SECRET))
        self.assertEqual((header.status, await header.json()), (200, {}))
        unencoded = base64.b64encode(f"{basic_id}:{_RESERVED_SECRET}".encode()).decode()
        raw = await self.post("/api/mcp/revoke", {"token": "unknown"}, {"Authorization": "Basic " + unencoded})
        self.assertEqual(raw.status, 401)

    async def test_bogus_client_ids_cannot_block_password_login(self):
        with db.init_db(self.path)[1].begin() as session:
            session.get(db.User, "viewer").password_hash = auth.hash_password("synthetic-password")
        statuses = set()
        for number in range(80):
            response = await self.post("/api/mcp/token", {"client_id": f"bogus-{number}", "client_secret": "x",
                                                          "grant_type": "authorization_code"})
            statuses.add(response.status)
        self.assertEqual(statuses, {401, 429})
        login = await self.client.post("/api/login", json={"user": "viewer", "password": "synthetic-password"})
        self.assertEqual(login.status, 200, await login.text())

    async def test_rate_limit_and_source(self):
        form = {"client_id": self.client_id, "client_secret": "wrong", "grant_type": "authorization_code"}
        for _ in range(10):
            self.assertEqual((await self.post("/api/mcp/token", form)).status, 401)
        limited = await self.post("/api/mcp/token", form)
        self.assertEqual((limited.status, await limited.json()), (429, {"error": "slow_down"}))
        limited = await self.post("/api/mcp/revoke", {**form, "token": "x"})
        self.assertEqual(limited.status, 429)
        with mock.patch.object(consent_context, "login_ip", side_effect=ValueError("synthetic")):
            response = await self.post("/api/mcp/token", form)
        self.assertEqual(response.status, 400)

    async def test_code_reuse_is_audited(self):
        raw_code, grant_id = self.code(self.client_id)
        form = self.code_form(raw_code, client_id=self.client_id, client_secret=self.secret)
        self.assertEqual((await self.post("/api/mcp/token", form)).status, 200)
        self.rt.audit_engine = object()
        with mock.patch.object(mcp_api, "_audit") as audit:
            reused = await self.post("/api/mcp/token", form)
        self.assertEqual((reused.status, await reused.json()), (400, {"error": "invalid_grant"}))
        audit.assert_called_once_with(self.rt, "mcp", "mcp_code_reuse", target=grant_id, detail=None,
                                      result="revoked")

    async def test_revocation_endpoint(self):
        body, grant_id = self.tokens(self.client_id, self.secret)
        credentials = {"client_id": self.client_id, "client_secret": self.secret}
        missing = await self.post("/api/mcp/revoke", credentials)
        self.assertEqual((missing.status, await missing.json()), (400, {"error": "invalid_request"}))
        unknown = await self.post("/api/mcp/revoke", {**credentials, "token": "unknown"})
        self.assertEqual((unknown.status, await unknown.json()), (200, {}))
        other, _ = self.tokens(self.client_id, self.secret)
        unaudited = await self.post("/api/mcp/revoke", {**credentials, "token": other["refresh_token"]})
        self.assertEqual(unaudited.status, 200)
        self.rt.audit_engine = object()
        with mock.patch.object(mcp_api, "_audit") as audit:
            revoked = await self.post("/api/mcp/revoke", {**credentials, "token": body["access_token"]})
        self.assertEqual((revoked.status, await revoked.json()), (200, {}))
        audit.assert_called_once_with(self.rt, "mcp-client:" + self.client_id, "mcp_grant_revoke", target=grant_id,
                                      detail=None, result="ok")
        self.assertIsNone(mcp_oauth.authenticate_access(body["access_token"]))
        bad = await self.post("/api/mcp/revoke", {"client_id": self.client_id, "client_secret": "x", "token": "t"})
        self.assertEqual(bad.status, 401)
