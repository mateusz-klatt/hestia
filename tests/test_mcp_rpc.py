"""The remote MCP JSON-RPC endpoint, its read-only tools, and the MCP ingress-credential binding."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
import time
import unittest
from unittest import mock

from aiohttp import web as aioweb
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from hestia import alarm, alarm_api, api_contract, auth, authz, db, mcp_oauth, mcp_rpc, mcp_tools, store_sql, web
from hestia.budget import analytics_views, ingress_credential, month_budget
from hestia.budget.analytics_core import financial_fingerprint
from hestia.budget.normalize import AccountSnapshot, Snapshot
from hestia.budget.store import ledger_coverage_meta_key
from hestia.budget.views import BudgetAccessDenied
from tests import test_budget_analytics_api as analytics_fixture
from tests import test_budget_api as budget_fixture
from tests.app_startup import quiet_startup
from tests.mcp_fixture import ORIGIN, RESOURCE, SECRET, McpHttpBase, McpServiceBase, env
from tests.test_budget_store import transaction

JSON = {"Content-Type": "application/json"}


class _Rpc:
    def wire_audit(self):
        """Point the app's audit backend at the test database (tool calls refuse without one)."""
        self.audit_engine = db.init_db()[0]
        self.client.server.app[web._RT_KEY].audit_engine = self.audit_engine

    def audit_rows(self):
        with Session(self.audit_engine) as session:
            return [(row.actor, row.action, row.target, row.detail, row.result)
                    for row in session.scalars(select(db.Audit).order_by(db.Audit.id))]

    async def rpc(self, method, params=None, *, token=None, rid=1, headers=None):
        message = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            message["params"] = params
        return await self.send(message, token=token, headers=headers)

    async def send(self, message, *, token=None, headers=None):
        auth = {"Authorization": "Bearer " + (token or self.access_token)}
        data = message if isinstance(message, str) else json.dumps(message)
        return await self.client.post("/api/mcp", data=data, headers={**auth, **JSON, **(headers or {})})

    async def call(self, name, arguments=None, *, token=None):
        params = {"name": name} if arguments is None else {"name": name, "arguments": arguments}
        response = await self.rpc("tools/call", params, token=token)
        self.assertEqual(response.status, 200, await response.text())
        return (await response.json())["result"]


class TransportTests(_Rpc, McpHttpBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.addCleanup(alarm.reset_limits)
        self.addCleanup(mcp_rpc.reset_limits)
        self.client_id, self.secret = self.new_client()
        self.access_token = self.tokens(self.client_id, self.secret)[0]["access_token"]
        self.wire_audit()

    async def test_framing_and_authentication(self):
        for method in ("GET", "DELETE"):
            response = await self.client.request(method, "/api/mcp")
            self.assertEqual((response.status, response.headers["Allow"]), (405, "POST"))
        metadata = ORIGIN + "/.well-known/oauth-protected-resource/api/mcp"
        missing = await self.client.post("/api/mcp", json={})
        self.assertEqual(missing.status, 401)
        self.assertEqual(missing.headers["WWW-Authenticate"], f'Bearer resource_metadata="{metadata}"')
        for token in ("hmcp1.unknown",):
            rejected = await self.send({}, token=token)
            self.assertEqual(rejected.headers["WWW-Authenticate"],
                             f'Bearer error="invalid_token", resource_metadata="{metadata}"')
        basic = await self.client.post("/api/mcp", json={}, headers={"Authorization": "Basic eDp5"})
        self.assertEqual((basic.status, await basic.json()), (401, {"error": "invalid_token"}))
        foreign = await self.rpc("ping", headers={"Origin": "https://other.example.test"})
        self.assertEqual(foreign.status, 403)
        same = await self.rpc("ping", headers={"Origin": ORIGIN})
        self.assertEqual(await same.json(), {"jsonrpc": "2.0", "id": 1, "result": {}})
        self.assertEqual(same.headers["Cache-Control"], "no-store")
        trailing = await self.client.post("/api/mcp/", json={"jsonrpc": "2.0", "id": "a", "method": "ping"},
                                          headers={"Authorization": "Bearer " + self.access_token})
        self.assertEqual((await trailing.json())["id"], "a")
        unframed = await self.client.post("/api/mcp", data="{}", headers={"Authorization": "Bearer " + self.access_token,
                                                                         "Content-Type": "text/plain"})
        self.assertEqual(unframed.status, 415)

    async def test_json_rpc_envelope(self):
        for message, code in (([{"jsonrpc": "2.0", "id": 1, "method": "ping"}], -32600), ('"text"', -32600),
                              ({"jsonrpc": "1.0", "id": 1, "method": "ping"}, -32600),
                              ({"jsonrpc": "2.0", "id": 1, "method": 5}, -32600),
                              ({"jsonrpc": "2.0", "id": 1.5, "method": "ping"}, -32600),
                              ({"jsonrpc": "2.0", "id": True, "method": "ping"}, -32600),
                              ({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": []}, -32602),
                              ({"jsonrpc": "2.0", "id": 1, "method": "resources/list"}, -32601)):
            with self.subTest(message=message):
                body = await (await self.send(message)).json()
                self.assertEqual(body["error"]["code"], code)
        note = await self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual((note.status, await note.read()), (202, b""))
        unknown = await self.rpc("tools/call", {"name": "budget_delete"})
        self.assertEqual((await unknown.json())["error"]["code"], -32602)

    async def test_initialize_negotiates_the_protocol_version(self):
        for requested, expected in (("2025-06-18", "2025-06-18"), ("2024-11-05", "2025-11-25"), (None, "2025-11-25")):
            params = {} if requested is None else {"protocolVersion": requested}
            result = (await (await self.rpc("initialize", params)).json())["result"]
            self.assertEqual(result["protocolVersion"], expected)
            self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
            self.assertEqual(result["serverInfo"]["name"], "hestia")
            if expected == "2025-11-25":
                icons = result["serverInfo"]["icons"]
                self.assertEqual([icon["src"] for icon in icons], [ORIGIN + "/favicon.svg", ORIGIN + "/favicon.ico"])
                for icon in icons:
                    self.assertTrue(web._is_public_route("GET", icon["src"].removeprefix(ORIGIN)))
            else:
                self.assertEqual(set(result["serverInfo"]), {"name", "title", "version"})

    async def test_tools_list_follows_scope_permission_and_flags(self):
        listed = (await (await self.rpc("tools/list")).json())["result"]["tools"]
        self.assertEqual([tool["name"] for tool in listed], ["alarm_status"])
        tool = listed[0]
        self.assertEqual(tool["securitySchemes"], [{"type": "oauth2", "scopes": ["hestia.home.read"]}])
        self.assertEqual(tool["_meta"]["securitySchemes"], tool["securitySchemes"])
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        self.assertFalse(tool["inputSchema"]["additionalProperties"])
        with mock.patch.dict(os.environ, {"HESTIA_BUDGET_ANALYTICS_ENABLED": "1", "HESTIA_BUDGET_HTTP_ENABLED": "1"}):
            names = [tool["name"] for tool in (await (await self.rpc("tools/list")).json())["result"]["tools"]]
        self.assertEqual(len(names), 10)
        viewer = self.tokens(self.client_id, self.secret, user="viewer")[0]["access_token"]
        self.assertEqual((await (await self.rpc("tools/list", token=viewer)).json())["result"]["tools"], [])
        with mock.patch.object(mcp_tools, "live_permissions", side_effect=RuntimeError("synthetic")):
            failed = await (await self.rpc("tools/list")).json()
        self.assertEqual(failed["error"]["code"], -32603)

    async def test_alarm_status_tool(self):
        result = await self.call("alarm_status", {})
        self.assertFalse(result["isError"], result)
        self.assertEqual(result["structuredContent"]["mode"], "auto")
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        self.assertTrue((await self.call("alarm_status", {"extra": 1}))["isError"])
        with mock.patch.object(alarm_api, "_engine", side_effect=aioweb.HTTPServiceUnavailable()):
            self.assertEqual((await self.call("alarm_status"))["structuredContent"]["error"]["code"], "unavailable")
        with mock.patch.object(mcp_tools, "permissions_in",
                               side_effect=[frozenset({alarm.PERMISSION_VIEW}), frozenset()]):
            self.assertEqual((await self.call("alarm_status"))["structuredContent"]["error"]["code"], "forbidden")
        with mock.patch.object(mcp_oauth, "is_live", return_value=False):
            self.assertEqual((await self.call("alarm_status"))["structuredContent"]["error"]["code"], "unauthorized")
        viewer = self.tokens(self.client_id, self.secret, user="viewer")[0]["access_token"]
        denied = await self.call("alarm_status", token=viewer)
        self.assertEqual(denied["structuredContent"]["error"]["code"], "forbidden")

    async def test_alarm_status_with_only_the_home_scope_and_alarm_view(self):
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.replace_user_grants("viewer", [{"permission_id": alarm.PERMISSION_VIEW, "target_owner": None}],
                                     actor="admin", path=self.path)
        token = self.tokens(self.client_id, self.secret, user="viewer", scope=mcp_oauth.SCOPE_HOME)[0]["access_token"]
        listed = (await (await self.rpc("tools/list", token=token)).json())["result"]["tools"]
        self.assertEqual([tool["name"] for tool in listed], ["alarm_status"])
        self.assertFalse((await self.call("alarm_status", token=token))["isError"])

        with self.sessions() as session:
            self.assertFalse(authz.authorize(session, "viewer", "system.manage_users"))
        store_sql.replace_user_grants("viewer", [], actor="admin", path=self.path)
        denied = await self.call("alarm_status", token=token)
        self.assertEqual(denied["structuredContent"]["error"]["code"], "forbidden")

    async def test_alarm_status_is_a_side_effect_free_projection(self):
        """Review r1 #3: no prune, no presence cleanup, no cancellation; same payload as status() would give."""
        now = time.time()
        with self.sessions.begin() as session:
            session.merge(db.AlarmMode(id=1, mode=alarm.MODE_DISARMED, set_by="admin", set_at=now - 60))
            session.add(db.AlarmEventRow(id="synthetic-old", node=7, kind="door", state="fired",
                                         occurred_at=now - alarm.EVENT_RETENTION_S - 60, acked_by=None,
                                         acked_at=None, fire_at=None))
            session.add(db.AlarmPresence(device_id="synthetic-gone-device", username="gone", state="home",
                                         reported_at=now - 5))

        def rows():
            with self.sessions() as session:
                return (sorted((row.id, row.state) for row in session.scalars(select(db.AlarmEventRow))),
                        [row.device_id for row in session.scalars(select(db.AlarmPresence))])

        before = rows()
        only_old = await self.call("alarm_status")
        self.assertIsNone(only_old["structuredContent"]["last_event"], only_old)
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(id="synthetic-pending", node=7, kind="door", state=alarm.EVENT_PENDING,
                                         occurred_at=now - 5, acked_by=None, acked_at=None, fire_at=now + 30))
        before = rows()
        projected = (await self.call("alarm_status"))["structuredContent"]
        self.assertEqual(rows(), before)
        self.assertEqual(before[0], [("synthetic-old", "fired"), ("synthetic-pending", alarm.EVENT_PENDING)])
        self.assertEqual(before[1], ["synthetic-gone-device"])
        self.assertFalse(projected["effective_armed"])
        self.assertEqual(projected["last_event"]["state"], alarm.EVENT_CANCELLED)
        written = alarm_api.attach_engine(self.rt).status()
        self.assertEqual(projected, written)
        self.assertEqual(rows(), ([("synthetic-pending", alarm.EVENT_CANCELLED)], []))
        with self.sessions.begin() as session:
            session.get(db.AlarmMode, 1).mode = alarm.MODE_ARMED
            session.get(db.AlarmEventRow, "synthetic-pending").state = alarm.EVENT_PENDING
        armed = (await self.call("alarm_status"))["structuredContent"]
        self.assertEqual(armed["last_event"]["state"], alarm.EVENT_PENDING)
        self.assertEqual(rows()[0], [("synthetic-pending", alarm.EVENT_PENDING)])

    async def test_alarm_projection_defaults_without_rows(self):
        engine = alarm_api.attach_engine(self.rt)
        with self.sessions.begin() as session:
            session.execute(delete(db.AlarmMode))
            session.execute(delete(db.AlarmSettings))
        payload = engine.status_projection()
        self.assertEqual((payload["mode"], payload["mode_set_by"], payload["mode_set_at"]), ("auto", None, 0.0))
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmMode, 1))

    async def test_scope_budget_flags_and_rate_limit(self):
        narrow = self.tokens(self.client_id, self.secret, scope="hestia.budget.read")[0]["access_token"]
        refused = await self.call("alarm_status", token=narrow)
        self.assertTrue(refused["isError"])
        self.assertEqual(refused["structuredContent"]["error"]["code"], "insufficient_scope")
        challenge = refused["_meta"]["mcp/www_authenticate"][0]
        self.assertIn('error="insufficient_scope"', challenge)
        self.assertIn('scope="hestia.home.read"', challenge)
        off = await self.call("budget_overview", {"period": "2026-11"})
        self.assertEqual(off["structuredContent"]["error"]["code"], "unavailable")
        with mock.patch.object(mcp_rpc, "CALL_LIMIT", 1):
            limited = await self.rpc("tools/call", {"name": "alarm_status"})
        self.assertEqual(limited.status, 429)
        self.assertIn("Retry-After", limited.headers)


class TransportReviewTests(_Rpc, McpHttpBase):
    """Review r1 #4-#6: pre-auth and pre-parse quotas, envelope strictness, content coding."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.addCleanup(alarm.reset_limits)
        self.addCleanup(mcp_rpc.reset_limits)
        self.client_id, self.secret = self.new_client()
        self.access_token = self.tokens(self.client_id, self.secret)[0]["access_token"]
        self.wire_audit()

    async def test_source_quota_is_charged_before_the_token_lookup(self):
        with mock.patch.object(mcp_rpc, "SOURCE_LIMIT", 2), \
                mock.patch.object(mcp_oauth, "authenticate_access", wraps=mcp_oauth.authenticate_access) as lookup:
            for _ in range(2):
                self.assertEqual((await self.rpc("ping", token="hmcp1.unknown")).status, 401)
            limited = await self.rpc("ping", token="hmcp1.unknown")
            self.assertEqual((limited.status, await limited.json()), (429, {"error": "rate_limited"}))
            self.assertIn("Retry-After", limited.headers)
            self.assertEqual((await self.rpc("ping")).status, 429)  # a valid token shares the source budget
        self.assertEqual(lookup.call_count, 2)

    async def test_source_key_is_the_trusted_proxy_source(self):
        with mock.patch.object(mcp_rpc.consent_context, "login_ip", side_effect=ValueError("synthetic")):
            refused = await self.rpc("ping")
        self.assertEqual((refused.status, await refused.json()), (400, {"error": "invalid_request"}))
        with mock.patch.object(mcp_rpc, "SOURCE_LIMIT", 1):
            for first, second in (("2001:db8::1", "2001:db8::2"), ("::ffff:192.0.2.7", "192.0.2.7")):
                mcp_rpc.reset_limits()
                with self.subTest(first=first), \
                        mock.patch.object(mcp_rpc.consent_context, "login_ip", side_effect=[first, second]):
                    self.assertEqual((await self.rpc("ping")).status, 200)
                    self.assertEqual((await self.rpc("ping")).status, 429)
            mcp_rpc.reset_limits()
            with mock.patch.object(mcp_rpc.consent_context, "login_ip", side_effect=["198.51.100.1", "198.51.100.2"]):
                self.assertEqual((await self.rpc("ping")).status, 200)
                self.assertEqual((await self.rpc("ping")).status, 200)

    async def test_source_table_is_separate_from_the_alarm_quotas(self):
        """Review r2: saturating the MCP source table leaves alarm mode/ack quotas alone, and vice versa."""
        with mock.patch.object(mcp_rpc.SOURCE_LIMITS, "max_buckets", 2), \
                mock.patch.object(mcp_rpc.consent_context, "login_ip",
                                  side_effect=["198.51.100.1", "198.51.100.2", "198.51.100.3"]):
            for _ in range(2):
                self.assertEqual((await self.rpc("ping", token="hmcp1.unknown")).status, 401)
            self.assertEqual((await self.rpc("ping", token="hmcp1.unknown")).status, 429)
        moment = time.time()
        for actor in ("owner", "spouse"):
            self.assertIsNone(alarm.take_quota(("mode", actor), 10, 60.0, moment))
            self.assertIsNone(alarm.take_quota(("ack", actor), 10, 60.0, moment))
        mcp_rpc.reset_limits()
        with mock.patch.object(alarm, "_MAX_BUCKETS", 0):
            self.assertIsNotNone(alarm.take_quota(("mode", "other"), 10, 60.0, moment))
            self.assertEqual((await self.rpc("ping")).status, 200)

    async def test_a_full_source_table_still_gives_a_grant_its_first_bucket(self):
        """Review r3: source and grant buckets have independent capacity."""
        moment = time.time()
        with mock.patch.object(mcp_rpc.SOURCE_LIMITS, "max_buckets", 2), \
                mock.patch.object(mcp_rpc.GRANT_LIMITS, "max_buckets", 1), \
                mock.patch.object(mcp_rpc.consent_context, "login_ip", return_value="198.51.100.9"):
            for source in ("198.51.100.9", "198.51.100.10"):  # the caller's source, then public noise
                self.assertIsNone(mcp_rpc.SOURCE_LIMITS.take(("mcp", "source", source), 10, 60.0, moment))
            self.assertIsNotNone(mcp_rpc.SOURCE_LIMITS.take(("mcp", "source", "198.51.100.11"), 10, 60.0, moment))
            fresh = self.tokens(self.client_id, self.secret, user="viewer")[0]["access_token"]
            self.assertEqual((await self.rpc("ping", token=fresh)).status, 200)  # its first grant bucket
            self.assertEqual((await self.rpc("ping")).status, 429)  # the grant table holds 1 bucket here
        self.assertIsNone(alarm.take_quota(("mode", "owner"), 10, 60.0, moment))

    async def test_listener_never_inflates_request_bodies(self):
        """Review r3: start_web disables decompression, so a gzip body is never inflated (and the 415 holds)."""
        import gzip

        from aiohttp import ClientSession, http_parser

        from hestia import web

        inflated = []
        original = http_parser.DeflateBuffer.feed_data

        def spy(buffer, chunk, size):
            inflated.append(size)
            return original(buffer, chunk, size)

        bomb = gzip.compress(b"[" + b" " * (4 * 1024 * 1024) + b"]")
        headers = {"Authorization": "Bearer " + self.access_token, **JSON, "Content-Encoding": "gzip"}
        with mock.patch.object(http_parser.DeflateBuffer, "feed_data", spy):
            response = await self.client.post("/api/mcp", data=bomb, headers=headers)  # default test server
            self.assertEqual(response.status, 415)
            self.assertTrue(inflated)  # the spy sees aiohttp's default inflation
            inflated.clear()
            handle = await web.start_web(self.rt, "127.0.0.1", 0)
            try:
                url = "http://127.0.0.1:%d" % handle.address[1]
                async with ClientSession() as session:
                    for path in ("/api/mcp", "/api/name"):
                        async with session.post(url + path, data=bomb, headers=headers) as live:
                            self.assertIn(live.status, (400, 401, 403, 415), path)
                            if path == "/api/mcp":
                                self.assertEqual(live.status, 415)
            finally:
                await web.stop_web(handle)
        self.assertEqual(inflated, [])

    async def test_grant_quota_is_charged_before_parsing(self):
        with mock.patch.object(mcp_rpc, "HANDSHAKE_LIMIT", 3):
            note = await self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self.assertEqual(note.status, 202)
            batch = await self.send([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
            self.assertEqual((await batch.json())["error"]["code"], -32600)
            self.assertEqual((await self.send("{not json")).status, 400)
            for message in ({"jsonrpc": "2.0", "method": "notifications/initialized"}, "{not json",
                            {"jsonrpc": "2.0", "id": 1, "method": "ping"}):
                with self.subTest(message=message):
                    self.assertEqual((await self.send(message)).status, 429)

    async def test_envelope_rejects_null_ids_and_non_string_tool_names(self):
        null_id = await (await self.send({"jsonrpc": "2.0", "id": None, "method": "ping"})).json()
        self.assertEqual(null_id, {"jsonrpc": "2.0", "id": None,
                                   "error": {"code": -32600, "message": "Invalid request"}})
        for name in (["alarm_status"], {"a": 1}, 5, None):
            with self.subTest(name=name):
                response = await self.rpc("tools/call", {"name": name})
                self.assertEqual(response.status, 200)
                self.assertEqual((await response.json())["error"]["code"], -32602)

    async def test_protocol_version_header_is_validated_before_dispatch(self):
        for version in mcp_rpc.PROTOCOL_VERSIONS:
            with self.subTest(version=version):
                self.assertEqual((await self.rpc("ping", headers={"MCP-Protocol-Version": version})).status, 200)
        with mock.patch.object(mcp_rpc.mcp_tools, "live_permissions") as permissions:
            for headers in ({"MCP-Protocol-Version": "2024-11-05"}, {"MCP-Protocol-Version": ""}):
                with self.subTest(headers=headers):
                    response = await self.rpc("tools/list", headers=headers)
                    self.assertEqual(response.status, 400)
                    self.assertEqual((await response.json())["error"]["code"], -32600)
            from multidict import CIMultiDict

            twice = CIMultiDict([("MCP-Protocol-Version", "2025-06-18"), ("MCP-Protocol-Version", "2025-06-18")])
            response = await self.client.post("/api/mcp", data=json.dumps({"jsonrpc": "2.0", "id": 1,
                                                                           "method": "tools/list"}),
                                              headers=CIMultiDict([("Authorization", "Bearer " + self.access_token),
                                                                   *JSON.items(), *twice.items()]))
            self.assertEqual(response.status, 400)
            permissions.assert_not_called()

    async def test_content_encoding_is_refused(self):
        import gzip
        import zlib

        raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
        headers = {"Authorization": "Bearer " + self.access_token, **JSON}
        for coding, body in (("gzip", gzip.compress(raw)), ("deflate", zlib.compress(raw)),
                             ("gzip, identity", gzip.compress(raw)), ("x-synthetic", raw)):
            with self.subTest(coding=coding):
                response = await self.client.post("/api/mcp", data=body,
                                                  headers={**headers, "Content-Encoding": coding})
                self.assertEqual((response.status, await response.json()),
                                 (415, {"error": "unsupported_content_encoding"}))
        plain = await self.rpc("ping", headers={"Content-Encoding": "identity"})
        self.assertEqual(plain.status, 200)

    async def test_content_encoding_is_refused_by_the_middleware_before_auth(self):
        """Review r2: the 415 comes from the web middleware, before the token lookup or any body read."""
        import gzip

        bomb = gzip.compress(b"[" + b" " * (8 * 1024 * 1024) + b"]")
        with mock.patch.object(mcp_oauth, "authenticate_access") as lookup, \
                mock.patch.object(mcp_rpc.consent_context, "login_ip") as source:
            for path in ("/api/mcp", "/api/mcp/"):
                for headers in ({}, {"Authorization": "Bearer hmcp1.unknown"}):
                    with self.subTest(path=path, headers=headers):
                        response = await self.client.post(path, data=bomb, headers={
                            **headers, **JSON, "Content-Encoding": "gzip"})
                        self.assertEqual((response.status, await response.json()),
                                         (415, {"error": "unsupported_content_encoding"}))
            lookup.assert_not_called()
            source.assert_not_called()
        self.assertIsNone(mcp_rpc.encoded_body(mock.Mock(path="/api/mcp/token")))


class AuditTests(_Rpc, McpHttpBase):
    """One ``mcp_tool_call`` row per dispatched tools/call: who, which grant, client and tool, and the outcome."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.addCleanup(alarm.reset_limits)
        self.addCleanup(mcp_rpc.reset_limits)
        self.client_id, self.secret = self.new_client()
        body, self.grant_id = self.tokens(self.client_id, self.secret)
        self.access_token = body["access_token"]
        self.wire_audit()

    def row(self, outcome, *, tool="alarm_status", grant=None, actor="admin"):
        return (actor, "mcp_tool_call", grant or self.grant_id, f"client={self.client_id} tool={tool}", outcome)

    async def test_a_successful_call_is_audited_without_arguments_or_results(self):
        result = await self.call("alarm_status", {})
        self.assertFalse(result["isError"], result)
        self.assertEqual(self.audit_rows(), [self.row("ok")])
        stored = json.dumps(self.audit_rows())
        for secret in (self.access_token, "auto", "{}", "arguments"):
            self.assertNotIn(secret, stored)
        cookie = {"Cookie": "hestia_session=" + auth.make_session("admin", now=web._now(), secret=SECRET)}
        feed = await self.client.get("/api/audit", headers=cookie)
        self.assertEqual(feed.status, 200, await feed.text())
        event = (await feed.json())["events"][0]
        self.assertEqual((event["actor"], event["action"], event["target"], event["result"]),
                         ("admin", "mcp_tool_call", self.grant_id, "ok"))

    async def test_refused_calls_are_audited_with_their_code(self):
        narrow, narrow_grant = self.tokens(self.client_id, self.secret, scope="hestia.budget.read")
        await self.call("alarm_status", token=narrow["access_token"])
        viewer, viewer_grant = self.tokens(self.client_id, self.secret, user="viewer")
        await self.call("alarm_status", token=viewer["access_token"])
        await self.call("alarm_status", {"extra": 1})
        unknown = await self.rpc("tools/call", {"name": "synthetic_unknown_tool", "arguments": {"x": 1}})
        self.assertEqual((await unknown.json())["error"]["code"], -32602)
        with mock.patch.object(mcp_tools, "call", side_effect=RuntimeError("synthetic")), \
                self.assertLogs("hestia.mcp_rpc", "ERROR") as logs:
            crashed = await self.call("alarm_status")
        self.assertEqual([record.getMessage() for record in logs.records], ["MCP tool alarm_status failed (RuntimeError)"])
        self.assertEqual(crashed["structuredContent"]["error"]["code"], "internal_error")
        with mock.patch.object(mcp_rpc, "CALL_LIMIT", 0):
            self.assertEqual((await self.rpc("tools/call", {"name": "alarm_status"})).status, 429)
        self.assertEqual(self.audit_rows(), [
            self.row("insufficient_scope", grant=narrow_grant), self.row("forbidden", grant=viewer_grant, actor="viewer"),
            self.row("invalid_arguments"), self.row("invalid_params", tool="unknown"), self.row("internal_error"),
            self.row("rate_limited")])
        self.assertNotIn("synthetic_unknown_tool", json.dumps(self.audit_rows()))

    async def test_refusals_over_the_quota_write_one_row_a_minute(self):
        with mock.patch.object(mcp_rpc, "CALL_LIMIT", 1):
            await self.rpc("tools/call", {"name": "synthetic_unknown_tool"})  # unknown names spend the quota too
            for name in ("synthetic_unknown_tool", "alarm_status", "alarm_status"):
                self.assertEqual((await self.rpc("tools/call", {"name": name})).status, 429)
        self.assertEqual(self.audit_rows(), [self.row("invalid_params", tool="unknown"),
                                             self.row("rate_limited", tool="unknown")])

    async def test_the_feed_shows_your_own_calls_and_everybodys_to_an_administrator(self):
        viewer = self.tokens(self.client_id, self.secret, user="viewer")[0]["access_token"]
        await self.call("alarm_status")
        await self.call("alarm_status", token=viewer)
        store_sql.append_audit(self.audit_engine, actor="system", action="boot", ts=web._now())
        for user, expected in (("admin", ["system", "viewer", "admin"]), ("viewer", ["system", "viewer"])):
            cookie = {"Cookie": "hestia_session=" + auth.make_session(user, now=web._now(), secret=SECRET)}
            feed = await (await self.client.get("/api/audit", headers=cookie)).json()
            self.assertEqual([event["actor"] for event in feed["events"]], expected)

    async def test_the_feed_keeps_its_published_cap(self):
        for action in ("boot", store_sql.AUDIT_TOOL_CALL):  # 60 tool calls are the newest rows
            for _ in range(200 if action == "boot" else 60):
                store_sql.append_audit(self.audit_engine, actor="admin", action=action, ts=web._now())
        cookie = {"Cookie": "hestia_session=" + auth.make_session("admin", now=web._now(), secret=SECRET)}
        events = (await (await self.client.get("/api/audit", headers=cookie)).json())["events"]
        actions = [event["action"] for event in events]
        self.assertEqual((len(actions), actions.count(store_sql.AUDIT_TOOL_CALL)), (200, 50))

    async def shut_down_mid_call(self, *, drain, release_after):
        """Stop a server whose earlier cleanup fails while it serves a tool call its shutdown cancels."""
        started, release = asyncio.Event(), asyncio.Event()

        async def slow(*_args, **_kwargs):
            started.set()
            await release.wait()
            return mcp_tools.error_result("unavailable")

        async def broken(_app):
            yield
            raise RuntimeError("synthetic cleanup failure")

        app = web.make_app(self.rt)
        app.cleanup_ctx.insert(0, broken)
        self.client = TestClient(TestServer(app))
        with quiet_startup():
            await self.client.server.start_server(shutdown_timeout=0.05)
        await self.client.start_server()
        self.wire_audit()
        with mock.patch.object(mcp_tools, "call", slow), mock.patch.object(mcp_rpc, "AUDIT_DRAIN", drain):
            request = asyncio.ensure_future(self.rpc("tools/call", {"name": "alarm_status"}))
            request.add_done_callback(lambda _: started.set())  # a call that fails early ends the wait too
            try:
                await asyncio.wait_for(started.wait(), 10)
                if request.done():
                    self.fail(await request.result().text())
            finally:
                asyncio.get_running_loop().call_later(release_after, release.set)
                try:
                    with self.assertRaisesRegex(RuntimeError, "synthetic cleanup failure"):
                        await self.client.server.close()
                    rows = self.audit_rows()
                finally:
                    await self.client.session.close()
                    request.cancel()
                    await asyncio.gather(request, return_exceptions=True)
                    await release.wait()
        return rows

    async def test_a_call_cancelled_by_shutdown_still_reaches_its_audit_row(self):
        self.assertEqual(await self.shut_down_mid_call(drain=5.0, release_after=0.5), [self.row("unavailable")])

    async def test_shutdown_reports_the_calls_it_stops_waiting_for(self):
        with self.assertLogs("hestia.mcp_rpc", "WARNING") as logs:
            rows = await self.shut_down_mid_call(drain=0.01, release_after=1.0)
        self.assertIn("1 MCP tool call(s) unfinished", logs.output[0])
        self.assertEqual(rows, [])

    async def test_unauthenticated_and_protocol_requests_are_not_audited(self):
        self.assertEqual((await self.rpc("tools/call", {"name": "alarm_status"}, token="hmcp1.unknown")).status, 401)
        missing = await self.client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                           "params": {"name": "alarm_status"}})
        self.assertEqual(missing.status, 401)
        for method, params in (("initialize", {}), ("tools/list", None), ("ping", None)):
            self.assertEqual((await self.rpc(method, params)).status, 200)
        notification = await self.send({"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "alarm_status"}})
        self.assertEqual(notification.status, 202)
        self.assertEqual(self.audit_rows(), [])

    async def test_an_unrecorded_call_is_refused_without_its_result(self):
        with mock.patch.object(mcp_rpc.store_sql, "append_audit", side_effect=RuntimeError("synthetic")), \
                self.assertLogs("hestia.mcp_rpc", "WARNING") as logs:
            response = await self.rpc("tools/call", {"name": "alarm_status"})
            body = await response.json()
            self.assertEqual((response.status, body), (200, {"jsonrpc": "2.0", "id": 1, "error": {
                "code": -32603, "message": "The call could not be audited"}}))
            narrow = self.tokens(self.client_id, self.secret, scope="hestia.budget.read")[0]["access_token"]
            refused = await self.call("alarm_status", token=narrow)  # a refusal discloses nothing: unchanged
        self.assertEqual(refused["structuredContent"]["error"]["code"], "insufficient_scope")
        self.assertNotIn("synthetic", "".join(logs.output))
        self.assertIn("RuntimeError", logs.output[0])
        self.client.server.app[web._RT_KEY].audit_engine = None
        with self.assertLogs("hestia.mcp_rpc", "WARNING") as unwired_logs:
            unwired = await (await self.rpc("tools/call", {"name": "alarm_status"})).json()
        self.assertIn("LookupError", unwired_logs.output[0])
        self.assertEqual(unwired["error"]["code"], -32603)
        self.assertNotIn("result", unwired)
        self.assertEqual(self.audit_rows(), [])


class HelperTests(McpServiceBase):
    def test_arguments(self):
        tool = mcp_tools.TOOLS["budget_transactions"]
        self.assertIsNone(mcp_tools.arguments(tool, []))
        self.assertIsNone(mcp_tools.arguments(tool, {}))
        for invalid in ({"limit": True}, {"limit": 101}, {"query": 5}, {"kind": "gift"}, {"period": "26"},
                        {"query": ""}, {"query": "x\x00"}, {"query": "x\ud800"}, {"cursor": "x" * 8193}, {"other": "x"}):
            with self.subTest(invalid=invalid):
                self.assertIsNone(mcp_tools.arguments(tool, {"period": "2026", **invalid}))
        self.assertEqual(mcp_tools.arguments(tool, {"period": "2026-11", "limit": 5, "kind": "income"}),
                         [("period", "2026-11"), ("limit", "5"), ("kind", "income")])
        self.assertEqual(mcp_tools.arguments(mcp_tools.TOOLS["budget_recurring"], None), [])

    def test_an_integral_float_is_an_integer_argument(self):
        tool = mcp_tools.TOOLS["budget_transactions"]

        def limit(text):
            return mcp_tools.arguments(tool, json.loads('{"period": "2026", "limit": %s}' % text))

        for text, value in (("5.0", "5"), ("1e1", "10"), ("1.0", "1"), ("100.0", "100")):
            with self.subTest(text=text):
                self.assertEqual(limit(text), [("period", "2026"), ("limit", value)])
        for text in ("5.5", "0.0", "-0.0", "-5.0", "101.0", "NaN", "Infinity", "-Infinity", "1e400", "true", '"5"',
                     '"5.0"', "null"):
            with self.subTest(text=text):
                self.assertIsNone(limit(text))
        for field in ("category_id", "query", "currency", "period"):  # only integer arguments take a number
            with self.subTest(field=field):
                self.assertIsNone(mcp_tools.arguments(tool, {"period": "2026", field: 2026.0}))
        wide = replace(tool, required=(), properties={"limit": {"type": "integer", "minimum": -2**60,
                                                                "maximum": 2**60}})
        for value, expected in ((2.0**53 - 1, 2**53 - 1), (1 - 2.0**53, 1 - 2**53), (2**53 + 1, 2**53 + 1)):
            self.assertEqual(mcp_tools.arguments(wide, {"limit": value}), [("limit", str(expected))])
        for value in (2.0**53, -(2.0**53), 2.0**60):  # past 2**53 - 1 a float may have been rounded already
            self.assertIsNone(mcp_tools.arguments(wide, {"limit": value}))

    def test_sanitize(self):
        dirty = {
            "a": "x\x00y\tz\n", "next_cursor": "c" * 5000, "b": ["d" * 5000, 3, None], 1: True,
            "income_suggestions": [{
                "entry_reference": "ref\x07-" + ("e" * 5000),
                "annotation": {"label": "Synthetic\x00label\nkept", "display_label": "Shown\x07text"},
            }],
        }
        clean = mcp_tools.sanitize(dirty)
        self.assertEqual(clean["a"], "xy\tz\n")
        self.assertEqual(len(clean["next_cursor"]), 5000)
        self.assertEqual(len(clean["b"][0]), mcp_tools.MAX_STRING)
        self.assertEqual(clean["b"][1:], [3, None])
        self.assertIs(clean["1"], True)
        self.assertEqual(len(clean["income_suggestions"][0]["entry_reference"]), mcp_tools.MAX_STRING)
        self.assertNotIn("\x07", clean["income_suggestions"][0]["entry_reference"])
        self.assertEqual(clean["income_suggestions"][0]["annotation"], {
            "label": "Syntheticlabel\nkept", "display_label": "Showntext"})
        with mock.patch.object(mcp_tools, "MAX_RESULT_BYTES", 10):
            self.assertEqual(mcp_tools.success_result({"a": "b" * 20})["structuredContent"]["error"]["code"],
                             "too_large")

    def test_mcp_credential_rechecks_liveness_and_ceiling(self):
        client_id, secret = self.new_client()
        body, grant_id = self.tokens(client_id, secret)
        access = mcp_oauth.authenticate_access(body["access_token"])
        credential = mcp_tools._credential(access, mcp_oauth.SCOPE_BUDGET, "admin")
        self.assertEqual(credential.mcp_ceiling, {"budget.view", "alarm.view"})
        self.assertEqual(credential.mcp_scope, mcp_oauth.SCOPE_BUDGET)
        with self.sessions() as session:
            ingress_credential.verify_request_binding(session, "admin", "budget.view")
            with self.assertRaises(BudgetAccessDenied) as raised:
                with ingress_credential.bound(credential):
                    ingress_credential.verify_request_binding(session, "admin", "budget.edit")
            self.assertEqual(raised.exception.status, 403)
            with ingress_credential.bound(credential):
                ingress_credential.verify_request_binding(session, "admin", "budget.view")
        mcp_oauth.revoke_grant(grant_id, actor="admin", admin=False)
        with self.sessions() as session, ingress_credential.bound(credential):
            with self.assertRaises(BudgetAccessDenied) as raised:
                ingress_credential.verify_request_binding(session, "admin", "budget.view")
            self.assertEqual(raised.exception.status, 401)


class BudgetToolTests(_Rpc, unittest.IsolatedAsyncioTestCase):
    """The analytics fixture (owner alice), reached through the MCP tools instead of the HTTP reads."""

    rows = analytics_fixture.BudgetAnalyticsAPITests.rows
    token = analytics_fixture.BudgetAnalyticsAPITests.token
    headers = analytics_fixture.BudgetAnalyticsAPITests.headers
    post = analytics_fixture.BudgetAnalyticsAPITests.post
    annotation = analytics_fixture.BudgetAnalyticsAPITests.annotation
    new_client = McpServiceBase.new_client
    pending = McpServiceBase.pending
    code = McpServiceBase.code
    tokens = McpServiceBase.tokens

    async def asyncSetUp(self):
        patch = mock.patch.dict(os.environ, env())
        patch.start()
        self.addCleanup(patch.stop)
        await analytics_fixture.BudgetAnalyticsAPITests.asyncSetUp(self)
        self.addCleanup(alarm.reset_limits)
        self.addCleanup(mcp_rpc.reset_limits)
        self.client_id, self.secret = self.new_client()
        self.access_token = self.tokens(self.client_id, self.secret, user="alice")[0]["access_token"]
        self.wire_audit()

    async def test_budget_tools(self):
        names = [tool["name"] for tool in (await (await self.rpc("tools/list")).json())["result"]["tools"]]
        self.assertEqual(names[:6], ["budget_overview", "budget_month", "budget_transactions", "budget_recurring",
                                     "budget_forecast", "budget_accounts"])
        overview = await self.call("budget_overview", {"period": "2026-11"})
        self.assertFalse(overview["isError"], overview)
        page = await self.call("budget_transactions", {"period": "2026", "limit": 1.0})
        self.assertFalse(page["isError"], page)
        self.assertEqual(len(page["structuredContent"]["transactions"]), 1)
        self.assertNotIn("Bob private", json.dumps(page))
        for name, arguments in (("budget_month", {"period": "2026-11"}), ("budget_recurring", None),
                                ("budget_forecast", {"months": 2, "currency": "EUR"})):
            with self.subTest(name=name):
                self.assertFalse((await self.call(name, arguments))["isError"])
        invalid = await self.call("budget_month", {"period": "2026-13"})
        self.assertEqual(invalid["structuredContent"]["error"]["code"], "invalid_arguments")
        unknown = await self.call("budget_transactions", {"period": "2026", "category_id": "unknown"})
        self.assertTrue(unknown["isError"])

    async def test_the_month_tool_says_the_same_as_the_web(self):
        """This month's mortgage is paid, and the rent that covers it hasn't come yet."""
        ids, rows = {}, []
        for name, day, amount, kind in (("salary", "2026-10-28", "8000", "income"), ("rent", "2026-10-27", "2000", "income"),
                                        ("mortgage", "2026-11-05", "2000", "expense")):
            saved = await self.post("category-create", {"name": f"Synthetic {name}"})
            ids[name] = (await saved.json())["category"]["id"]
            rows.append((transaction(f"synthetic-{name}", amount=amount, booking_date=day, transaction_date=day,
                                     credit_debit_indicator="CRDT" if kind == "income" else "DBIT",
                                     remittance_information=[f"Synthetic {name}"]), ids[name], kind))
        self.store.commit_snapshot("bank", Snapshot(web._now() + 31536000, (
            AccountSnapshot(budget_fixture.PRIVATE_A, (), (self.debit, *(row for row, _, _ in rows))),
            AccountSnapshot("ALICE-SYNTHETIC-CREDIT", (), (self.credit,))), "2026-01-01", "2026-12-31"))
        for row, category, kind in rows:
            annotated = await self.post("annotation", self.annotation(
                entry_reference=row["entry_reference"], expected_fingerprint=financial_fingerprint(row),
                category_id=category, kind=kind))
            self.assertEqual(annotated.status, 200, await annotated.text())
        config = json.dumps({"alice": {"income_category_ids": [ids["salary"]], "pass_through": {
            "rent_category_id": ids["rent"], "mortgage_category_id": ids["mortgage"]}}})
        now = datetime(2026, 11, 15, 12, tzinfo=timezone.utc).timestamp()
        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: config}), \
                mock.patch.object(analytics_views.BudgetAnalyticsViews, "_now", return_value=now):
            for period in (None, "2026-10"):
                with self.subTest(period=period):
                    arguments = {} if period is None else {"period": period}
                    response = await self.client.get("/api/budget/analytics/monthly-budget", params=arguments, headers={
                        **self.headers(), "X-Hestia-Contract-Version": api_contract.CONTRACT_VERSION})
                    page = await response.json()
                    # The assistant doesn't get these.
                    del page["pace"], page["pass_through"]["mortgage_debit_keys"]
                    found = (await self.call("budget_month", arguments))["structuredContent"]
                    self.assertIn("income_suggestions", found)
                    # The assistant also gets how long the savings last. Nobody has a savings account here.
                    self.assertIsNone(found["savings_runway"])
                    self.assertEqual(found, page)
                    self.assertEqual((found["month_result"]["period"], found["month_result"]["move"]["direction"]),
                                     ("2026-10", "from_savings"))
                    self.assertEqual(found["forecast"] is None, period is not None)
                    if period is None:
                        self.assertEqual(found["pass_through"]["expected_rent"], "2000")
                        # The assistant gets what is left after the fixed payments, per day and per week.
                        self.assertEqual(found["forecast"]["allowance"]["days"], found["forecast"]["everyday"]["days_left"] + 1)

    async def test_the_month_tool_returns_income_suggestions_within_viewer_permissions(self):
        tools = (await (await self.rpc("tools/list")).json())["result"]["tools"]
        month_tool = next(tool for tool in tools if tool["name"] == "budget_month")
        self.assertIn("income_suggestions", month_tool["description"])
        self.assertIn("only a person", month_tool["description"])
        saved = await self.post("category-create", {"name": "Synthetic salary"})
        salary_id = (await saved.json())["category"]["id"]
        rows = [
            transaction(ref, amount="8000", booking_date=day, transaction_date=day, credit_debit_indicator="CRDT",
                        remittance_information=[f"Synthetic salary {day}"])
            for ref, day in (("synthetic-salary-sep", "2026-09-28"), ("synthetic-salary-oct", "2026-10-28"),
                             ("synthetic-salary-nov", "2026-11-23"))
        ]
        self.store.commit_snapshot("bank", Snapshot(web._now() + 31536000, (
            AccountSnapshot(budget_fixture.PRIVATE_A, (), (self.debit, *rows)),
            AccountSnapshot("ALICE-SYNTHETIC-CREDIT", (), (self.credit,))), "2026-01-01", "2026-12-31"))
        with self.sessions.begin() as session:
            for row in rows:
                session.add(db.BudgetTransactionMetadata(
                    account_id=self.alice_id, entry_reference=row["entry_reference"], owner="alice", version=1,
                    ledger_fingerprint=financial_fingerprint(row),
                    payload_json=json.dumps({"debtor_name": "Synthetic\x07Employer"}),
                    source="api", observed_at=1.0))
        for row in rows:
            annotated = await self.post("annotation", self.annotation(
                entry_reference=row["entry_reference"], expected_fingerprint=financial_fingerprint(row),
                category_id=salary_id, kind="income"))
            self.assertEqual(annotated.status, 200, await annotated.text())

        config = json.dumps({"alice": {"income_category_ids": [salary_id], "income_window_start_day": 26}})
        now = datetime(2026, 11, 24, 12, tzinfo=timezone.utc).timestamp()
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.provision_budget_owner("alice", path=self.path)
        grant_id = "a" * 64
        with self.sessions.begin() as session:
            session.add(db.User(username="helper", password_hash="unused", role="viewer"))
            session.add(db.User(username="household_only", password_hash="unused", role="viewer"))
            session.flush()
            session.add(db.PermissionGrant(username="helper", permission_id="budget.view", target_owner="alice"))
            session.add(db.PermissionGrant(username="household_only", permission_id="household.view",
                                           target_owner="alice"))
            session.add(db.BudgetHouseholdMember(member_username="household_only", owner="alice", grant_id=grant_id))
        helper_tok = self.tokens(self.client_id, self.secret, user="helper")[0]["access_token"]
        household_tok = self.tokens(self.client_id, self.secret, user="household_only")[0]["access_token"]

        with mock.patch.dict(os.environ, {month_budget.MONTH_CONFIG_ENV: config}), \
                mock.patch.object(analytics_views.BudgetAnalyticsViews, "_now", return_value=now):
            for user, token in (("alice", self.access_token), ("helper", helper_tok)):
                with self.subTest(user=user):
                    web_resp = await self.client.get("/api/budget/analytics/monthly-budget", headers={
                        **self.headers(user), "X-Hestia-Contract-Version": api_contract.CONTRACT_VERSION})
                    self.assertEqual(web_resp.status, 200, await web_resp.text())
                    page = await web_resp.json()
                    del page["pace"]
                    if page["pass_through"] is not None:
                        page["pass_through"].pop("mortgage_debit_keys", None)
                    found = (await self.call("budget_month", token=token))["structuredContent"]
                    self.assertEqual(found, page)
                    self.assertEqual(len(found["income_suggestions"]), 1)
                    suggestion = found["income_suggestions"][0]
                    self.assertEqual((suggestion["entry_reference"], suggestion["period"],
                                      suggestion["suggested_period"]),
                                     ("synthetic-salary-nov", "2026-11", "2026-12"))
                    self.assertNotIn("\x07", json.dumps(found))

            helper_write = await self.post("annotation", self.annotation(
                entry_reference="synthetic-salary-nov", expected_fingerprint=financial_fingerprint(rows[-1]),
                expected_version=1, category_id=salary_id, kind="income", budget_period="2026-12"),
                headers={**self.headers("helper", origin=True),
                         "X-Hestia-Contract-Version": api_contract.CONTRACT_VERSION})
            self.assertEqual(helper_write.status, 403)

            household_web = await self.client.get("/api/budget/household/monthly-budget", headers={
                **self.headers("household_only"), "X-Budget-Grant": grant_id,
                "X-Hestia-Contract-Version": api_contract.CONTRACT_VERSION})
            self.assertEqual(household_web.status, 200, await household_web.text())
            self.assertNotIn("income_suggestions", (await household_web.json())["budget"])
            household_tools = (await (await self.rpc("tools/list", token=household_tok)).json())["result"]["tools"]
            self.assertNotIn("budget_month", [tool["name"] for tool in household_tools])
            refused = await self.call("budget_month", token=household_tok)
            self.assertEqual(refused["structuredContent"]["error"]["code"], "forbidden")

    async def test_the_accounts_tool_returns_balances(self):
        result = await self.call("budget_accounts")
        self.assertFalse(result["isError"], result)
        self.assertTrue(result["structuredContent"]["accounts"])
        self.assertLessEqual({"available", "debt", "fetched_at", "incomes"},
                             set(result["structuredContent"]["accounts"][0]))

    async def test_cashflow_projection_tool_via_mcp_json_rpc(self):
        from dataclasses import replace as dc_replace
        from hestia.budget.normalize import AccountSnapshot, Snapshot
        from tests import test_budget_api as budget_fixture
        from tests.test_budget_store import prepare_selected

        first_conn = dc_replace(
            self.config.connections[0],
            accounts=(budget_fixture.PRIVATE_A, "ALICE-SYNTHETIC-CREDIT", "ALICE-SYNTHETIC-EUR"),
        )
        self.config = dc_replace(self.config, connections=(first_conn, self.config.connections[1]))
        prepare_selected(self.store, self.config)
        eur_id = next(
            row.id for row in self.rows(db.BudgetAccount) if row.identification_hash == "ALICE-SYNTHETIC-EUR"
        )
        self.store.confirm_account_kind("alice", self.alice_id, "current", actor="alice")
        self.store.confirm_account_kind("alice", self.credit_id, "savings", actor="alice")
        self.store.confirm_account_kind("alice", eur_id, "current", actor="alice")
        self.store.commit_snapshot(
            "bank",
            Snapshot(
                web._now() + 31536000,
                (
                    AccountSnapshot(
                        budget_fixture.PRIVATE_A,
                        (
                            {
                                "name": "Available",
                                "balance_type": "ITAV",
                                "balance_amount": {"amount": "2500.00", "currency": "PLN"},
                            },
                            {
                                "name": "Booked",
                                "balance_type": "ITBD",
                                "balance_amount": {"amount": "2700.00", "currency": "PLN"},
                            },
                        ),
                        (self.debit,),
                    ),
                    AccountSnapshot(
                        "ALICE-SYNTHETIC-CREDIT",
                        (
                            {
                                "name": "Savings",
                                "balance_type": "ITAV",
                                "balance_amount": {"amount": "900.00", "currency": "PLN"},
                            },
                        ),
                        (self.credit,),
                    ),
                    AccountSnapshot(
                        "ALICE-SYNTHETIC-EUR",
                        (
                            {
                                "name": "Euro",
                                "balance_type": "ITAV",
                                "balance_amount": {"amount": "400.00", "currency": "EUR"},
                            },
                        ),
                        (),
                    ),
                ),
                "2026-01-01",
                "2026-12-31",
            ),
        )

        eval_day = (await self.call("budget_accounts"))["structuredContent"]["evaluation_date"]
        bad_ctrl = await self.call("budget_cashflow_projection", {
            "currency": "PLN",
            "horizon_days": 14,
            "include_credit_card_debt": True,
            "include_category_baselines": True,
            "scenarios": [
                {
                    "label": "Planned trip\x07",
                    "direction": "outflow",
                    "date": eval_day,
                    "amount": "120.00",
                    "status": "planned",
                },
            ],
        })
        self.assertTrue(bad_ctrl["isError"])
        self.assertEqual(bad_ctrl["structuredContent"]["error"]["code"], "invalid_arguments")

        # Multi-currency ambiguity (PLN + EUR) without currency parameter fails closed with invalid_arguments:
        ambiguous = await self.call("budget_cashflow_projection", {"horizon_days": 5})
        self.assertTrue(ambiguous["isError"])
        self.assertEqual(ambiguous["structuredContent"]["error"]["code"], "invalid_arguments")

        # Valid single-currency call verifies financial invariants (savings separate, holds not double-deducted,
        # scenarios marked non-guaranteed):
        accounts_payload = (await self.call("budget_accounts"))["structuredContent"]
        pln_totals = next(row for row in accounts_payload["totals"] if row["currency"] == "PLN")
        ok = await self.call("budget_cashflow_projection", {
            "currency": "PLN",
            "horizon_days": 10,
            "include_credit_card_debt": False,
            "include_category_baselines": True,
            "scenarios": [
                {"label": "Planned service", "direction": "outflow", "date": eval_day, "amount": "120.00"},
            ],
        })
        self.assertFalse(ok["isError"], ok)
        payload = ok["structuredContent"]
        self.assertTrue(payload["advisory"])
        self.assertFalse(payload["scenario_guarantee"])
        self.assertEqual(payload["currency"], "PLN")
        self.assertEqual(payload["horizon_days"], 10)
        self.assertEqual(len(payload["days"]), 10)
        self.assertEqual(payload["starting_position"]["current_available"], "2500")
        self.assertEqual(payload["starting_position"]["pending_holds_already_deducted"], "200")
        self.assertEqual(payload["starting_position"]["savings_available"], "900")
        self.assertEqual(payload["starting_position"]["current_available"], pln_totals["current"])
        self.assertEqual(payload["starting_position"]["savings_available"], pln_totals["savings"])
        self.assertEqual(payload["starting_position"]["starting_balance"], "2500")
        self.assertEqual(payload["days"][0]["opening_balance"], "2500")
        self.assertEqual(payload["days"][0]["closing_balance"], "2380")
        self.assertEqual(payload["days"][0]["events"][-1]["basis"], "scenario_planned")
        self.assertNotIn("Bob private", json.dumps(payload))

        for bad_args in ({"horizon_days": 0}, {"horizon_days": 95}, {"currency": "pln"}, {"extra": True}):
            with self.subTest(bad_args=bad_args):
                bad = await self.call("budget_cashflow_projection", bad_args)
                self.assertEqual(bad["structuredContent"]["error"]["code"], "invalid_arguments")

        # Both projection event cap (413 -> too_large) and MCP serialized byte cap map to too_large:
        from hestia.budget import cashflow as cashflow_mod

        with mock.patch.object(cashflow_mod, "MAX_CASHFLOW_EVENTS", 0):
            event_cap = await self.call("budget_cashflow_projection", {
                "currency": "PLN",
                "horizon_days": 5,
                "scenarios": [
                    {"label": "Cap check", "direction": "outflow", "date": eval_day, "amount": "10.00"},
                ],
            })
        self.assertEqual(event_cap["structuredContent"]["error"]["code"], "too_large")

        with mock.patch.object(mcp_tools, "MAX_RESULT_BYTES", 64):
            too_big = await self.call("budget_cashflow_projection", {"currency": "PLN", "horizon_days": 5})
        self.assertEqual(too_big["structuredContent"]["error"]["code"], "too_large")

        # Insufficient scope, outer + in-snapshot live permission loss, and live grant revocation fail closed:
        home_only = self.tokens(
            self.client_id, self.secret, user="alice", scope=mcp_oauth.SCOPE_HOME,
        )[0]["access_token"]
        denied = await self.call("budget_cashflow_projection", {"currency": "PLN"}, token=home_only)
        self.assertEqual(denied["structuredContent"]["error"]["code"], "insufficient_scope")

        with mock.patch.object(mcp_tools, "live_permissions", return_value=frozenset()):
            no_perm = await self.call("budget_cashflow_projection", {"currency": "PLN"})
        self.assertEqual(no_perm["structuredContent"]["error"]["code"], "forbidden")

        with mock.patch.object(ingress_credential, "_held_permissions", return_value=frozenset()):
            in_snapshot_no_perm = await self.call("budget_cashflow_projection", {"currency": "PLN"})
        self.assertEqual(in_snapshot_no_perm["structuredContent"]["error"]["code"], "forbidden")

        with mock.patch.object(mcp_oauth, "is_live", return_value=False):
            revoked = await self.call("budget_cashflow_projection", {"currency": "PLN"})
        self.assertEqual(revoked["structuredContent"]["error"]["code"], "unauthorized")

    async def test_budget_loans_tool_via_mcp_json_rpc(self):
        empty = await self.call("budget_loans")
        self.assertFalse(empty["isError"], empty)
        self.assertIs(empty["structuredContent"]["principal_balance_available"], False)
        self.assertEqual(empty["structuredContent"]["loans"], [])

        from hestia.budget import analytics_api as an_api
        store = an_api._store(b"mcp-loans-secret")
        store.bind_writer("alice", operation="mortgage-save", owner="alice")
        saved_alice = store.save_mortgage_schedule(
            "alice",
            schedule_id=None,
            label="Alice Loan NR KRD/2024/776655",
            amount="1800.00",
            currency="PLN",
            due_day=20,
            start_date="2026-10-01",
            end_date=None,
            remind_days_before=5,
            destination_kind="owner_inbox",
            enabled=True,
            expected_version=0,
        )
        store.bind_writer("alice", operation="mortgage-save", owner="alice")
        store.save_mortgage_schedule(
            "alice",
            schedule_id=None,
            label="Alice Disabled Loan",
            amount="500.00",
            currency="PLN",
            due_day=10,
            start_date="2026-10-01",
            end_date=None,
            remind_days_before=5,
            destination_kind="owner_inbox",
            enabled=False,
            expected_version=0,
        )
        store.bind_writer("bob", operation="mortgage-save", owner="bob")
        store.save_mortgage_schedule(
            "bob",
            schedule_id=None,
            label="Bob Private Mortgage",
            amount="3200.00",
            currency="PLN",
            due_day=15,
            start_date="2026-10-01",
            end_date=None,
            remind_days_before=5,
            destination_kind="owner_inbox",
            enabled=True,
            expected_version=0,
        )
        # Inject a populated MortgageSchedule.destination_target at the RPC projection boundary for non-vacuous check:
        from hestia.budget import analytics_views as an_views
        orig_models = an_views._mortgage_models

        def with_populated_target(owner_arg, rows):
            return [replace(item, destination_target="alice-private@example.test") for item in orig_models(owner_arg, rows)]

        with mock.patch.object(an_views, "_mortgage_models", side_effect=with_populated_target):
            res = await self.call("budget_loans", {"months": 3, "currency": "PLN"})
        self.assertFalse(res["isError"], res)
        payload = res["structuredContent"]
        self.assertIs(payload["principal_balance_available"], False)
        self.assertEqual(len(payload["loans"]), 2)
        enabled_loan = next(item for item in payload["loans"] if item["enabled"])
        disabled_loan = next(item for item in payload["loans"] if not item["enabled"])
        self.assertIn("••••6655", enabled_loan["label"])
        self.assertEqual(disabled_loan["status"], "disabled")
        self.assertIsNone(disabled_loan["next_due_date"])
        dumped = json.dumps(payload)
        self.assertNotIn("776655", dumped)
        self.assertNotIn("alice-private@example.test", dumped)
        self.assertNotIn("destination_target", dumped)
        self.assertNotIn("Bob Private Mortgage", dumped)

        for bad_args in ({"months": 0}, {"months": 13}, {"currency": "pln"}, {"extra": 1}):
            with self.subTest(bad_args=bad_args):
                bad = await self.call("budget_loans", bad_args)
                self.assertEqual(bad["structuredContent"]["error"]["code"], "invalid_arguments")

        home_only = self.tokens(
            self.client_id, self.secret, user="alice", scope=mcp_oauth.SCOPE_HOME,
        )[0]["access_token"]
        denied = await self.call("budget_loans", token=home_only)
        self.assertEqual(denied["structuredContent"]["error"]["code"], "insufficient_scope")

        with mock.patch.object(ingress_credential, "_held_permissions", return_value=frozenset()):
            in_snapshot_no_perm = await self.call("budget_loans", {"currency": "PLN"})
        self.assertEqual(in_snapshot_no_perm["structuredContent"]["error"]["code"], "forbidden")

        with mock.patch.object(mcp_oauth, "is_live", return_value=False):
            revoked = await self.call("budget_loans", {"currency": "PLN"})
        self.assertEqual(revoked["structuredContent"]["error"]["code"], "unauthorized")

    async def test_bank_sync_status_tool_via_mcp_json_rpc(self):
        now_ts = web._now()
        with self.sessions.begin() as session:
            session.merge(db.BudgetAccountDisplay(
                account_id=self.alice_id,
                product="Alice Main",
                currency="PLN",
                masked_suffix="4411",
                source="offline_import",
                observed_at=now_ts,
                imported_at=now_ts,
                digest="0" * 64,
            ))
            session.merge(db.BudgetComponent(
                account_id=self.alice_id,
                operation="balances",
                last_attempt=now_ts - 60,
                last_success=now_ts - 120,
                last_error="provider_timeout",
                failures=2,
                next_attempt=0,
            ))

        result = await self.call("bank_sync_status")
        self.assertFalse(result["isError"], result)
        payload = result["structuredContent"]
        self.assertFalse(payload["delegated"])
        self.assertGreaterEqual(payload["summary"]["connection_count"], 1)
        self.assertGreaterEqual(payload["summary"]["error_account_count"], 1)
        alice_acc = next(
            acc for acc in payload["connections"][0]["accounts"] if acc["account_id"] == self.alice_id
        )
        self.assertIn("4411", alice_acc["account_label"])
        self.assertNotIn("Bob private", json.dumps(payload))

        bad = await self.call("bank_sync_status", {"extra": "1"})
        self.assertEqual(bad["structuredContent"]["error"]["code"], "invalid_arguments")

        # The bank status doesn't need the analytics.
        with mock.patch.dict(os.environ, {"HESTIA_BUDGET_ANALYTICS_ENABLED": "0"}):
            self.assertEqual((await self.call("budget_accounts"))["structuredContent"]["error"]["code"], "unavailable")
            self.assertFalse((await self.call("bank_sync_status"))["isError"])

        coverage = ledger_coverage_meta_key(self.alice_id)
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=coverage, value="damaged"))
        damaged = await self.call("bank_sync_status")
        self.assertEqual(damaged["structuredContent"]["error"]["code"], "internal_error")
        with self.sessions.begin() as session:
            session.delete(session.get(db.AppMeta, coverage))

        home_only = self.tokens(
            self.client_id, self.secret, user="alice", scope=mcp_oauth.SCOPE_HOME,
        )[0]["access_token"]
        denied = await self.call("bank_sync_status", token=home_only)
        self.assertEqual(denied["structuredContent"]["error"]["code"], "insufficient_scope")

        # budget_http_available() disabled hides tool and returns unavailable:
        with mock.patch.dict(os.environ, {"HESTIA_BUDGET_HTTP_ENABLED": "0"}):
            off_tools = (await (await self.rpc("tools/list")).json())["result"]["tools"]
            self.assertNotIn("bank_sync_status", [t["name"] for t in off_tools])
            unavail = await self.call("bank_sync_status")
        self.assertEqual(unavail["structuredContent"]["error"]["code"], "unavailable")

        # Delegate call over /api/mcp masks component failures/errors, records delegated audit,
        # and refuses retargeting or mid-read revocation:
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.provision_budget_owner("alice", path=self.path)
        store_sql.provision_budget_owner("bob", path=self.path)
        with self.sessions.begin() as session:
            session.add(db.User(username="helper", password_hash="unused", role="viewer"))
            session.flush()
            session.add(db.PermissionGrant(username="helper", permission_id="budget.view", target_owner="alice"))
        helper_tok = self.tokens(self.client_id, self.secret, user="helper")[0]["access_token"]
        del_res = await self.call("bank_sync_status", token=helper_tok)
        self.assertFalse(del_res["isError"], del_res)
        del_payload = del_res["structuredContent"]
        self.assertTrue(del_payload["delegated"])
        self.assertIsNone(del_payload["summary"]["error_account_count"])
        del_alice_acc = next(
            acc for acc in del_payload["connections"][0]["accounts"] if acc["account_id"] == self.alice_id
        )
        self.assertEqual(del_alice_acc["components"]["balances"]["failures"], 0)
        self.assertEqual(del_alice_acc["components"]["balances"]["state"], "ok")

        def delegated_reads():
            return [row.subject_id for row in self.rows(db.BudgetAnalyticsAudit) if row.action == "bank_sync_status"]

        self.assertEqual(delegated_reads(), ["helper"])

        # Real post-resolution retargeting (mutating SQLite PermissionGrant from alice -> bob AFTER
        # _budget_owner resolved "alice") fails closed with forbidden and writes no delegated audit:
        from hestia.budget import sync_status
        orig_read_sync = sync_status.read_bank_sync_status

        def retarget_after_resolution(store_arg, principal_arg, **kwargs):
            with self.sessions.begin() as session:
                grant = session.query(db.PermissionGrant).filter_by(
                    username="helper", permission_id="budget.view",
                ).one()
                grant.target_owner = "bob"
            return orig_read_sync(store_arg, principal_arg, **kwargs)

        with mock.patch.object(sync_status, "read_bank_sync_status", side_effect=retarget_after_resolution):
            retargeted = await self.call("bank_sync_status", token=helper_tok)
        self.assertEqual(retargeted["structuredContent"]["error"]["code"], "forbidden")
        self.assertEqual(delegated_reads(), ["helper"])

        # Restore grant to alice, then revoke OAuth grant AFTER the SQLite snapshot completes
        # (right before require_request_binding) and confirm it fails closed with unauthorized:
        with self.sessions.begin() as session:
            grant = session.query(db.PermissionGrant).filter_by(
                username="helper", permission_id="budget.view",
            ).one()
            grant.target_owner = "alice"

        orig_binding = sync_status.require_request_binding

        def revoke_after_snapshot(sessions_arg, owner_arg, perms_arg):
            with self.sessions.begin() as session:
                mcp_oauth.revoke_user_grants(session, "helper")
            return orig_binding(sessions_arg, owner_arg, perms_arg)

        with mock.patch.object(sync_status, "require_request_binding", side_effect=revoke_after_snapshot):
            revoked = await self.call("bank_sync_status", token=helper_tok)
        self.assertEqual(revoked["structuredContent"]["error"]["code"], "unauthorized")
        self.assertEqual(delegated_reads(), ["helper"])

    async def test_recurring_and_forecast_never_use_receipt_enrichment(self):
        """Review r1 #1: after the owner's enriched read warmed the cache, the tools still read plain."""
        from hestia.budget import analytics_views, month_budget
        from hestia.budget.analytics_core import financial_fingerprint
        from tests.test_budget_store import transaction

        eval_day = (await self.call("budget_accounts"))["structuredContent"]["evaluation_date"]
        day_str = "10" if int(eval_day[8:10]) >= 10 else "01"
        now_ts = web._now()
        for idx, offset in enumerate((-3, -2, -1, 0)):
            ym = month_budget._shift_period(eval_day[:7], offset)
            bdate = f"{ym}-{day_str}"
            ref = f"invoice-series-{idx}"
            tx_payload = transaction(
                ref,
                amount="215.00",
                currency="PLN",
                booking_date=bdate,
                remittance_information=[f"Opaque Transfer Ref {idx}"],
            )
            with self.sessions.begin() as session:
                session.add(db.BudgetTransaction(
                    account_id=self.alice_id,
                    entry_reference=ref,
                    payload_json=json.dumps(tx_payload),
                    observed_at=now_ts,
                    source="api",
                    uncertain=False,
                ))
                session.flush()
                session.add(db.BudgetReceipt(
                    id=f"rcpt-{ref}",
                    owner="alice",
                    raw_shop_name="Invoice Shop",
                    status="confirmed",
                    source_kind="attachment",
                    document_kind="invoice",
                    receipt_date=bdate,
                    total_amount="215.00",
                    currency="PLN",
                    payment_method="card",
                    linked_account_id=self.alice_id,
                    linked_entry_ref=ref,
                    linked_fingerprint=financial_fingerprint(tx_payload),
                    linked_evidence="{}",
                    version=1,
                    created_at=now_ts,
                    updated_at=now_ts,
                ))
        analytics_views.clear_projection_cache()

        warm = await analytics_fixture.BudgetAnalyticsAPITests.get(self, "recurring")
        warm_text = await warm.text()
        self.assertEqual(warm.status, 200, warm_text)
        self.assertIn("Invoice Shop", warm_text)
        warm_forecast = await analytics_fixture.BudgetAnalyticsAPITests.get(
            self, "forecast", params={"months": "2"},
        )
        warm_forecast_text = await warm_forecast.text()
        self.assertEqual(warm_forecast.status, 200, warm_forecast_text)
        self.assertIn("Invoice Shop", warm_forecast_text)

        seen = []
        original = analytics_views.receipts_in_ceiling

        def spy():
            seen.append(original())
            return seen[-1]

        with mock.patch.object(analytics_views, "receipts_in_ceiling", spy):
            for name in ("budget_recurring", "budget_forecast", "budget_cashflow_projection", "budget_loans"):
                with self.subTest(name=name):
                    args = (
                        {"currency": "PLN", "horizon_days": 45}
                        if name == "budget_cashflow_projection"
                        else ({"months": 2} if name == "budget_forecast" else None)
                    )
                    res = await self.call(name, args)
                    self.assertFalse(res["isError"], res)
                    self.assertNotIn("Invoice Shop", json.dumps(res["structuredContent"]))
            self.assertEqual(seen, [False, False, False, False])
            again = await analytics_fixture.BudgetAnalyticsAPITests.get(self, "recurring")
            again_text = await again.text()
            self.assertEqual(again.status, 200, again_text)
            self.assertIn("Invoice Shop", again_text)
        self.assertEqual(seen, [False, False, False, False, True])

    async def test_catalog_phase_and_grant_revocation(self):
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.provision_budget_owner("alice", path=self.path)
        result = await self.call("budget_overview", {"period": "2026-11"})
        self.assertFalse(result["isError"], result)
        with mock.patch.object(mcp_tools, "_budget_owner", return_value="bob"):
            refused = await self.call("budget_overview", {"period": "2026-11"})
        self.assertEqual(refused["structuredContent"]["error"]["code"], "forbidden")
        self.assertEqual(RESOURCE, mcp_oauth.resource())
