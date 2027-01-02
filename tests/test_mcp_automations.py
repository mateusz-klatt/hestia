"""The remote MCP tools for home automations, through the real ``/api/mcp``. Every rule, device and phone is made up."""
from __future__ import annotations

import asyncio
import copy
import datetime
import itertools
import json
import os
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from sqlalchemy import select

from hestia import (alarm, auth, automations, db, mcp_automations, mcp_oauth, mcp_rpc, mcp_tools, proxy, store_sql,
                    web)
from hestia.automations import AutomationEngine, Rule
from hestia.registry import KLIMA_KEY, Registry
from tests.mcp_fixture import (ALL_SCOPES, RESOURCE, SECRET, McpHttpBase, McpServiceBase, authorize_params,
                               fragment_request, query_value)
from tests.test_mcp_rpc import _Rpc
from tests.test_proxy_unit import make_session

READ, WRITE = "hestia.automations.read", "hestia.automations.write"
SCOPES = f"{READ} {WRITE}"
TOOLS = ["automations_list", "automation_get", "automation_update"]
EVENING, BUTTON, ARRIVAL, REMOTE = "synthetic-evening", "synthetic-button", "synthetic-arrival", "synthetic-remote"
PHONE = "02:00:00:00:00:0a"
RAW = {"op": "raw", "hex": "7e01027e"}
INFRARED = {"op": "ir", "file": "/ext/infrared/Synthetic.ir", "button": "Power"}
COVER = {"op": "cover", "node": 11, "value": 0}
LEVEL = {"node": 12, "field": "level", "op": "gt", "value": 5}
CLOSED = {"node": 7, "field": "door", "op": "eq", "value": "closed"}
SWITCH = {"type": "state", "node": 20, "field": "switch", "op": "eq", "value": True}
RULES = (
    {"id": EVENING, "debounce": 5, "trigger": {"type": "time", "at": "21:30", "days": [0, 1]}, "conditions": [CLOSED],
     "actions": [COVER]},
    {"id": BUTTON, "trigger": {"type": "scene", "node": 30, "scene_id": 1},
     "actions": [{"op": "switch", "node": 20, "on": True, "endpoint": 1}]},
    {"id": ARRIVAL, "modes": ["standalone"], "trigger": {"type": "presence", "mac": PHONE, "event": "arrive"},
     "actions": [{"op": "lights", "channels": [[12, 99], [13, 40]]}]},
    # Saved before control characters in infrared names were refused.
    {"id": REMOTE, "trigger": {"type": "cron", "expr": "0 7 * * 1-5"}, "actions": [{**INFRARED, "button": "Power\x07"}]},
)
NODES = {"7": {"type": "door"}, "11": {"type": "blind"}, "12": {"type": "light"}, "13": {"type": "light"},
         "20": {"type": "plug", "endpoint_names": {"1": "Synthetic left", "2": "Synthetic right"}},
         "30": {"type": "unknown"}, "40": {"type": "thermostat"}, "41": {"type": "thermostat", "inactive": True}}
KLIMA = {"file": "/ext/infrared/synthetic-klima.ir", "modes": {}, "power_on": {"cool": [22]}, "presets": ["off"]}


class ScopeTests(McpServiceBase):
    def test_both_scopes_mean_configuring_the_home_and_no_other_scope_does(self):
        for scope in (READ, WRITE):
            self.assertEqual(mcp_oauth.scope_ceiling([scope]), {"ioc.configure"})
        others = set(mcp_oauth.SCOPES_SUPPORTED) - {READ, WRITE}
        self.assertNotIn("ioc.configure", mcp_oauth.scope_ceiling(others))
        self.assertTrue(mcp_oauth.SCOPE_DESCRIPTIONS[WRITE].startswith("Write to Hestia: "))

    def test_changing_automations_is_a_choice_at_registration(self):
        for receipts, allowed in itertools.product((False, True), repeat=2):
            client_id, _ = self.new_client(allow_receipts=receipts, allow_automations=allowed)
            with self.sessions() as session:
                scopes = session.get(db.McpOAuthClient, client_id).scopes.split()
            self.assertEqual((mcp_oauth.SCOPE_RECEIPTS in scopes, WRITE in scopes), (receipts, allowed))

    def assert_not_grantable(self, client_id, secret, scope):
        wide = f"{ALL_SCOPES} {scope}"
        shown = mcp_oauth.consent_view(self.pending(client_id, scope=wide))["scopes"]
        self.assertEqual([item["scope"] for item in shown], ALL_SCOPES.split())
        self.assertEqual(self.tokens(client_id, secret, scope=wide)[0]["scope"], ALL_SCOPES)
        location = mcp_oauth.authorize(list(authorize_params(client_id, scope=scope).items()))
        self.assertEqual((fragment_request(location), query_value(location, "error")), ("", "invalid_scope"))

    def test_a_client_without_the_choice_cannot_be_granted_changes(self):
        self.assert_not_grantable(*self.new_client(), WRITE)

    def test_any_client_may_ask_for_reading(self):
        new, old = self.new_client(), self.new_client()
        with self.sessions.begin() as session:  # a client registered before the scope existed
            session.get(db.McpOAuthClient, old[0]).scopes = ALL_SCOPES
        wide, granted = f"{ALL_SCOPES} {SCOPES}", {*ALL_SCOPES.split(), READ}
        for client_id, secret in (new, old):
            shown = mcp_oauth.consent_view(self.pending(client_id, scope=wide))["scopes"]
            self.assertEqual({item["scope"] for item in shown}, granted)
            self.assertEqual(set(self.tokens(client_id, secret, scope=wide)[0]["scope"].split()), granted)

    def test_what_every_client_may_ask_for_changes_nothing(self):
        tools = [tool.descriptor() for tool in mcp_tools.TOOLS.values()]
        writing = {scope for tool in tools if not tool["annotations"]["readOnlyHint"]
                   for scope in tool["securitySchemes"][0]["scopes"]}
        self.assertEqual(writing, {mcp_oauth.SCOPE_RECEIPTS, mcp_oauth.SCOPE_DEVICES_WRITE, WRITE})
        self.assertEqual(writing, {scope for scope, text in mcp_oauth.SCOPE_DESCRIPTIONS.items()
                                   if text.startswith("Write to Hestia: ")})
        self.assertFalse(writing & mcp_oauth.ADDED_READ_SCOPES)

    def test_a_refresh_cannot_add_them(self):
        client_id, secret = self.new_client(allow_automations=True)
        body, _ = self.tokens(client_id, secret)
        form = {"grant_type": "refresh_token", "refresh_token": body["refresh_token"], "resource": RESOURCE}

        def refresh(**changes):
            return mcp_oauth.token({**form, **changes}, client_id=client_id, secret=secret, method="client_secret_post")

        for scope in (READ, WRITE, f"{ALL_SCOPES} {SCOPES}"):
            with self.assertRaises(mcp_oauth.OAuthError) as refused:
                refresh(scope=scope)
            self.assertEqual(refused.exception.code, "invalid_scope")
        self.assertEqual(refresh()["scope"], ALL_SCOPES)


class CatalogTests(unittest.TestCase):
    def test_the_published_patch_follows_the_rule_grammar(self):
        patch = mcp_tools.TOOLS["automation_update"].properties["patch"]
        self.assertEqual(tuple(patch["properties"]), mcp_automations.FIELDS)
        self.assertEqual({"id", *mcp_automations.FIELDS}, set(Rule.from_dict(RULES[0]).to_dict()))
        trigger = patch["properties"]["trigger"]["properties"]
        examples = [{**SWITCH, "endpoint": 1}, {"type": "scene", "node": 1, "scene_id": 1}, {"type": "cron", "expr": "* * * * *"},
                    {"type": "time", "at": "07:00", "days": [6]}, {"type": "presence", "mac": PHONE, "event": "leave"},
                    {"type": "sun", "event": "sunrise", "offset_min": 5, "days": [6]},
                    {"type": "household", "state": "occupied"}]
        self.assertEqual({example["type"] for example in examples}, set(trigger["type"]["enum"]))
        self.assertEqual({"phone" if name == "mac" else name for example in examples for name in example}, set(trigger))
        for example in examples:
            self.assertEqual(Rule.from_dict({**RULES[0], "trigger": example}).trigger, example)

    def test_every_action_and_state_field_is_classified(self):
        """A new action op or state field must be judged here before an assistant may use it."""
        self.assertEqual(mcp_automations._DEVICE_OPS, automations._FRAME_ACTION_OPS - {"raw"})
        self.assertEqual(automations._EFFECT_ACTION_OPS, {"ir"})
        action = mcp_tools.TOOLS["automation_update"].properties["patch"]["properties"]["actions"]["items"]
        self.assertEqual(set(action["properties"]["op"]["enum"]), mcp_automations._DEVICE_OPS)
        numbers = {"level", "setpoint", "temperature", "power_w", "energy_kwh", "voltage_v", "crib_temp", "outdoor_temp"}
        self.assertEqual(numbers | set(mcp_automations._REPORTED), set(automations.rule_vocab()["state_fields"]))

    def test_descriptors(self):
        tools = [mcp_tools.TOOLS[name].descriptor() for name in TOOLS]
        self.assertEqual([tool["securitySchemes"][0]["scopes"] for tool in tools], [[READ], [READ], [WRITE]])
        self.assertEqual([tool["annotations"]["readOnlyHint"] for tool in tools], [True, True, False])
        self.assertTrue(tools[2]["annotations"]["destructiveHint"])
        self.assertEqual([tool["inputSchema"]["required"] for tool in tools],
                         [[], ["id"], ["id", "patch", "expected_version"]])
        self.assertLessEqual(set(mcp_automations.MESSAGES), set(mcp_tools.ERROR_CODES))


class _Automations(_Rpc, McpHttpBase):
    def runtime(self):
        store = store_sql.load_automations(self.engine, self.path, writer=store_sql.automations_db_writer(self.engine))
        for spec in RULES:
            store.rules[spec["id"]] = Rule.from_dict(spec, allow_legacy_ir_controls=True)
        store.save()
        registry = Registry(self.path.with_name("registry.json"), copy.deepcopy(NODES))
        rt = proxy.ProxyRuntime(engine=AutomationEngine(store), registry=registry)
        rt.state.levels[12] = 0
        return rt

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.addCleanup(alarm.reset_limits)
        self.addCleanup(mcp_rpc.reset_limits)
        self.client_id, self.secret = self.new_client(allow_automations=True)
        self.access_token = self.sign_in()
        self.wire_audit()
        for node in (11, 12, 13, 20, 40):
            await self.allow(node)

    async def allow(self, target, allowed=True):
        answer = await proxy.process_control_op(self.rt, {"op": "assistant_set", "target": target, "allowed": allowed})
        self.assertTrue(answer["ok"], answer)

    def sign_in(self, user="admin", scope=SCOPES):
        return self.tokens(self.client_id, self.secret, user=user, scope=scope)[0]["access_token"]

    @property
    def rules(self):
        return self.rt.engine.store.rules

    def live(self):
        return [rule.to_dict() for rule in self.rules.values()]

    def stored(self):
        """What the server would load after a restart."""
        loaded = store_sql.load_automations(self.engine, self.path, writer=None)
        return [rule.to_dict() for rule in loaded.rules.values()]

    def put(self, **spec):
        """Store a rule directly, as an earlier version may have left it."""
        rule = Rule.from_dict(spec, allow_legacy_ir_controls=True)
        self.rules[rule.id] = rule
        self.rt.engine.store.save()

    async def names(self, token=None):
        listed = (await (await self.rpc("tools/list", token=token)).json())["result"]["tools"]
        return [tool["name"] for tool in listed]

    async def result(self, name, arguments=None, token=None):
        result = await self.call(name, arguments, token=token)
        self.assertFalse(result["isError"], result)
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        return result["structuredContent"]

    async def get(self, rule_id):
        return await self.result("automation_get", {"id": rule_id})

    async def update(self, rule_id, patch, *, version=None, token=None, reset=True):
        if reset:
            mcp_rpc.reset_limits()
        if version is None:
            version = mcp_automations.version(self.rules[rule_id])
        arguments = {"id": rule_id, "patch": patch, "expected_version": version}
        return await self.call("automation_update", arguments, token=token)

    async def saved(self, rule_id, patch):
        result = await self.update(rule_id, patch)
        self.assertFalse(result["isError"], (patch, result))
        self.assertEqual(self.stored(), self.live())
        return result["structuredContent"]

    async def refused(self, code, rule_id, patch, field=None, **options):
        before = self.live()
        with self.subTest(patch=str(patch)[:200]):
            self.assert_error(await self.update(rule_id, patch, **options), code, field)
        self.assertEqual(self.live(), before)
        self.assertEqual(self.stored(), before)

    async def phone(self):
        """What the tools show for the phone of the arrival rule."""
        return (await self.get(ARRIVAL))["automation"]["trigger"]["phone"]

    def assert_error(self, result, code, field=None):
        self.assertTrue(result["isError"], result)
        error = result["structuredContent"]["error"]
        self.assertEqual((error["code"], error.get("field")), (code, field), error)


class ReadTests(_Automations):
    async def test_the_list_says_what_starts_each_rule(self):
        self.put(**{**RULES[0], "id": "bell\x07"})
        self.put(**{**RULES[0], "id": "x" * 4097})
        listed = await self.result("automations_list")
        self.assertEqual(listed["not_listed"], 2)
        self.assertEqual([rule["id"] for rule in listed["automations"]], [EVENING, BUTTON, ARRIVAL, REMOTE])
        self.assertEqual(listed["automations"][0], {
            "id": EVENING, "enabled": True, "trigger": {"type": "time", "at": "21:30", "days": [0, 1]},
            "version": mcp_automations.version(self.rules[EVENING])})
        self.assertEqual(listed["automations"][2]["trigger"],
                         {"type": "presence", "event": "arrive", "phone": await self.phone()})

    async def test_the_list_names_the_devices_an_automation_can_use(self):
        self.rt.registry.nodes["11"].update(name="Synthetic blinds", room="Synthetic\x07 bedroom")
        devices = (await self.result("automations_list"))["devices"]
        self.assertEqual([device["node"] for device in devices], [7, 11, 12, 13, 20, 30, 40])  # 41 is marked inactive
        self.assertEqual(devices[0], {"node": 7, "type": "door"})
        self.assertEqual(devices[1], {"node": 11, "name": "Synthetic blinds", "room": "Synthetic bedroom", "type": "blind"})
        self.assertEqual(devices[4], {"node": 20, "type": "plug", "multi_channel": True,
                                      "channels": {"1": "Synthetic left", "2": "Synthetic right"}})

    async def test_one_rule_in_full(self):
        got = await self.get(EVENING)
        self.assertEqual(got, {"automation": {"modes": ["proxy", "standalone"], "enabled": True, **RULES[0]},
                               "version": mcp_automations.version(self.rules[EVENING]), "read_only_fields": [],
                               "time_zone": mcp_automations.time_zone()})
        self.put(id="synthetic-daily", trigger={"type": "time", "at": "7:05"}, actions=[COVER])
        self.assertEqual((await self.get("synthetic-daily"))["automation"]["trigger"], {"type": "time", "at": "07:05"})

    async def test_a_version_outlives_a_restart(self):
        loaded = store_sql.load_automations(self.engine, self.path, writer=None).rules
        for rule_id, rule in self.rules.items():
            self.assertEqual(mcp_automations.version(loaded[rule_id]), mcp_automations.version(rule))
        self.assertEqual(len({mcp_automations.version(rule) for rule in loaded.values()}), len(RULES))

    async def test_a_phone_is_a_reference_and_its_address_stays_here(self):
        other = "02:00:00:00:00:0b"
        for rule_id, mac in (("synthetic-leaving", PHONE), ("synthetic-other", other)):
            self.put(id=rule_id, trigger={"type": "presence", "mac": mac, "event": "leave"}, actions=[COVER])
        phones = [(await self.get(rule_id))["automation"]["trigger"]["phone"]
                  for rule_id in (ARRIVAL, "synthetic-leaving", "synthetic-other")]
        self.assertRegex(phones[0], r"^phone-[0-9a-f]{12}$")
        self.assertEqual((phones[0] == phones[1], phones[0] == phones[2]), (True, False))
        given = [await self.call("automations_list"), await self.call("automation_get", {"id": ARRIVAL}),
                 await self.update(ARRIVAL, {"trigger": {"type": "presence", "phone": phones[2], "event": "leave"}}),
                 await self.update(ARRIVAL, {"trigger": {"type": "presence", "mac": other, "event": "leave"}})]
        self.assertEqual([result["isError"] for result in given], [False, False, False, True])
        self.assertEqual(self.rules[ARRIVAL].trigger, {"type": "presence", "mac": other, "event": "leave"})
        for mac in (PHONE, other):
            self.assertNotIn(mac, (json.dumps(given) + str(self.audit_rows())).lower())

    async def test_a_restart_gives_a_phone_another_reference(self):
        versions = {rule_id: mcp_automations.version(rule) for rule_id, rule in self.rules.items()}
        trigger = (await self.get(ARRIVAL))["automation"]["trigger"]
        with mock.patch.object(mcp_automations, "_PHONE_KEY", b"synthetic key of the next process"):
            self.assertNotEqual(await self.phone(), trigger["phone"])
            changed = {rule_id for rule_id, rule in self.rules.items()
                       if mcp_automations.version(rule) != versions[rule_id]}
            self.assertEqual(changed, {ARRIVAL})  # the version of the others outlives a restart
            await self.refused("unknown_device", BUTTON, {"trigger": trigger}, "trigger")

    async def test_what_cannot_be_read(self):
        self.put(**{**RULES[0], "id": "bell\x07"})
        for arguments, code in (({"id": "synthetic-missing"}, "not_found"), ({"id": "bell\x07"}, "invalid_arguments"),
                                (None, "invalid_arguments"), ({"id": ""}, "invalid_arguments"),
                                ({"id": 5}, "invalid_arguments"), ({"id": "x" * 4097}, "invalid_arguments"),
                                ({"id": EVENING, "extra": 1}, "invalid_arguments")):
            with self.subTest(arguments=str(arguments)[:80]):
                self.assert_error(await self.call("automation_get", arguments), code)
        self.assert_error(await self.call("automations_list", {"id": EVENING}), "invalid_arguments")

    async def test_what_is_not_shown_exactly_or_cannot_be_checked_can_be_read_and_switched_only(self):
        self.put(id="synthetic-long", trigger=SWITCH, debounce=2.0**60, actions=[{**COVER, "note": "x" * 5000}])
        self.put(id="synthetic-raw", trigger=SWITCH, actions=[COVER, RAW])
        everything = [name for name in mcp_automations.FIELDS if name != "enabled"]
        for rule_id, fields, actions, blocked in ((REMOTE, everything, [INFRARED], "actions[0]"),
                                                  ("synthetic-raw", everything, [COVER, RAW], "actions[1]"),
                                                  ("synthetic-long", ["debounce", "actions"],
                                                   [{**COVER, "note": "x" * 4096}], None)):
            got = await self.get(rule_id)
            self.assertEqual((got["read_only_fields"], got["automation"]["actions"]), (fields, actions))
            for name in fields:
                await self.refused("field_not_editable", rule_id, {"enabled": False, name: got["automation"][name]}, name)
            before = self.rules[rule_id].to_dict()
            self.assertEqual((await self.saved(rule_id, {"enabled": False}))["changed"], ["enabled"])
            self.assertEqual(self.rules[rule_id].to_dict(), {**before, "enabled": False})
            if blocked is None:
                self.assertEqual((await self.saved(rule_id, {"enabled": True}))["changed"], ["enabled"])
                self.assertEqual(self.rules[rule_id].to_dict(), {**before, "enabled": True})
            else:
                await self.refused("device_not_allowed", rule_id, {"enabled": True}, blocked)


class PermissionTests(_Automations):
    async def assert_refused_everywhere(self, code, token):
        before = self.live()
        for name, arguments in (("automations_list", None), ("automation_get", {"id": EVENING})):
            self.assert_error(await self.call(name, arguments, token=token), code)
        self.assert_error(await self.update(EVENING, {"enabled": False}, token=token), code)
        self.assertEqual(self.live(), before)

    async def test_a_viewer_gets_neither_the_tools_nor_a_result(self):
        viewer = self.sign_in("viewer")
        self.assertEqual((await self.names(), await self.names(viewer)), (TOOLS, []))
        await self.assert_refused_everywhere("forbidden", viewer)

    async def test_the_catalog_permission_decides_after_the_legacy_phase(self):
        store_sql.activate_catalog_compat(path=self.path)
        viewer = self.sign_in("viewer")
        self.assertEqual((await self.names(), await self.names(viewer)), (TOOLS, []))
        await self.assert_refused_everywhere("forbidden", viewer)
        self.grant("viewer", "ioc.configure")
        self.assertEqual(await self.names(viewer), TOOLS)
        self.assertFalse((await self.update(EVENING, {"enabled": False}, token=viewer))["isError"])
        self.grant("viewer")
        await self.assert_refused_everywhere("forbidden", viewer)

    def grant(self, user, *permissions):
        grants = [{"permission_id": permission, "target_owner": None} for permission in permissions]
        store_sql.replace_user_grants(user, grants, actor="admin", path=self.path)

    async def test_each_scope_opens_its_own_tools(self):
        reader, writer, other = (self.sign_in(scope=scope) for scope in (READ, WRITE, ALL_SCOPES))
        self.assertEqual([await self.names(token) for token in (reader, writer)], [TOOLS[:2], TOOLS[2:]])
        self.assertFalse(set(TOOLS) & set(await self.names(other)))
        await self.assert_refused_everywhere("insufficient_scope", other)
        await self.refused("insufficient_scope", EVENING, {"enabled": False}, token=reader)
        refused = await self.call("automations_list", token=writer)
        self.assert_error(refused, "insufficient_scope")
        self.assertIn(f'scope="{READ}"', refused["_meta"]["mcp/www_authenticate"][0])

    async def while_it_waits(self, act, token=None):
        """Start an update, let ``act`` run while it waits for the save lock, and return its result."""
        async with self.rt.save_lock:
            task = asyncio.create_task(self.update(EVENING, {"enabled": False}, token=token))
            while not self.rt.save_lock._waiters and not task.done():
                await asyncio.sleep(0.01)
            self.assertFalse(task.done())
            act()
        return await task

    async def test_what_changes_while_an_update_waits_still_counts(self):
        store_sql.activate_catalog_compat(path=self.path)
        self.grant("viewer", "ioc.configure")
        before = self.live()
        viewer, grant_id = self.tokens(self.client_id, self.secret, user="viewer", scope=SCOPES)
        viewer = viewer["access_token"]
        self.assert_error(await self.while_it_waits(lambda: self.grant("viewer"), viewer), "forbidden")
        self.grant("viewer", "ioc.configure")

        def revoke():
            self.assertTrue(mcp_oauth.revoke_grant(grant_id, actor="viewer"))

        self.assert_error(await self.while_it_waits(revoke, viewer), "unauthorized")
        self.assertEqual(self.live(), before)
        self.assert_error(await self.while_it_waits(lambda: self.rt.engine.delete_rule(EVENING)), "not_found")
        self.assertNotIn(EVENING, self.rules)

    async def test_losing_write_scope_while_keeping_read_refuses_update(self):
        before = self.live()
        body, grant_id = self.tokens(self.client_id, self.secret, user="admin", scope=SCOPES)
        token = body["access_token"]

        def drop_write_scope():
            with self.sessions.begin() as session:
                session.get(db.McpOAuthGrant, grant_id).scopes = READ

        self.assert_error(await self.while_it_waits(drop_write_scope, token), "unauthorized")
        self.assertEqual(self.live(), before)
        self.assertFalse((await self.call("automations_list", token=token))["isError"])

    async def test_it_needs_sqlite_accounts_and_an_engine(self):
        access = mcp_oauth.authenticate_access(self.access_token)

        async def codes():
            arguments = {"id": EVENING, "patch": {"enabled": False},
                         "expected_version": mcp_automations.version(rule)}
            calls = zip(TOOLS, (None, {"id": EVENING}, arguments))
            results = [await mcp_tools.call(access, name, args, secret=None, alarm_engine=None, rt=self.rt)
                       for name, args in calls]
            return [result["structuredContent"].get("error", {}).get("code") for result in results]

        rule, engine = self.rules[EVENING], self.rt.engine
        with mock.patch.dict(os.environ, {"HESTIA_PERSIST": "json"}):
            self.assertEqual(await codes(), ["unavailable"] * 3)
        with mock.patch.object(self.rt, "audit_engine", None):
            self.assertEqual(await codes(), [None, None, "unavailable"])  # nothing changes without a record of it
        del self.rt.engine
        self.assertEqual(await codes(), ["unavailable"] * 3)
        self.rt.engine = engine
        self.assertTrue(rule.enabled)
        self.assertEqual(await codes(), [None] * 3)


class UpdateTests(_Automations):
    async def test_a_change_is_saved_and_reads_back(self):
        before, others = await self.get(EVENING), self.live()[1:]
        saved = await self.saved(EVENING, {"enabled": False})
        self.assertEqual(saved, {"automation": {**before["automation"], "enabled": False}, "changed": ["enabled"],
                                 "previous": {"enabled": True}, "version": mcp_automations.version(self.rules[EVENING]),
                                 "read_only_fields": []})
        self.assertNotEqual(saved["version"], before["version"])
        again = await self.get(EVENING)
        self.assertEqual((again["automation"], again["version"]), (saved["automation"], saved["version"]))
        self.assertEqual((list(self.rules)[0], self.live()[1:]), (EVENING, others))  # in its place, and alone

    async def test_every_field_can_be_replaced(self):
        patch = {"enabled": False, "modes": ["standalone"], "debounce": 30, "conditions": [],
                 "trigger": {"type": "sun", "event": "sunset", "offset_min": -15, "days": [5]},
                 "actions": [{"op": "level", "node": 12, "value": 40}]}
        before = await self.get(EVENING)
        saved = await self.saved(EVENING, patch)
        self.assertEqual(saved["changed"], list(mcp_automations.FIELDS))
        self.assertEqual(saved["automation"], {"id": EVENING, **patch})
        # What it was comes with the answer, and sent back it undoes the change.
        self.assertEqual({"id": EVENING, **saved["previous"]}, before["automation"])
        undone = await self.saved(EVENING, saved["previous"])
        self.assertEqual((undone["automation"], undone["version"]), (before["automation"], before["version"]))
        self.assertEqual({"id": EVENING, **undone["previous"]}, saved["automation"])

    async def test_every_kind_of_part_is_accepted(self):
        self.rt.state.levels[13] = 0
        window = {"type": "time_window", "start": "22:00", "end": "06:00", "days": [4, 5]}
        for name, values in (
                ("trigger", [{"type": "scene", "node": 30, "scene_id": 2}, SWITCH, {**SWITCH, "endpoint": 2},
                             {"type": "state", "field": "outdoor_temp", "op": "lt", "value": 3.5},
                             {"type": "presence", "event": "leave", "phone": await self.phone()},
                             {"type": "cron", "expr": "30 6 * * 1-5"}]),
                ("conditions", [[window], [{**CLOSED, "op": "ne", "value": "open"}, window],
                                [{"node": 12, "field": "level", "op": "ge", "value": 50}]]),
                ("actions", [[{"op": "switch", "node": 12, "on": False}, {"op": "switch", "node": 20, "on": True, "endpoint": 2}],
                             [{"op": "thermostat", "node": 40, "celsius": 21.5}, {"op": "thermostat_power", "node": 40, "on": True}],
                             [{"op": "lights", "channels": [[12, 0], [13, 99]]}, COVER, COVER]])):
            for value in values:
                with self.subTest(value=value):
                    saved = await self.saved(BUTTON, {name: value})
                    self.assertEqual((saved["changed"], saved["automation"][name]), ([name], value))

    async def test_a_patch_may_be_written_as_assistants_write_json(self):
        patch = {"debounce": 7.0, "trigger": {"type": "time", "at": "7:05", "days": None},
                 "conditions": [{"type": "state", **CLOSED, "node": 7.0, "endpoint": None}, {**CLOSED, "value": "open"}]}
        saved = await self.saved(EVENING, patch)
        self.assertEqual(saved["changed"], ["debounce", "trigger", "conditions"])
        self.assertEqual(saved["automation"]["trigger"], {"type": "time", "at": "07:05"})
        self.assertEqual(saved["automation"]["conditions"], [CLOSED, {**CLOSED, "value": "open"}])
        phone = {"type": "presence", "phone": await self.phone(), "event": "arrive", "at": None}
        self.assertEqual((await self.saved(ARRIVAL, {"trigger": phone}))["changed"], [])

    async def test_a_patch_that_changes_nothing_writes_nothing(self):
        rule = self.rules[EVENING]
        self.rt.engine._last_fired[EVENING] = 1.0
        same = (await self.get(EVENING))["automation"]
        with mock.patch.object(self.rt.engine.store, "write_payload", side_effect=AssertionError):
            for patch in ({"enabled": True}, {"debounce": 5}, {name: same[name] for name in mcp_automations.FIELDS}):
                saved = await self.saved(EVENING, patch)
                self.assertEqual((saved["changed"], saved["previous"], saved["version"]),
                                 ([], {}, mcp_automations.version(rule)))
        self.assertIs(self.rules[EVENING], rule)
        self.assertEqual(self.rt.engine._last_fired, {EVENING: 1.0})

    async def test_a_version_counts_once(self):
        version = (await self.get(EVENING))["version"]
        await self.saved(EVENING, {"enabled": False})
        await self.refused("version_conflict", EVENING, {"enabled": True}, version=version)
        await self.refused("version_conflict", EVENING, {"enabled": False}, version=version)
        version = mcp_automations.version(self.rules[EVENING])
        results = await asyncio.gather(*(self.update(EVENING, {"debounce": seconds}, version=version)
                                         for seconds in (1, 2, 3)))
        saved = [result["structuredContent"] for result in results if not result["isError"]]
        self.assertEqual(len(saved), 1)
        self.assertEqual(self.rules[EVENING].debounce, saved[0]["automation"]["debounce"])
        for result in results:
            if result["isError"]:
                self.assert_error(result, "version_conflict")

    async def test_there_is_no_creating_or_deleting(self):
        version = mcp_automations.version(self.rules[EVENING])
        self.rt.engine.delete_rule(EVENING)
        self.rt.engine.store.save()
        for rule_id in (EVENING, "synthetic-new"):
            await self.refused("not_found", rule_id, {name: RULES[0].get(name, True) for name in ("enabled", "actions")},
                               version=version)
        await self.refused("invalid_arguments", BUTTON, {"id": "synthetic-new"}, "patch")

    async def test_the_arguments_are_exact(self):
        good = {"id": EVENING, "patch": {"enabled": False}, "expected_version": "0"}
        for arguments, field in ((None, "patch"), ([], "patch"), ({**good, "patch": None}, "patch"),
                                 ({**good, "patch": {}}, "patch"), ({**good, "patch": [1]}, "patch"),
                                 ({**good, "patch": {"enabled": False, "name": "x"}}, "patch"),
                                 ({**good, "patch": {"enabled": False, "id": EVENING}}, "patch"),
                                 ({**good, "force": True}, None), ({**good, "id": ""}, None), ({**good, "id": 1}, None),
                                 ({**good, "expected_version": None}, None), ({"patch": good["patch"]}, None)):
            with self.subTest(arguments=arguments):
                self.assert_error(await self.call("automation_update", arguments), "invalid_arguments", field)
        self.assertEqual(self.stored(), self.live())
        self.assertTrue(self.rules[EVENING].enabled)

    async def test_an_invalid_field_is_named_and_nothing_is_saved(self):
        deep = []
        for _ in range(3000):
            deep = [deep]
        level = {"node": 12, "field": "level", "op": "gt", "value": 5}
        lights = {"op": "lights", "channels": [[12, 10]]}
        phone = await self.phone()
        for patch, field in (
                ({"enabled": "yes"}, "enabled"), ({"enabled": None}, "enabled"),
                ({"modes": []}, "modes"), ({"modes": ["cloud"]}, "modes"), ({"modes": [["proxy"]]}, None),
                ({"debounce": -1}, "debounce"), ({"debounce": float("nan")}, "debounce"), ({"debounce": 10**400}, None),
                ({"debounce": 2**60}, "debounce"),
                ({"trigger": None}, "trigger"), ({"trigger": {"type": "alarm"}}, "trigger.type"),
                ({"trigger": {"type": "time", "at": "25:00"}}, "trigger.at"),
                ({"trigger": {"type": "time", "at": "07:00", "node": 7}}, "trigger"),
                ({"trigger": {"type": "state", "node": 1, "field": "crib_temp", "op": "gt", "value": 25}}, "trigger"),
                ({"trigger": {"type": "state", "node": 7, "field": "door", "op": "eq"}}, "trigger"),
                ({"trigger": {"type": "state", **CLOSED, "value": "ajar"}}, "trigger.value"),
                ({"trigger": {"type": "state", **CLOSED, "op": "gt"}}, "trigger.value"),
                ({"trigger": {**SWITCH, "value": 1}}, "trigger.value"),
                ({"trigger": {"type": "presence", "event": "leave"}}, "trigger.phone"),
                ({"trigger": {"type": "presence", "event": "leave", "phone": 5}}, "trigger.phone"),
                ({"trigger": {"type": "presence", "event": "leave", "mac": PHONE}}, "trigger.phone"),
                ({"trigger": {"type": "presence", "event": "leave", "mac": PHONE, "phone": phone}}, "trigger.phone"),
                ({"trigger": {"type": "presence", "event": "away", "phone": phone}}, "trigger.event"),
                ({"trigger": {"type": "time", "at": "07:00", "phone": phone}}, "trigger"),
                ({"conditions": {}}, "conditions"), ({"conditions": [CLOSED, {"field": "x"}]}, "conditions[1].field"),
                ({"conditions": [{**level, "value": True}]}, "conditions[0].value"),
                ({"conditions": [{**level, "value": "5"}]}, "conditions[0].value"),
                ({"conditions": [{**level, "value": 2**60}]}, "conditions"),
                ({"conditions": [{**level, "unit": "%"}]}, "conditions[0]"),
                ({"conditions": [{"type": "time_window", "start": "22:00", "end": "22:00"}]}, "conditions[0]"),
                ({"actions": []}, "actions"), ({"actions": [COVER, "x"]}, "actions[1]"), ({"actions": deep}, None),
                ({"actions": [{**INFRARED, "file": ""}]}, "actions[0]"),
                ({"actions": [{**COVER, "value": 100}]}, "actions[0]"), ({"actions": [{**COVER, "speed": 1}]}, "actions[0]"),
                ({"actions": [{**COVER, "node": 300}]}, "actions[0]"), ({"actions": [{"op": "cover", "value": 1}]}, "actions[0]"),
                ({"actions": [{"op": "thermostat", "node": 40, "celsius": 90}]}, "actions[0]"),
                ({"actions": [{"op": "switch", "node": 20, "on": False}]}, "actions[0]"),
                ({"actions": [{"op": "cover", "node": 20, "value": 0}]}, "actions[0]"),
                ({"actions": [{"op": "level", "node": 20, "value": 0}]}, "actions[0]"),
                ({"actions": [{"op": "lights", "channels": [[12, 0], [20, 0]]}]}, "actions[0]"),
                ({"actions": [{"op": "switch", "node": 13, "on": False}]}, "actions[0]"),
                ({"actions": [{"op": "level", "node": 13, "value": 50}]}, "actions[0]"),
                ({"actions": [{"op": "cover", "node": 13, "value": 50}]}, "actions[0]"),
                ({"actions": [{"op": "lights", "channels": [[12, 0], [13, 0]]}]}, "actions[0]"),
                *(({"actions": [{**lights, **change}]}, "actions[0]") for change in (
                    {"channels": []}, {"channels": "x"}, {"channels": [[12, 100]]}, {"channels": [[12]]}, {"channels": [12]},
                    {"channels": [[256, 1]]}, {"channels": [[True, 1]]}, {"channels": [[12, 1]] * 256}, {"node": 12})),
                ({"actions": [{"op": "lights"}]}, "actions[0]")):
            await self.refused("invalid_arguments", EVENING, patch, field)

    async def test_only_known_devices_channels_and_phones_can_be_added(self):
        for patch, field in (
                ({"trigger": {"type": "scene", "node": 99, "scene_id": 1}}, "trigger"),
                ({"trigger": {**SWITCH, "node": 41, "field": "thermostat_on"}}, "trigger"),
                ({"trigger": {**SWITCH, "node": 12, "endpoint": 1}}, "trigger"),
                ({"trigger": {"type": "presence", "phone": "phone-000000000000", "event": "leave"}}, "trigger"),
                ({"conditions": [CLOSED, {**CLOSED, "node": 99}]}, "conditions[1]"),
                ({"actions": [{**COVER, "node": 99}]}, "actions[0]"),
                ({"actions": [COVER, {"op": "thermostat", "node": 41, "celsius": 21}]}, "actions[1]"),
                ({"actions": [{"op": "switch", "node": 12, "on": True, "endpoint": 2}]}, "actions[0]"),
                ({"actions": [{"op": "lights", "channels": [[12, 10], [99, 10]]}]}, "actions[0]")):
            await self.refused("unknown_device", EVENING, patch, field)
        # A device that was only seen on the gateway is known too, and so is a channel that was only seen.
        self.rt.state.gang[50] = {1: True}
        gang = {"op": "switch", "node": 50, "on": True, "endpoint": 1}
        await self.refused("unknown_device", EVENING, {"actions": [gang]}, "actions[0]")
        seen = {50: {"type": "light", "confidence": "high", "power": "mains", "battery": None}}
        with mock.patch.object(self.rt.classifier, "report", return_value=seen):
            await self.saved(EVENING, {"trigger": {**SWITCH, "node": 50, "endpoint": 1}})
            await self.refused("device_not_allowed", EVENING, {"actions": [COVER, gang]}, "actions[1]")
            await self.allow(50)
            await self.refused("invalid_arguments", EVENING,
                               {"actions": [{"op": "switch", "node": 50, "on": True}]}, "actions[0]")
            await self.saved(EVENING, {"actions": [COVER, gang]})
        # A double switch with only whole-device switch state and a stored multi_channel mark still refuses whole-node actions.
        self.rt.registry.set_multi_channel(12, True, both=True)
        await self.refused("invalid_arguments", EVENING, {"actions": [{"op": "switch", "node": 12, "on": True}]}, "actions[0]")
        await self.refused("invalid_arguments", EVENING, {"actions": [{"op": "level", "node": 12, "value": 50}]}, "actions[0]")
        await self.saved(EVENING, {"actions": [COVER, {"op": "switch", "node": 12, "on": True, "endpoint": 1}]})
        # A command to one channel makes only that one known by its state. The other one stays known by the mark.
        self.rt.sessions.append(make_session(self.rt))
        await proxy.process_control_op(self.rt, {"op": "switch", "node": 12, "endpoint": 1, "on": True})
        self.rt.sessions.clear()
        self.assertEqual(self.rt.state.gang[12], {1: True})
        await self.saved(EVENING, {"actions": [COVER, {"op": "switch", "node": 12, "on": True, "endpoint": 2}]})
        del self.rt.state.gang[12]
        listed_12 = next(item for item in (await self.result("automations_list"))["devices"] if item["node"] == 12)
        self.assertTrue(listed_12["multi_channel"])
        self.rt.registry.set_multi_channel(12, False)
        # A channel known only from a saved whole-home opt-out also blocks whole-device actions (and latches multi_channel);
        # clearing multi_channel then lets node 13 be tested as a single-channel plug below.
        self.rt.registry.set_user(13, exclude_from_all=True, ep=2)
        await self.refused("invalid_arguments", EVENING, {"actions": [{"op": "level", "node": 13, "value": 50}]}, "actions[0]")
        del self.rt.registry.nodes["13"]["endpoint_exclude"]
        self.rt.registry.set_multi_channel(13, False)
        # A single-channel plug that reported power_w or energy_kwh also counts as heard for whole-device actions.
        self.rt.registry.set_user(13, dtype="plug")
        await self.allow(13)
        await self.refused("invalid_arguments", EVENING, {"actions": [{"op": "switch", "node": 13, "on": True}]}, "actions[0]")
        self.rt.state.plug_v[13] = 230.0  # voltage alone does not make an unheard plug switchable
        await self.refused("invalid_arguments", EVENING, {"actions": [{"op": "switch", "node": 13, "on": True}]}, "actions[0]")
        del self.rt.state.plug_v[13]
        self.rt.state.plug_w[13] = 0.0
        await self.saved(EVENING, {"actions": [{"op": "switch", "node": 13, "on": False}]})
        self.rt.registry.set_multi_channel(13, True)  # multi_channel preempts meter liveness
        await self.refused("invalid_arguments", EVENING, {"actions": [{"op": "switch", "node": 13, "on": True}]}, "actions[0]")
        self.rt.registry.set_multi_channel(13, False)
        del self.rt.state.plug_w[13]
        for energy in (0.0, 1.5):
            self.rt.state.plug_kwh[13] = energy
            await self.saved(EVENING, {"actions": [{"op": "switch", "node": 13, "on": True}]})
        self.rt.registry.set_user(13, dtype="light")  # non-plug meter fields never confer liveness
        await self.allow(13)
        await self.refused("invalid_arguments", EVENING, {"actions": [{"op": "switch", "node": 13, "on": False}]}, "actions[0]")
        del self.rt.state.plug_kwh[13]
        # An optimistic command echo alone must not unlock whole-device actions on an unheard switch.
        self.rt.state.apply_command({"op": "switch", "node": 13, "on": False})
        await self.refused("invalid_arguments", EVENING, {"actions": [{"op": "switch", "node": 13, "on": False}]},
                           "actions[0]")
        # Explicit single-channel mark unlocks whole-device actions even without a real switch report (#769).
        self.rt.registry.set_channel_mode(13, "one")
        await self.saved(EVENING, {"actions": [{"op": "switch", "node": 13, "on": False}]})
        self.rt.registry.set_channel_mode(13, "unknown")
        await self.refused("invalid_arguments", EVENING, {"actions": [{"op": "switch", "node": 13, "on": True}]},
                           "actions[0]")
        self.rt.state.reported_switches.add(13)
        await self.saved(EVENING, {"actions": [{"op": "switch", "node": 13, "on": True}]})
        # Unheard blind refuses level/lights; blind with channels refuses cover.
        await self.refused("invalid_arguments", EVENING, {"actions": [{"op": "level", "node": 11, "value": 50}]}, "actions[0]")
        await self.refused("invalid_arguments", EVENING, {"actions": [{"op": "lights", "channels": [[11, 50]]}]}, "actions[0]")
        self.rt.registry.set_multi_channel(11, True)
        await self.refused("invalid_arguments", EVENING, {"actions": [COVER]}, "actions[0]")
        self.rt.registry.set_multi_channel(11, False)
        self.put(id="synthetic-whole", enabled=False, trigger=SWITCH, actions=[{"op": "switch", "node": 20, "on": False}])
        self.assertEqual((await self.saved("synthetic-whole", {"enabled": True}))["changed"], ["enabled"])
        # A condition whose device is gone may stay; an action whose device is gone can only be switched off.
        del self.rt.registry.nodes["7"]
        await self.saved(EVENING, {"conditions": [CLOSED, LEVEL], "actions": [COVER]})
        await self.refused("unknown_device", EVENING, {"conditions": [CLOSED, CLOSED]}, "conditions[1]")
        del self.rt.registry.nodes["11"]
        await self.refused("device_not_allowed", EVENING, {"actions": [COVER, {"op": "level", "node": 13, "value": 1}]},
                           "actions[0]")
        await self.refused("unknown_device", EVENING, {"actions": [COVER, COVER]}, "actions[1]")
        await self.saved(EVENING, {"enabled": False})

    async def test_raw_and_infrared_actions_cannot_be_added(self):
        for action in (RAW, INFRARED):
            for actions, index in (([action], 0), ([COVER, action], 1), ([{**action, "node": 11}], 0)):
                await self.refused("action_not_allowed", EVENING, {"actions": actions}, f"actions[{index}]")

    async def test_a_change_has_at_most_twenty_conditions_and_twenty_actions(self):
        for name, part in (("conditions", LEVEL), ("actions", COVER)):
            await self.refused("invalid_arguments", EVENING, {name: [part] * 21}, name)
            await self.saved(EVENING, {name: [part] * 20})
        self.put(id="synthetic-many", trigger=SWITCH, conditions=[LEVEL] * 21, actions=[COVER] * 21)
        await self.saved("synthetic-many", {"enabled": False, "debounce": 5})

    async def test_the_result_must_fit_before_anything_is_saved(self):
        with mock.patch.object(mcp_tools, "MAX_RESULT_BYTES", 300):
            await self.refused("too_large", EVENING, {"enabled": False})
        self.put(id="synthetic-large", trigger=SWITCH, actions=[COVER] * 1580)
        await self.saved("synthetic-large", {"conditions": [LEVEL]})
        await self.refused("invalid_arguments", "synthetic-large", {"conditions": [LEVEL] * 20})
        self.put(id="synthetic-huge", trigger=SWITCH, actions=[{"op": "raw", "hex": "00" * 40000}])
        await self.saved("synthetic-huge", {"enabled": False})  # it was too large before, and can still be switched off

    async def test_a_failed_write_changes_nothing(self):
        with self.assertLogs("hestia.mcp_automations", "WARNING") as logs:
            with mock.patch.object(self.rt.engine.store, "write_payload", side_effect=OSError("synthetic detail")):
                await self.refused("save_failed", EVENING, {"enabled": False})
            with mock.patch.object(store_sql, "_upsert", side_effect=RuntimeError("synthetic detail")):
                await self.refused("save_failed", EVENING, {"enabled": False})
        self.assertEqual([record.args for record in logs.records], [("OSError",), ("RuntimeError",)])
        self.assertNotIn("synthetic detail", "".join(logs.output))
        with mock.patch.object(mcp_automations, "_merge", side_effect=RuntimeError("synthetic")):
            await self.refused("internal_error", EVENING, {"enabled": False})
        await self.saved(EVENING, {"enabled": False})

    async def test_saving_runs_nothing_and_leaves_the_other_rules_alone(self):
        engine, session = self.rt.engine, mock.Mock()
        self.rt.sessions.append(session)
        self.rt.ir_queue = asyncio.Queue()
        memories = ("_last_match", "_last_fired", "_last_time_fire", "_last_presence", "_last_gang")
        for name in memories:
            getattr(engine, name).update({EVENING: 1, BUTTON: 2, ARRIVAL: 3})
        with mock.patch.object(AutomationEngine, "_fire") as fire, mock.patch.object(proxy, "build_command") as build:
            await self.saved(EVENING, {"trigger": SWITCH, "actions": [{"op": "level", "node": 12, "value": 40}]})
            await self.refused("version_conflict", BUTTON, {"enabled": False}, version="0")
        self.assertEqual((fire.mock_calls, build.mock_calls, session.mock_calls), ([], [], []))
        self.assertTrue(self.rt.ir_queue.empty())
        for name in memories:
            ran = {EVENING: 1} if name == "_last_time_fire" else {}
            self.assertEqual(getattr(engine, name), {**ran, BUTTON: 2, ARRIVAL: 3})

    async def test_a_rule_that_has_just_run_does_not_run_again_after_a_save(self):
        """Both ways of saving, the tool's and the web's: at most once a minute, and once for each real edge."""
        engine, now = self.rt.engine, datetime.datetime(2026, 1, 5, 21, 30)
        self.rt.mode = "proxy"
        self.rt.state.doors[7] = "closed"
        await self.saved(BUTTON, {"trigger": SWITCH})

        async def web(rule_id, patch):
            rule = {**self.rules[rule_id].to_dict(), **patch}
            self.assertTrue((await proxy.process_control_op(self.rt, {"op": "automation_set", "rule": rule}))["ok"])

        for save in (self.saved, web):
            for memory in (engine._last_time_fire, engine._last_match):
                memory.clear()
            self.assertEqual(len(engine.on_time(self.rt, now)), 1)
            self.assertEqual(len(engine.on_event(self.rt, 20, {"switch": True}, None)), 1)
            for patch in ({"actions": [{**COVER, "value": 50}]}, {"debounce": 0}, {"conditions": []},
                          {"enabled": False}, {"enabled": True, "conditions": [CLOSED], "actions": [COVER]}):
                await save(EVENING, patch)
                self.assertEqual(engine.on_time(self.rt, now), [], patch)
            for patch in ({"actions": [{**COVER, "value": 50}]}, {"debounce": 1}, {"actions": [COVER], "debounce": 0}):
                await save(BUTTON, patch)
                self.assertEqual(engine.on_event(self.rt, 20, {"switch": True}, None), [], patch)

    async def test_a_connection_can_make_so_many_changes_an_hour(self):
        mcp_rpc.reset_limits()
        other = self.sign_in()
        self.assertEqual(mcp_automations.CHANGE_LIMIT, 30)
        for number in range(30):
            self.assertFalse((await self.update(EVENING, {"debounce": number + 10}, reset=False))["isError"], number)
        same = await self.update(EVENING, {"debounce": 39}, reset=False)
        self.assertEqual(same["structuredContent"]["changed"], [])  # nothing to save, so nothing to count
        mcp_rpc.GRANT_LIMITS.reset()  # the calls of the last minute
        rows = len(self.audit_rows())
        await self.refused("too_many_changes", EVENING, {"debounce": 1}, reset=False)
        self.assertEqual([row[1] for row in self.audit_rows()[rows:]], [store_sql.AUDIT_TOOL_CALL] * 2)
        await self.refused("too_many_changes", BUTTON, {"enabled": False}, reset=False)
        self.assertFalse((await self.update(EVENING, {"debounce": 1}, token=other, reset=False))["isError"])

    async def test_the_limit_is_for_an_hour_and_a_connection(self):
        grant_id = mcp_oauth.authenticate_access(self.access_token).grant_id
        with mock.patch.object(mcp_automations.CHANGES, "take", return_value=None) as take:
            await self.saved(EVENING, {"enabled": False})
        take.assert_called_once_with((grant_id,), 30, 3600.0, mock.ANY)

    def alarm_rows(self):
        with self.sessions() as session:
            return {table.name: session.execute(select(table)).all() for table in db.Base.metadata.sorted_tables
                    if table.name.startswith("alarm")}

    async def test_the_alarm_is_out_of_reach(self):
        """An action only builds a device frame; no patch can name the alarm's mode, settings or any other control op."""
        before = self.alarm_rows()
        self.assertLessEqual({"alarm_mode", "alarm_settings"}, set(before))
        ops = {*proxy._CONTROL_OP_HANDLERS, "alarm", "alarm_mode", "alarm_settings", "alarm_arm", "alarm_disarm", "all"}
        for op in sorted(ops - automations._VALID_ACTION_OPS):
            for action in ({"op": op}, {"op": op, "mode": "off", "node": 12, "value": 0}):
                await self.refused("invalid_arguments", EVENING, {"actions": [action]}, "actions[0].op")
        self.assertLessEqual(mcp_automations._DEVICE_OPS, set(proxy._OPS))
        for name in ("alarm", "mode", "alarm_mode"):
            await self.refused("invalid_arguments", EVENING, {name: "off"}, "patch")
            await self.refused("invalid_arguments", EVENING, {"trigger": {"type": name}}, "trigger.type")
            await self.refused("invalid_arguments", EVENING, {"conditions": [{**CLOSED, "field": name}]}, "conditions[0].field")
        await self.saved(EVENING, {"enabled": False, "actions": [{**COVER, "value": 99}]})
        self.assertEqual(self.alarm_rows(), before)


class AssistantTargetTests(_Automations):
    async def test_changing_or_enabling_requires_every_target_device_to_be_allowed(self):
        for node in (11, 12, 13, 20, 40):
            await self.allow(node, False)
        # Replacing actions with an unticked device, or keeping an unticked action while changing another field.
        await self.refused("device_not_allowed", EVENING, {"actions": [{"op": "level", "node": 12, "value": 50}]}, "actions[0]")
        await self.refused("device_not_allowed", EVENING, {"debounce": 10}, "actions[0]")
        await self.refused("device_not_allowed", EVENING, {"trigger": {"type": "time", "at": "22:00"}}, "actions[0]")
        await self.refused("device_not_allowed", EVENING, {"conditions": []}, "actions[0]")
        await self.refused("device_not_allowed", EVENING, {"modes": ["standalone"]}, "actions[0]")
        await self.refused("device_not_allowed", EVENING, {"enabled": True}, "actions[0]")
        # Multi-channel lights sweep: every channel in the action must be ticked.
        await self.allow(12)
        await self.refused("device_not_allowed", ARRIVAL, {"modes": ["proxy"]}, "actions[0]")
        await self.allow(13)
        await self.saved(ARRIVAL, {"modes": ["proxy"]})  # existing stored lights action on unheard 13 stays editable
        await self.allow(13, False)
        self.rt.state.levels[13] = 0
        await self.refused("device_not_allowed", EVENING,
                           {"actions": [{"op": "lights", "channels": [[12, 0], [13, 0]]}]}, "actions[0]")
        await self.allow(13)
        await self.saved(EVENING, {"actions": [{"op": "lights", "channels": [[12, 0], [13, 0]]}]})

    async def test_switching_off_always_works_but_cannot_smuggle_another_change(self):
        for node in (11, 12):
            await self.allow(node, False)
        # Cannot smuggle a new action, trigger or debounce by also disabling the rule.
        await self.refused("device_not_allowed", EVENING,
                           {"enabled": False, "actions": [{"op": "level", "node": 12, "value": 50}]}, "actions[0]")
        await self.refused("device_not_allowed", EVENING, {"enabled": False, "debounce": 10}, "actions[0]")
        # Pure switch-off succeeds even with unticked devices, raw frames, IR remotes, or broken alarm/registry checks.
        with (mock.patch.object(proxy, "assistant_targets", side_effect=RuntimeError("synthetic")),
              mock.patch.object(self.rt, "alarm_engine", None)):
            self.assertEqual((await self.saved(EVENING, {"enabled": False}))["changed"], ["enabled"])
            self.assertEqual((await self.saved(EVENING, {"enabled": False}))["changed"], [])
            self.assertEqual((await self.saved(REMOTE, {"enabled": False}))["changed"], ["enabled"])
        await self.refused("device_not_allowed", EVENING, {"enabled": True}, "actions[0]")
        await self.refused("device_not_allowed", EVENING, {"debounce": 5}, "actions[0]")  # already off, not switching off
        await self.allow(11)
        self.assertEqual((await self.saved(EVENING, {"enabled": True}))["changed"], ["enabled"])

    async def test_air_conditioning_ir_and_malformed_stored_actions(self):
        klima_action = {"op": "ir", "file": KLIMA["file"], "button": "on_cool_22"}
        self.put(id="synthetic-klima", enabled=False, trigger=SWITCH, actions=[klima_action])
        with mock.patch.object(proxy, "KLIMA", KLIMA):
            await self.refused("device_not_allowed", "synthetic-klima", {"enabled": True}, "actions[0]")
            await self.allow(KLIMA_KEY)
            await self.refused("device_not_allowed", REMOTE, {"enabled": True}, "actions[0]")
            self.assertEqual((await self.saved("synthetic-klima", {"enabled": True}))["changed"], ["enabled"])
            self.assertEqual((await self.saved("synthetic-klima", {"enabled": False}))["changed"], ["enabled"])
        # Malformed actions already stored on disk cannot bypass target extraction, but can still be switched off.
        for index, bad in enumerate(({"op": "lights", "channels": []}, {"op": "lights", "channels": [["12", 50]]},
                                     {"op": "cover", "node": True, "value": 0}, {"op": "cover", "value": 0})):
            rule_id = f"synthetic-bad-{index}"
            self.rules[rule_id] = Rule(rule_id, SWITCH, [bad], enabled=True)
            self.rt.engine.store.save()
            await self.refused("device_not_allowed", rule_id, {"debounce": 1}, "actions[0]")
            await self.saved(rule_id, {"enabled": False})

    async def test_alarm_and_mark_failures_refuse_and_preserve_version_conflict_and_audit(self):
        # Stale expected_version still answers version_conflict before checking marks or the alarm.
        await self.allow(11, False)
        await self.refused("version_conflict", EVENING, {"debounce": 9}, version="0")
        await self.refused("device_not_allowed", EVENING, {"debounce": 9}, "actions[0]")
        last = [row[1:] for row in self.audit_rows() if row[0] == "mcp-client:" + self.client_id][-2:]
        self.assertEqual(last, [
            (store_sql.AUDIT_TOOL_CALL, EVENING, "tool=automation_update fields=debounce", "version_conflict"),
            (store_sql.AUDIT_TOOL_CALL, EVENING, "tool=automation_update fields=debounce", "device_not_allowed")])
        await self.allow(11)
        # Alarm watching the target -> device_not_allowed with the offending action path.
        with mock.patch.object(self.rt, "alarm_engine", SimpleNamespace(uses_sensor=lambda node: node == 11)):
            await self.refused("device_not_allowed", EVENING, {"debounce": 9}, "actions[0]")
        # Alarm cannot be asked (missing, unrecovered, or raising) -> unavailable.
        with mock.patch.object(self.rt, "alarm_engine", None):
            await self.refused("unavailable", EVENING, {"debounce": 9})
        with mock.patch.object(self.rt.alarm_engine, "_recovered", False):
            await self.refused("unavailable", EVENING, {"debounce": 9})
        broken = SimpleNamespace(uses_sensor=mock.Mock(side_effect=RuntimeError("synthetic")))
        with self.assertLogs("hestia.proxy", "ERROR"), mock.patch.object(self.rt, "alarm_engine", broken):
            await self.refused("unavailable", EVENING, {"debounce": 9})
        # Marks cannot be asked -> unavailable.
        with self.assertLogs("hestia.mcp_automations", "WARNING"), mock.patch.object(
                proxy, "assistant_targets", side_effect=RuntimeError("synthetic")):
            await self.refused("unavailable", EVENING, {"debounce": 9})

    async def test_a_mark_taken_away_while_waiting_or_asking_the_alarm_refuses_the_save(self):
        # Taken away while waiting for save_lock.
        async with self.rt.save_lock:
            waiting = asyncio.create_task(self.update(EVENING, {"debounce": 12}))
            while not self.rt.save_lock._waiters and not waiting.done():
                await asyncio.sleep(0.01)
            self.rt.registry.set_assistant(11, False)
        self.assert_error(await waiting, "device_not_allowed", "actions[0]")
        self.assertEqual(self.rules[EVENING].debounce, 5)
        await self.allow(11)
        # Taken away while _alarm_objection is running under save_lock.
        async def untick_during_alarm(rt, target):
            rt.registry.set_assistant(target, False)

        with mock.patch.object(proxy, "_alarm_objection", untick_during_alarm):
            await self.refused("device_not_allowed", EVENING, {"debounce": 12}, "actions[0]")
        # Web automation_set continues to allow unticked devices for administrators on the web page.
        rule = {**self.rules[EVENING].to_dict(), "debounce": 15}
        self.assertTrue((await proxy.process_control_op(self.rt, {"op": "automation_set", "rule": rule}))["ok"])
        self.assertEqual(self.rules[EVENING].debounce, 15)

    async def test_access_that_ends_while_the_save_waits_for_the_database_refuses_it(self):
        store, before = self.rt.engine.store, self.live()
        write, grant_id = store.write_payload, mcp_oauth.authenticate_access(self.access_token).grant_id

        def revoke(held):
            with mcp_oauth._write() as session:
                mcp_oauth._revoke_grants(session, db.McpOAuthGrant.id == grant_id, mcp_oauth.REASON_USER, time.time())
                held.set()
                time.sleep(0.5)  # the save waits for the lock; what it read before that would still allow it

        def revoked_first(payload, check):
            held = threading.Event()
            revoking = threading.Thread(target=revoke, args=(held,))
            revoking.start()
            try:
                self.assertTrue(held.wait(10))
                write(payload, check)
            finally:
                revoking.join()

        with mock.patch.object(store, "write_payload", revoked_first):
            await self.refused("unauthorized", EVENING, {"debounce": 12})
        self.assertEqual((self.live(), self.stored()), (before, before))

    async def test_access_that_ends_while_the_alarm_is_asked_refuses_the_save(self):
        grant_id = mcp_oauth.authenticate_access(self.access_token).grant_id

        async def revoke_during_alarm(_rt, _target):
            self.assertTrue(mcp_oauth.revoke_grant(grant_id, actor="admin"))

        with mock.patch.object(proxy, "_alarm_objection", revoke_during_alarm):
            await self.refused("unauthorized", EVENING, {"debounce": 12})
        self.assertEqual(self.rules[EVENING].debounce, 5)


class AuditTests(_Automations):
    def rows(self):
        """The rows of the tool itself; each call also leaves the usual one, with the user as its actor."""
        mine = [row[1:] for row in self.audit_rows() if row[0] == "mcp-client:" + self.client_id]
        self.assertEqual(len([row for row in self.audit_rows() if row[0] != "mcp-client:" + self.client_id]), len(mine))
        return mine

    async def test_every_attempt_is_on_record_without_its_text(self):
        self.put(**{**RULES[0], "id": "synthetic" * 40})
        await self.saved(EVENING, {"enabled": False, "debounce": 5})
        await self.saved(EVENING, {"enabled": False})
        await self.refused("version_conflict", EVENING, {"modes": ["proxy"], "enabled": True}, version="secret version")
        await self.refused("not_found", "secret id", {"enabled": True}, version="0")
        await self.refused("invalid_arguments", BUTTON, {"actions": [{"op": "secret action"}]}, "actions[0].op")
        await self.refused("invalid_arguments", BUTTON, {"secret field": 1}, "patch")
        await self.refused("unknown_device", BUTTON, {"actions": [{**COVER, "node": 99}]}, "actions[0]")
        await self.refused("insufficient_scope", BUTTON, {"enabled": False}, token=self.sign_in(scope=READ))
        await self.refused("forbidden", BUTTON, {"enabled": False}, token=self.sign_in("viewer"))
        await self.saved("synthetic" * 40, {"enabled": False})
        with self.assertLogs("hestia.mcp_automations", "WARNING"), mock.patch.object(
                self.rt.engine.store, "write_payload", side_effect=OSError("secret detail")):
            await self.refused("save_failed", EVENING, {"enabled": True})
        saved, tool, other = "automation_set", "tool=automation_update", store_sql.AUDIT_TOOL_CALL
        off = f"{tool} fields=enabled; enabled: true → false"
        self.assertEqual(self.rows(), [
            (saved, EVENING, off, "ok"), (other, EVENING, tool, "unchanged"),
            (other, EVENING, f"{tool} fields=enabled,modes", "version_conflict"),
            (other, None, f"{tool} fields=enabled", "not_found"),
            (other, BUTTON, f"{tool} fields=actions", "invalid_arguments"), (other, None, tool, "invalid_arguments"),
            (other, BUTTON, f"{tool} fields=actions", "unknown_device"), (other, None, tool, "insufficient_scope"),
            (other, None, f"{tool} fields=enabled", "forbidden"),
            (saved, ("synthetic" * 40)[:256], off, "ok"), (other, EVENING, f"{tool} fields=enabled", "save_failed")])
        self.assertNotIn("secret", str(self.audit_rows()))

    async def feed(self, user):
        """What the event log in the web tells ``user`` about saved automations, the oldest first."""
        cookie = {"Cookie": "hestia_session=" + auth.make_session(user, now=web._now(), secret=SECRET)}
        async with self.client.get("/api/audit", headers=cookie) as response:
            events = (await response.json())["events"]
        return [event["detail"] for event in reversed(events) if event["action"] == "automation_set"]

    async def test_a_saved_change_tells_administrators_what_it_was(self):
        leave = {"type": "presence", "mac": "02:00:00:00:00:0b", "event": "leave"}
        self.put(id="synthetic-other", trigger=leave, actions=[COVER])
        phone = (await self.get("synthetic-other"))["automation"]["trigger"]["phone"]
        await self.saved(EVENING, {"debounce": 10, "trigger": {"type": "time", "at": "22:00"}})
        await self.saved(ARRIVAL, {"trigger": {"type": "presence", "phone": phone, "event": "leave"}})
        await self.saved(BUTTON, {"actions": [COVER] * 20})
        for detail in ("rule update", None):  # saved in the web, which records no values
            store_sql.append_audit(self.audit_engine, actor="admin", action="automation_set", target=EVENING,
                                   detail=detail, result="ok", ts=time.time())
        tool = "tool=automation_update fields="
        button = json.dumps(RULES[1]["actions"])
        self.assertEqual(await self.feed("admin"), [
            tool + 'debounce,trigger; debounce: 5 → 10; trigger: {"type": "time", "at": "21:30", "days": [0, 1]} → '
                   '{"type": "time", "at": "22:00"}',
            # Whoever picks the phone in the web sees its whole address there.
            tool + 'trigger; trigger: {"type": "presence", "event": "arrive", "phone": "…00:0a"} → '
                   '{"type": "presence", "event": "leave", "phone": "…00:0b"}',
            tool + f"actions; actions: {button} → {json.dumps([COVER] * 20)[:600]}…", "rule update", None])
        self.assertEqual(await self.feed("viewer"),
                         [tool + "debounce,trigger", tool + "trigger", tool + "actions", "rule update", None])

    async def test_a_cancelled_call_is_on_record_too(self):
        access = mcp_oauth.authenticate_access(self.access_token)
        store, started, release = self.rt.engine.store, threading.Event(), threading.Event()
        write = store.write_payload

        def start():
            arguments = {"id": EVENING, "patch": {"enabled": False},
                         "expected_version": mcp_automations.version(self.rules[EVENING])}
            return asyncio.create_task(mcp_tools.call(access, "automation_update", arguments, secret=None,
                                                      alarm_engine=None, rt=self.rt))

        def slow(payload, check):
            started.set()
            release.wait()
            write(payload, check)

        async with self.rt.save_lock:
            waiting = start()
            while not self.rt.save_lock._waiters and not waiting.done():
                await asyncio.sleep(0.01)
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiting
        self.assertTrue(self.rules[EVENING].enabled)
        with mock.patch.object(store, "write_payload", slow):
            writing = start()
            await asyncio.to_thread(started.wait)
            writing.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await writing
        self.assertEqual(self.stored(), self.live())
        self.assertFalse(self.rules[EVENING].enabled)
        client, detail = "mcp-client:" + self.client_id, "tool=automation_update fields=enabled"
        self.assertEqual(self.audit_rows(), [
            (client, store_sql.AUDIT_TOOL_CALL, None, detail, "cancelled"),
            (client, "automation_set", EVENING, detail + "; enabled: true → false", "ok")])


class TimeZoneTests(unittest.TestCase):
    def test_it_names_the_zone_that_local_time_follows(self):
        self.addCleanup(time.tzset)
        berlin = "CET-1CEST,M3.5.0,M10.5.0/3"
        for zone, link, configured, expected in (
                ("Europe/Paris", "/etc/localtime", "Asia/Tokyo", "Europe/Paris"),
                (berlin, "/usr/share/zoneinfo/Europe/Berlin", "Asia/Tokyo", "Europe/Berlin"),
                (berlin, "/usr/share/zoneinfo/Asia/Tokyo", "Europe/Madrid", "Europe/Madrid"),
                ("UTC0", "/etc/localtime", "Asia/Tokyo", "UTC"),
                ("<+0330>-3:30", "/usr/share/zoneinfo/UTC", "Asia/Tokyo", "UTC+03:30")):
            with (self.subTest(zone=zone, link=link), mock.patch.dict(os.environ, {"TZ": zone, "HESTIA_TZ": configured}),
                  mock.patch.object(mcp_automations.os.path, "realpath", return_value=link)):
                time.tzset()
                self.assertEqual(mcp_automations.time_zone(), expected)


if __name__ == "__main__":
    unittest.main()
