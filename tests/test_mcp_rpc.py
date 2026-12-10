"""The remote MCP JSON-RPC endpoint, its read-only tools, and the MCP ingress-credential binding."""
from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from aiohttp import web as aioweb

from hestia import alarm, alarm_api, mcp_oauth, mcp_rpc, mcp_tools, store_sql
from hestia.budget import ingress_credential
from hestia.budget.views import BudgetAccessDenied
from tests import test_budget_analytics_api as analytics_fixture
from tests.mcp_fixture import ORIGIN, RESOURCE, McpHttpBase, McpServiceBase, env

JSON = {"Content-Type": "application/json"}


class _Rpc:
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
        self.client_id, self.secret = self.new_client()
        self.access_token = self.tokens(self.client_id, self.secret)[0]["access_token"]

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
        self.assertEqual(len(names), 6)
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
        with mock.patch.object(mcp_tools, "live_permissions",
                               side_effect=[frozenset({alarm.PERMISSION_VIEW}), frozenset()]):
            self.assertEqual((await self.call("alarm_status"))["structuredContent"]["error"]["code"], "forbidden")
        with mock.patch.object(mcp_oauth, "is_live", return_value=False):
            self.assertEqual((await self.call("alarm_status"))["structuredContent"]["error"]["code"], "unauthorized")
        viewer = self.tokens(self.client_id, self.secret, user="viewer")[0]["access_token"]
        denied = await self.call("alarm_status", token=viewer)
        self.assertEqual(denied["structuredContent"]["error"]["code"], "forbidden")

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


class HelperTests(McpServiceBase):
    def test_arguments_and_sanitize(self):
        tool = mcp_tools.TOOLS["budget_transactions"]
        self.assertIsNone(mcp_tools.arguments(tool, []))
        self.assertIsNone(mcp_tools.arguments(tool, {}))
        for invalid in ({"limit": True}, {"limit": 101}, {"query": 5}, {"kind": "gift"}, {"period": "26"},
                        {"query": ""}, {"cursor": "x" * 8193}, {"other": "x"}):
            with self.subTest(invalid=invalid):
                self.assertIsNone(mcp_tools.arguments(tool, {"period": "2026", **invalid}))
        self.assertEqual(mcp_tools.arguments(tool, {"period": "2026-11", "limit": 5, "kind": "income"}),
                         [("period", "2026-11"), ("limit", "5"), ("kind", "income")])
        self.assertEqual(mcp_tools.arguments(mcp_tools.TOOLS["budget_recurring"], None), [])
        dirty = {"a": "x\x00y\tz\n", "next_cursor": "c" * 5000, "b": ["d" * 5000, 3, None], 1: True}
        clean = mcp_tools.sanitize(dirty)
        self.assertEqual(clean["a"], "xy\tz\n")
        self.assertEqual(len(clean["next_cursor"]), 5000)
        self.assertEqual(len(clean["b"][0]), mcp_tools.MAX_STRING)
        self.assertEqual(clean["b"][1:], [3, None])
        self.assertIs(clean["1"], True)
        with mock.patch.object(mcp_tools, "MAX_RESULT_BYTES", 10):
            self.assertEqual(mcp_tools.success_result({"a": "b" * 20})["structuredContent"]["error"]["code"],
                             "too_large")

    def test_mcp_credential_rechecks_liveness_and_ceiling(self):
        client_id, secret = self.new_client()
        body, grant_id = self.tokens(client_id, secret)
        access = mcp_oauth.authenticate_access(body["access_token"])
        credential = mcp_tools._credential(access, "admin")
        self.assertEqual(credential.mcp_ceiling, {"budget.view", "alarm.view"})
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
        self.client_id, self.secret = self.new_client()
        self.access_token = self.tokens(self.client_id, self.secret, user="alice")[0]["access_token"]

    async def test_budget_tools(self):
        names = [tool["name"] for tool in (await (await self.rpc("tools/list")).json())["result"]["tools"]]
        self.assertEqual(names[:5], ["budget_overview", "budget_month", "budget_transactions", "budget_recurring",
                                     "budget_forecast"])
        overview = await self.call("budget_overview", {"period": "2026-11"})
        self.assertFalse(overview["isError"], overview)
        page = await self.call("budget_transactions", {"period": "2026", "limit": 1})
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

    async def test_catalog_phase_and_grant_revocation(self):
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.provision_budget_owner("alice", path=self.path)
        result = await self.call("budget_overview", {"period": "2026-11"})
        self.assertFalse(result["isError"], result)
        with mock.patch.object(mcp_tools, "_budget_owner", return_value="bob"):
            refused = await self.call("budget_overview", {"period": "2026-11"})
        self.assertEqual(refused["structuredContent"]["error"]["code"], "forbidden")
        self.assertEqual(RESOURCE, mcp_oauth.resource())
