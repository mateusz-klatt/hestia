"""Gating, discovery, and the OAuth authorize/token/revoke endpoints of the remote MCP connector."""
from __future__ import annotations

import base64
import os
from unittest import mock
from urllib.parse import quote_plus, urlencode

from hestia import mcp_api, mcp_oauth, web
from hestia.budget import consent_context
from tests.mcp_fixture import (ALL_SCOPES, CALLBACK, ORIGIN, RESOURCE, VERIFIER, McpHttpBase, authorize_params,
                               query_value)

FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def basic(client_id, secret):
    raw = f"{quote_plus(client_id)}:{quote_plus(secret)}".encode()
    return {"Authorization": "Basic " + base64.b64encode(raw).decode()}


class GatingTests(McpHttpBase):
    async def test_every_connector_path_is_an_empty_404_while_off(self):
        paths = ("/api/mcp/token", "/.well-known/oauth-authorization-server/api/mcp", "/api/mcp-oauth/consent",
                 "/api/mcp/authorize")
        for changes in ({mcp_oauth.FLAG: "0"}, {"HESTIA_PUBLIC_ORIGIN": "http://hestia.example.test"}):
            with mock.patch.dict(os.environ, changes):
                for path in paths:
                    with self.subTest(changes=changes, path=path):
                        response = await self.client.get(path)
                        self.assertEqual((response.status, await response.read()), (404, b""))
        with mock.patch.object(web, "_AUTH_ENABLED", False):
            self.assertEqual((await self.client.get(paths[1])).status, 404)

    async def test_session_prefix_still_needs_a_session_when_on(self):
        response = await self.client.get("/api/mcp-oauth/unknown")
        self.assertEqual(response.status, 401)

    def test_route_classification(self):
        for path in ("/api/mcp", "/api/mcp/", "/api/mcp/token", "/.well-known/openid-configuration",
                     mcp_api.PATH_RESOURCE_METADATA):
            self.assertTrue(web._is_public_route("POST", path), path)
        self.assertFalse(mcp_api.own_auth_path("/api/mcp-oauth/consent"))
        self.assertTrue(mcp_api.gated_path("/api/mcp-oauth/consent"))
        self.assertFalse(mcp_api.gated_path("/api/mcpx"))
        self.assertEqual(web._PUBLIC_DOCUMENTS[mcp_oauth.CONSENT_PAGE], "index.html")


class DiscoveryTests(McpHttpBase):
    async def test_metadata_documents(self):
        for path in (mcp_api.PATH_RESOURCE_METADATA, "/api/mcp/.well-known/oauth-protected-resource"):
            response = await self.client.get(path)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(await response.json(), {
                "resource": RESOURCE, "authorization_servers": [RESOURCE], "scopes_supported": ALL_SCOPES.split(),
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
