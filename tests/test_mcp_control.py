"""The MCP tools that control devices, with made-up devices: nothing here reaches a real home."""
import asyncio
import copy
import itertools
import json
import os
from types import SimpleNamespace
import threading
import unittest
from unittest import mock

from hestia import alarm, db, mcp_automations, mcp_control, mcp_oauth, mcp_rpc, mcp_tools, proxy, store_sql
from hestia.automations import AutomationEngine, Rule
from hestia.registry import KLIMA_KEY, Registry
from tests.mcp_fixture import ALL_SCOPES, RESOURCE, McpHttpBase, McpServiceBase
from tests.test_mcp_rpc import _Rpc
from tests.test_proxy_unit import make_session

READ, WRITE = "hestia.devices.read", "hestia.devices.write"
DEVICE, KLIMA_TOOL = "device_set", "air_conditioning_set"
KLIMA = {"file": "/ext/infrared/synthetic.ir", "modes": {}, "power_on": {"cool": [20, 22]}, "presets": ["off"]}
LAMP, PLUG, DIMMER, DOUBLE, BLIND, THERMOSTAT, DOOR = 5, 6, 7, 8, 9, 10, 11
NODES = {"5": {"type": "light"}, "6": {"type": "plug"}, "7": {"type": "light"}, "8": {"type": "light"},
         "9": {"type": "blind"}, "10": {"type": "thermostat"}, "11": {"type": "door"}}


class ScopeTests(McpServiceBase):
    def test_the_scope_means_controlling_the_home_and_no_other_scope_does(self):
        self.assertEqual(mcp_oauth.scope_ceiling([WRITE]), {"ioc.control"})
        self.assertNotIn("ioc.control", mcp_oauth.scope_ceiling(set(mcp_oauth.SCOPES_SUPPORTED) - {WRITE}))
        self.assertNotIn(WRITE, mcp_oauth.ADDED_READ_SCOPES)

    def test_a_client_without_the_choice_cannot_be_granted_control(self):
        client_id, secret = self.new_client(allow_automations=True)
        wide = f"{ALL_SCOPES} {WRITE}"
        self.assertEqual(self.tokens(client_id, secret, scope=wide)[0]["scope"], ALL_SCOPES)

    def test_a_client_that_controls_devices_never_reads_what_strangers_wrote(self):
        client_id, secret = self.new_client(allow_devices=True)
        with self.sessions() as session:
            stored = set(session.get(db.McpOAuthClient, client_id).scopes.split())
        self.assertFalse(stored & mcp_oauth.NOT_WITH_DEVICES)
        wide = " ".join(mcp_oauth.SCOPES_SUPPORTED)
        expected = {mcp_oauth.SCOPE_HOME, READ, WRITE, mcp_oauth.SCOPE_AUTOMATIONS_READ, mcp_oauth.SCOPE_OFFLINE}
        granted = set(self.tokens(client_id, secret, scope=wide)[0]["scope"].split())
        self.assertEqual(granted, expected)
        # Keep filtering on read too, so a row stored before this change still cannot grant budget or receipt scopes
        # (on a new authorization or a token refresh).
        with self.sessions.begin() as session:
            session.get(db.McpOAuthClient, client_id).scopes = " ".join([*stored, *mcp_oauth.NOT_WITH_DEVICES])
        body, _ = self.tokens(client_id, secret, scope=wide)
        self.assertEqual(set(body["scope"].split()), expected)
        refreshed = mcp_oauth.token({"grant_type": "refresh_token", "refresh_token": body["refresh_token"],
                                     "resource": RESOURCE},
                                    client_id=client_id, secret=secret, method="client_secret_post")
        self.assertEqual(set(refreshed["scope"].split()), expected)
        with self.assertRaises(mcp_oauth.OAuthError) as refused:
            mcp_oauth.token({"grant_type": "refresh_token", "refresh_token": refreshed["refresh_token"],
                             "resource": RESOURCE, "scope": mcp_oauth.SCOPE_BUDGET},
                            client_id=client_id, secret=secret, method="client_secret_post")
        self.assertEqual(refused.exception.code, "invalid_scope")
        # A budget client mutated directly to include devices.write also loses budget/receipt scopes without opt-in.
        budget_id, budget_secret = self.new_client(allow_receipts=True)
        with self.sessions.begin() as session:
            row = session.get(db.McpOAuthClient, budget_id)
            row.scopes = f"{row.scopes} {WRITE}"
        self.assertEqual(set(self.tokens(budget_id, budget_secret, scope=wide)[0]["scope"].split()), expected)
        with self.assertRaises(mcp_oauth.OAuthError) as refused:
            self.new_client(allow_devices=True, allow_receipts=True)
        self.assertEqual(refused.exception.code, "mcp_client_invalid")
        with self.assertRaises(mcp_oauth.OAuthError) as refused:
            self.new_client(allow_devices_with_budget=True)
        self.assertEqual(refused.exception.code, "mcp_client_invalid")

    def test_combined_client_opt_in_grants_all_scopes_and_clears_marker_on_revoke(self):
        wide = " ".join(mcp_oauth.SCOPES_SUPPORTED)
        read_plus, read_secret = self.new_client(allow_devices=True, allow_devices_with_budget=True)
        expected_read_plus = set(mcp_oauth.SCOPES_SUPPORTED) - {mcp_oauth.SCOPE_RECEIPTS,
                                                                mcp_oauth.SCOPE_AUTOMATIONS_WRITE}
        self.assertEqual(set(self.tokens(read_plus, read_secret, scope=wide)[0]["scope"].split()), expected_read_plus)
        all_id, all_secret = self.new_client(allow_receipts=True, allow_automations=True, allow_devices=True,
                                             allow_devices_with_budget=True)
        with self.sessions() as session:
            self.assertIsNotNone(session.get(db.AppMeta, mcp_oauth._combined_key(all_id)))
        granted = set(self.tokens(all_id, all_secret, scope=wide)[0]["scope"].split())
        self.assertEqual(granted, set(mcp_oauth.SCOPES_SUPPORTED))
        self.assertTrue(mcp_oauth.revoke_client(all_id))
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AppMeta, mcp_oauth._combined_key(all_id)))


class OperationTests(unittest.TestCase):
    """Every state for every kind of device: the ops, or the refusal."""

    def ops(self, kind, *, level=None, switch_state=False, switch_reported=None, power_w=None, energy_kwh=None,
            channels=frozenset(), **args):
        if switch_reported is None:
            switch_reported = switch_state is not None
        try:
            entry = {"type": kind, "level": level, "switch": switch_state, "power_w": power_w, "energy_kwh": energy_kwh}
            return mcp_control._device_ops(1, entry, args, set(channels), switch_reported=switch_reported)
        except mcp_control._Refused as refused:
            return refused.code, refused.field

    def test_lights_and_plugs(self):
        for kind, on in itertools.product(("light", "plug"), (True, False)):
            self.assertEqual(self.ops(kind, switch=on), [{"op": "switch", "node": 1, "on": on}])
            self.assertEqual(self.ops(kind, switch_state=None, switch=on), ("not_supported", "switch"))
            self.assertEqual(self.ops(kind, switch_state=False, switch_reported=False, switch=on),
                             ("not_supported", "switch"))
            self.assertEqual(self.ops(kind, channels={1, 2}, switch_state=None, switch=on, channel=2),
                             [{"op": "switch", "node": 1, "endpoint": 2, "on": on}])
            self.assertEqual(self.ops(kind, channels={1, 2}, switch=on), ("invalid_arguments", "channel"))
            # Only one channel known still requires that channel.
            self.assertEqual(self.ops(kind, channels={1}, switch=on), ("invalid_arguments", "channel"))
            self.assertEqual(self.ops(kind, channels={1}, switch=on, channel=2), ("invalid_arguments", "channel"))
            self.assertEqual(self.ops(kind, channels={1}, switch=on, channel=1),
                             [{"op": "switch", "node": 1, "endpoint": 1, "on": on}])
            self.assertEqual(self.ops(kind, switch=on, channel=1), ("invalid_arguments", "channel"))
        self.assertEqual([self.ops("light", level=0, switch_state=None, switch=on)[0]["value"] for on in (True, False)],
                         [99, 0])
        # A single-channel plug that reported power_w or energy_kwh before switch can be switched as a whole; lights cannot.
        for meter in ({"power_w": 0.0}, {"energy_kwh": 1.25}):
            self.assertEqual(self.ops("plug", switch_state=None, switch=True, **meter),
                             [{"op": "switch", "node": 1, "on": True}])
            self.assertEqual(self.ops("plug", channels={1, 2}, switch_state=None, switch=True, **meter),
                             ("invalid_arguments", "channel"))
            self.assertEqual(self.ops("light", switch_state=None, switch=True, **meter), ("not_supported", "switch"))

    def test_levels(self):
        def op(kind, reported, channels=frozenset()):
            try:
                entry = {"type": kind, "level": reported, "switch": None}
                return mcp_control._device_ops(1, entry, {"level": 40}, set(channels))
            except mcp_control._Refused as refused:
                return refused.code

        self.assertEqual(op("blind", None), [{"op": "cover", "node": 1, "value": 40}])
        self.assertEqual(op("blind", None, {1, 2}), "not_supported")
        self.assertEqual(op("blind", 50, {1, 2}), "not_supported")
        self.assertEqual(op("light", 3), [{"op": "level", "node": 1, "value": 40}])
        self.assertEqual(op("light", 3, {1, 2}), "not_supported")
        self.assertEqual([op(kind, None) for kind in ("light", "plug", "thermostat")], ["not_supported"] * 3)

    def test_thermostats(self):
        on = {"op": "thermostat_power", "node": 1, "on": True}
        self.assertEqual(self.ops("thermostat", setpoint=21), [on, {"op": "thermostat", "node": 1, "celsius": 21}])
        self.assertEqual(self.ops("thermostat", switch=True), ("not_supported", "setpoint"))
        self.assertEqual(self.ops("thermostat", switch=False),
                         [{"op": "thermostat", "node": 1, "celsius": 4}, {**on, "on": False}])
        self.assertEqual(self.ops("thermostat", setpoint=21, channel=1), ("invalid_arguments", "channel"))
        self.assertEqual(self.ops("blind", setpoint=21), ("not_supported", "setpoint"))
        self.assertEqual(self.ops("blind", switch=True), ("not_supported", "switch"))

    def test_the_air_conditioning(self):
        def button(klima=KLIMA, **args):
            try:
                op, = mcp_control._klima_ops(klima, args)
                self.assertEqual((op["op"], op["file"]), ("ir", KLIMA["file"]))
                return op["button"]
            except mcp_control._Refused as refused:
                return refused.code, refused.field

        self.assertEqual(button(on=True, mode="cool", temperature=22), "on_cool_22")
        self.assertEqual(button(on=False), "off")
        self.assertEqual(button(on=True, mode="cool", temperature=21), ("invalid_arguments", "temperature"))
        self.assertEqual(button(on=True, mode="cool"), ("invalid_arguments", "temperature"))
        self.assertEqual(button(on=True, mode="heat", temperature=22), ("invalid_arguments", "mode"))
        self.assertEqual(button(on=True), ("invalid_arguments", "mode"))
        self.assertEqual(button(on=False, mode="cool"), ("invalid_arguments", "on"))
        self.assertEqual(button({**KLIMA, "presets": []}, on=False), ("not_supported", "on"))


class ControlTests(_Rpc, McpHttpBase):
    def runtime(self):
        return proxy.ProxyRuntime(registry=Registry(self.path.with_name("registry.json"), copy.deepcopy(NODES)))

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.addCleanup(alarm.reset_limits)
        self.addCleanup(mcp_rpc.reset_limits)
        self.client_id, self.secret = self.new_client(allow_devices=True)
        self.access_token = self.sign_in()
        self.wire_audit()
        self.rt.alarm_engine = None
        self.rt.state.switches[LAMP] = False
        self.rt.state.reported_switches.add(LAMP)
        self.sent, self.answer = [], {"ok": True}
        self.real = proxy.process_control_op

        async def record(rt, op):
            if op["op"] == "assistant_set":
                return await self.real(rt, op)
            self.sent.append(op)
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

        for patch in (mock.patch.object(proxy, "KLIMA", KLIMA), mock.patch.object(proxy, "process_control_op", record)):
            patch.start()
            self.addCleanup(patch.stop)

    def sign_in(self, user="admin", scope=f"{READ} {WRITE}"):
        return self.tokens(self.client_id, self.secret, user=user, scope=scope)[0]["access_token"]

    async def allow(self, target, allowed=True):
        await proxy.process_control_op(self.rt, {"op": "assistant_set", "target": target, "allowed": allowed})

    async def refused(self, code, name=DEVICE, arguments=None, token=None):
        before = len(self.sent)
        result = await self.call(name, {"node": LAMP, "switch": True} if arguments is None else arguments, token=token)
        self.assertTrue(result["isError"], result)
        self.assertEqual(result["structuredContent"]["error"]["code"], code)
        self.assertEqual(len(self.sent), before)

    def history(self):
        return [row for row in store_sql.recent_audit(self.engine) if row["action"] in ("switch", "cover", "ir", "thermostat", "thermostat_power")]

    async def test_nothing_can_be_controlled_until_an_administrator_allows_it(self):
        for node in (LAMP, PLUG, DOOR, 99):
            await self.refused("device_not_allowed", arguments={"node": node, "switch": True})
        await self.refused("device_not_allowed", KLIMA_TOOL, {"on": False})
        await self.allow(LAMP)
        result = await self.call(DEVICE, {"node": LAMP, "switch": True})
        self.assertEqual(result["structuredContent"], {"sent": {"node": LAMP, "switch": True}, "confirmed": False})
        self.assertEqual(self.sent, [{"op": "switch", "node": LAMP, "on": True}])
        await self.refused("device_not_allowed", arguments={"node": PLUG, "switch": True})
        await self.allow(LAMP, False)
        await self.refused("device_not_allowed")

    async def test_a_double_switch_needs_a_channel_through_every_source_of_channels(self):
        await self.allow(DOUBLE)
        # Before Hestia has heard either channels or an own state, whole-device switching is refused.
        await self.refused("not_supported", arguments={"node": DOUBLE, "switch": True})
        # 1. Channels known only from saved endpoint_names (and partial/one channel).
        self.rt.registry.nodes[str(DOUBLE)]["endpoint_names"] = {"1": "Synthetic left", "2": "Synthetic right"}
        await self.refused("invalid_arguments", arguments={"node": DOUBLE, "switch": True})
        result = await self.call(DEVICE, {"node": DOUBLE, "switch": True, "channel": 2})
        self.assertFalse(result["isError"], result)
        self.assertEqual(self.sent[-1], {"op": "switch", "node": DOUBLE, "endpoint": 2, "on": True})
        self.rt.registry.nodes[str(DOUBLE)]["endpoint_names"] = {"1": "Synthetic only"}
        await self.refused("invalid_arguments", arguments={"node": DOUBLE, "switch": False})
        await self.refused("invalid_arguments", arguments={"node": DOUBLE, "switch": False, "channel": 2})
        self.assertFalse((await self.call(DEVICE, {"node": DOUBLE, "switch": False, "channel": 1}))["isError"])
        self.assertEqual(self.sent[-1], {"op": "switch", "node": DOUBLE, "endpoint": 1, "on": False})
        del self.rt.registry.nodes[str(DOUBLE)]["endpoint_names"]
        # 2. Channels known only from live state.gang (and level refused even if reported on the node).
        self.rt.state.gang[DOUBLE] = {1: True}
        self.rt.state.levels[DOUBLE] = 50
        await self.refused("invalid_arguments", arguments={"node": DOUBLE, "switch": True})
        await self.refused("not_supported", arguments={"node": DOUBLE, "level": 40})
        self.assertFalse((await self.call(DEVICE, {"node": DOUBLE, "switch": True, "channel": 1}))["isError"])
        del self.rt.state.gang[DOUBLE]
        del self.rt.state.levels[DOUBLE]
        # 3. Channels known only from saved whole-home opt-out (endpoint_exclude), which also latches multi_channel.
        #    That doesn't say that channel 1 exists.
        self.rt.registry.set_user(DOUBLE, exclude_from_all=True, ep=2)
        await self.refused("invalid_arguments", arguments={"node": DOUBLE, "switch": True})
        await self.refused("invalid_arguments", arguments={"node": DOUBLE, "switch": True, "channel": 1})
        self.assertFalse((await self.call(DEVICE, {"node": DOUBLE, "switch": True, "channel": 2}))["isError"])
        self.assertEqual(self.sent[-1], {"op": "switch", "node": DOUBLE, "endpoint": 2, "on": True})
        # Even after per-channel config is cleared and a whole-device switch state is present, multi_channel stays latched.
        del self.rt.registry.nodes[str(DOUBLE)]["endpoint_exclude"]
        self.rt.state.switches[DOUBLE] = True
        self.rt.state.reported_switches.add(DOUBLE)
        await self.refused("invalid_arguments", arguments={"node": DOUBLE, "switch": False})
        await self.refused("invalid_arguments", arguments={"node": DOUBLE, "switch": False, "channel": 3})
        self.assertFalse((await self.call(DEVICE, {"node": DOUBLE, "switch": False, "channel": 1}))["isError"])
        self.assertEqual(self.sent[-1], {"op": "switch", "node": DOUBLE, "endpoint": 1, "on": False})
        self.assertFalse((await self.call(DEVICE, {"node": DOUBLE, "switch": True, "channel": 2}))["isError"])
        self.assertEqual(self.sent[-1], {"op": "switch", "node": DOUBLE, "endpoint": 2, "on": True})
        # 4. A single-channel plug without switch state yet is refused until a meter reading (or switch state) arrives.
        await self.allow(PLUG)
        await self.refused("not_supported", arguments={"node": PLUG, "switch": True})
        self.rt.state.plug_w[PLUG] = 0.0
        self.assertFalse((await self.call(DEVICE, {"node": PLUG, "switch": True}))["isError"])
        self.assertEqual(self.sent[-1], {"op": "switch", "node": PLUG, "on": True})
        del self.rt.state.plug_w[PLUG]
        self.rt.state.plug_kwh[PLUG] = 0.5
        self.assertFalse((await self.call(DEVICE, {"node": PLUG, "switch": False}))["isError"])
        self.assertEqual(self.sent[-1], {"op": "switch", "node": PLUG, "on": False})

    async def test_a_double_switch_keeps_both_channels_after_the_echo_of_a_command(self):
        """The real way to the gateway: a sent command fills in the state of its own channel, and only of that."""
        self.rt.sessions.append(make_session(self.rt))
        await self.allow(DOUBLE)
        await self.real(self.rt, {"op": "assistant_set", "target": DOUBLE, "multi_channel": True})
        with mock.patch.object(proxy, "process_control_op", self.real):
            for channel, on, known in ((1, True, {1: True}), (2, True, {1: True, 2: True}),
                                       (2, False, {1: True, 2: False})):
                result = await self.call(DEVICE, {"node": DOUBLE, "switch": on, "channel": channel})
                self.assertFalse(result["isError"], result)
                self.assertEqual(self.rt.state.gang[DOUBLE], known)
            for arguments in ({"switch": True}, {"switch": True, "channel": 3}):
                await self.refused("invalid_arguments", arguments={"node": DOUBLE, **arguments})

    async def test_own_command_echo_does_not_allow_whole_device_switch(self):
        """A command echo fills state.switches without marking the device as having reported a whole switch."""
        self.rt.state.switches.pop(LAMP, None)
        self.rt.state.reported_switches.discard(LAMP)
        await self.allow(LAMP)
        await self.refused("not_supported", arguments={"node": LAMP, "switch": True})
        self.rt.state.apply_command({"op": "switch", "node": LAMP, "on": False})
        self.assertIs(self.rt.state.switches[LAMP], False)
        await self.refused("not_supported", arguments={"node": LAMP, "switch": True})
        # After a genuine [1e 09] switch report (even matching False), whole-device control is allowed.
        from tests.test_state import event
        self.rt.state.apply(event(LAMP, bytes.fromhex("250300")))
        self.assertFalse((await self.call(DEVICE, {"node": LAMP, "switch": True}))["isError"])
        # An explicit admin single-channel mark allows silent relays without any [1e 09] report (#769).
        self.rt.state.reported_switches.discard(LAMP)
        await self.refused("not_supported", arguments={"node": LAMP, "switch": True})
        self.rt.registry.set_channel_mode(LAMP, "one")
        self.assertFalse((await self.call(DEVICE, {"node": LAMP, "switch": True}))["isError"])
        # A real multi-channel latch overrides the single-channel mark and refuses whole-device switching.
        self.rt.registry.set_multi_channel(LAMP, True)
        await self.refused("invalid_arguments", arguments={"node": LAMP, "switch": True})

    async def test_what_changes_before_the_command_goes_out_cancels_it(self):
        """An administrator marks the switch, its first channel or level reports, or its type changes: all while the
        row is written."""
        def marked(rt):
            rt.registry.set_multi_channel(LAMP, True)

        def heard(rt):
            rt.state.gang[LAMP] = {2: True}

        def dimmable(rt):
            rt.state.levels[LAMP] = 40

        def retyped(rt):
            rt.registry.set_user(LAMP, dtype="blind")

        for change, code in ((marked, "invalid_arguments"), (heard, "invalid_arguments"), (dimmable, "unavailable"),
                             (retyped, "not_supported")):
            self.rt.registry.nodes[str(LAMP)] = {"type": "light"}
            self.rt.state.gang.clear()
            self.rt.state.levels.clear()
            await self.allow(LAMP)
            real, rows = mcp_control._recorded, []

            async def recorded(rt, actor, target, op, result=None, change=change, rows=rows, real=real):
                rows.append(result)
                change(rt)
                return await real(rt, actor, target, op, result)

            with self.subTest(change=change.__name__), mock.patch.object(mcp_control, "_recorded", recorded):
                await self.refused(code)
                self.assertEqual(rows, [None, "cancelled"])

    async def test_the_air_conditioning_and_what_can_be_controlled(self):
        await self.allow(KLIMA_KEY)
        await self.allow(BLIND)
        self.assertFalse((await self.call(KLIMA_TOOL, {"on": True, "mode": "cool", "temperature": 22.0}))["isError"])
        self.assertEqual(self.sent, [{"op": "ir", "file": KLIMA["file"], "button": "on_cool_22"}])
        status = (await self.call("device_status"))["structuredContent"]
        self.assertEqual([device["node"] for device in status["devices"] if "can_control" in device], [BLIND])
        self.assertEqual(status["air_conditioning"], {"confirmed": False, "last_command": None, "can_control": True,
                                                      "options": {"cool": [20, 22]}})

    async def test_a_mark_does_not_count_for_an_inactive_or_retyped_device_or_one_of_the_alarm(self):
        await self.allow(LAMP)
        self.rt.registry.set_inactive(LAMP, True)
        await self.refused("device_not_allowed")
        self.rt.registry.set_inactive(LAMP, False)
        self.rt.registry.set_user(LAMP, dtype="door")
        await self.refused("device_not_allowed")
        self.rt.registry.set_user(LAMP, dtype="light")
        await self.refused("device_not_allowed")
        await self.allow(LAMP)
        self.rt.alarm_engine = SimpleNamespace(uses_sensor=lambda node: node == LAMP)
        await self.refused("device_not_allowed")
        self.rt.alarm_engine = SimpleNamespace(uses_sensor=mock.Mock(side_effect=RuntimeError("synthetic")))
        with self.assertLogs("hestia.proxy", "ERROR"):
            await self.refused("unavailable")

    async def test_a_mark_taken_away_while_the_alarm_is_asked_counts(self):
        await self.allow(LAMP)

        async def objection(rt, target):
            rt.registry.set_assistant(target, False)

        with mock.patch.object(proxy, "_alarm_objection", objection):
            await self.refused("device_not_allowed")

    async def test_bad_arguments(self):
        await self.allow(LAMP)
        for arguments in ({}, {"node": LAMP}, {"switch": True}, {"node": LAMP, "switch": 1}, {"node": 256, "switch": True},
                          {"node": LAMP, "switch": True, "level": 5}, {"node": LAMP, "level": 100}, {"node": True, "switch": True},
                          {"node": LAMP, "switch": True, "op": "raw"}, {"node": LAMP, "switch": True, "channel": 3}):
            with self.subTest(arguments=arguments):
                await self.refused("invalid_arguments", arguments=arguments)
        await self.refused("invalid_arguments", KLIMA_TOOL, {})
        for args in (None, [], "x"):
            with self.assertRaises(mcp_control._Refused):
                mcp_control._parsed(mcp_tools.TOOLS[DEVICE], args)

    async def test_scope_permission_and_liveness(self):
        await self.allow(LAMP)
        reader = self.sign_in(scope=READ)
        await self.refused("insufficient_scope", token=reader)
        await self.refused("insufficient_scope", arguments={}, token=reader)
        store_sql.activate_catalog_compat(path=self.path)
        viewer = self.sign_in("viewer")
        for permissions in ((), ("ioc.view",)):
            self.grant(*permissions)
            await self.refused("forbidden", token=viewer)
        self.grant("ioc.view", "ioc.control")
        self.assertFalse((await self.call(DEVICE, {"node": LAMP, "switch": True}, token=viewer))["isError"])
        with mock.patch.object(mcp_oauth, "is_live", return_value=False):
            await self.refused("unauthorized")
        with mock.patch.dict(os.environ, {"HESTIA_PERSIST": "json"}):
            await self.refused("unavailable")
        with mock.patch.object(self.rt, "audit_engine", None):
            await self.refused("unavailable")

    def grant(self, *permissions):
        grants = [{"permission_id": permission, "target_owner": None} for permission in permissions]
        store_sql.replace_user_grants("viewer", grants, actor="admin", path=self.path)

    async def test_every_command_is_in_the_history(self):
        await self.allow(THERMOSTAT)
        await self.call(DEVICE, {"node": THERMOSTAT, "setpoint": 21})
        rows = self.history()
        self.assertEqual([(row["action"], row["target"], json.loads(row["detail"]), row["result"]) for row in rows], [
            ("thermostat", "10", {"celsius": 21, "node": 10}, None),
            ("thermostat_power", "10", {"node": 10, "on": True}, None)])
        self.assertEqual({row["actor"] for row in rows}, {"mcp-client:" + self.client_id})

    async def test_a_command_that_fails_stops_the_rest(self):
        await self.allow(THERMOSTAT)
        for answer in ({"ok": False, "error": "no device connected"}, ValueError("synthetic")):
            self.answer = answer
            self.sent.clear()
            result = await self.call(DEVICE, {"node": THERMOSTAT, "setpoint": 21})
            self.assertEqual(result["structuredContent"]["error"]["code"], "command_failed")
            self.assertEqual(len(self.sent), 1)
        self.assertEqual([row["result"] for row in self.history()],
                         ["error: synthetic", None, "error: no device connected", None])

    async def test_nothing_is_sent_without_its_row_in_the_history(self):
        await self.allow(THERMOSTAT)
        real, allowed_rows = store_sql.append_audit, 0

        def append(engine, **row):
            nonlocal allowed_rows
            if row["action"].startswith("thermostat"):
                if not allowed_rows:
                    raise OSError("synthetic")
                allowed_rows -= 1
            return real(engine, **row)

        with mock.patch.object(store_sql, "append_audit", append), self.assertLogs("hestia.proxy", "WARNING"):
            for allowed_rows, code, sent in ((0, "unavailable", 0), (1, "command_failed", 1)):
                self.sent.clear()
                result = await self.call(DEVICE, {"node": THERMOSTAT, "setpoint": 21})
                self.assertEqual(result["structuredContent"]["error"]["code"], code)
                self.assertEqual(len(self.sent), sent)

    async def test_a_mark_taken_away_between_two_commands_stops_the_second(self):
        for written, code in ((1, "device_not_allowed"), (2, "command_failed")):
            await self.allow(THERMOSTAT)
            self.sent.clear()
            real, rows = mcp_control._recorded, []

            async def recorded(rt, actor, target, op, result=None):
                rows.append(result)
                if len(rows) == written:
                    rt.registry.set_assistant(target, False)
                return await real(rt, actor, target, op, result)

            with mock.patch.object(mcp_control, "_recorded", recorded):
                result = await self.call(DEVICE, {"node": THERMOSTAT, "setpoint": 21})
            self.assertEqual(result["structuredContent"]["error"]["code"], code)
            self.assertEqual((len(self.sent), rows), (written - 1, [None] * written + ["cancelled"]))

    async def test_access_that_ends_during_a_call_stops_the_next_command(self):
        """Revoked while the row was written: before the first command, and between two."""
        await self.allow(THERMOSTAT)
        for written, code in ((1, "unauthorized"), (2, "command_failed")):
            token = self.sign_in()
            grant_id = mcp_oauth.authenticate_access(token).grant_id
            self.sent.clear()
            real, rows = mcp_control._recorded, []

            async def recorded(rt, actor, target, op, result=None):
                rows.append(result)
                if len(rows) == written:
                    self.assertTrue(mcp_oauth.revoke_grant(grant_id, actor="admin"))
                return await real(rt, actor, target, op, result)

            with self.subTest(written=written), mock.patch.object(mcp_control, "_recorded", recorded):
                result = await self.call(DEVICE, {"node": THERMOSTAT, "setpoint": 21}, token=token)
                self.assertEqual(result["structuredContent"]["error"]["code"], code)
                self.assertEqual((len(self.sent), rows), (written - 1, [None] * written + ["cancelled"]))

    async def test_a_call_cancelled_before_its_command_says_so_in_the_history(self):
        """Cancelled while its row is being written, and while the access is checked again."""
        await self.allow(LAMP)
        access, append = mcp_oauth.authenticate_access(self.access_token), store_sql.append_audit
        for where in ("row", "check"):
            reached, release, before = threading.Event(), threading.Event(), len(self.history())

            def slow_append(*args, where=where, reached=reached, release=release, **kwargs):
                if where == "row" and kwargs["result"] is None:
                    reached.set()
                    release.wait(10)
                append(*args, **kwargs)

            async def ended(_access, _tool, reached=reached):
                reached.set()
                await asyncio.Event().wait()

            with (self.subTest(where=where), mock.patch.object(store_sql, "append_audit", slow_append),
                  mock.patch.object(mcp_control, "_ended", ended)):
                task = asyncio.create_task(mcp_tools.call(access, DEVICE, {"node": LAMP, "switch": True}, secret=None,
                                                          alarm_engine=None, rt=self.rt))
                self.assertTrue(await asyncio.to_thread(reached.wait, 10))
                task.cancel()
                await asyncio.sleep(0.05)
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                rows = self.history()
                self.assertEqual([row["result"] for row in rows[:len(rows) - before]], ["cancelled", None])
        self.assertEqual(self.sent, [])

    async def test_access_that_ends_while_the_alarm_is_asked_sends_nothing(self):
        await self.allow(LAMP)
        grant_id = mcp_oauth.authenticate_access(self.access_token).grant_id

        async def objection(_rt, _target):
            self.assertTrue(mcp_oauth.revoke_grant(grant_id, actor="admin"))

        with mock.patch.object(proxy, "_alarm_objection", objection):
            await self.refused("unauthorized")

    async def test_the_limit_per_hour(self):
        await self.allow(LAMP)
        with mock.patch.object(mcp_control, "COMMAND_LIMIT", 2):
            for _ in range(2):
                self.assertFalse((await self.call(DEVICE, {"node": LAMP, "switch": True}))["isError"])
            await self.refused("too_many_commands")
            other = self.sign_in()
            self.assertFalse((await self.call(DEVICE, {"node": LAMP, "switch": True}, token=other))["isError"])


class CombinedClientHttpTests(_Rpc, McpHttpBase):
    RULE_ID = "synthetic-lamp-rule"

    def runtime(self):
        store = store_sql.load_automations(self.engine, self.path, writer=store_sql.automations_db_writer(self.engine))
        store.rules[self.RULE_ID] = Rule.from_dict({
            "id": self.RULE_ID,
            "enabled": True,
            "trigger": {"type": "time", "at": "07:00"},
            "actions": [{"op": "switch", "node": LAMP, "on": True}],
        })
        store.save()
        return proxy.ProxyRuntime(engine=AutomationEngine(store),
                                  registry=Registry(self.path.with_name("registry.json"), copy.deepcopy(NODES)))

    async def asyncSetUp(self):
        env_patch = mock.patch.dict(os.environ, {
            "HESTIA_BUDGET_HTTP_ENABLED": "1",
            "HESTIA_BUDGET_ANALYTICS_ENABLED": "1",
            "HESTIA_BUDGET_RECEIPTS_ENABLED": "1",
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)
        await super().asyncSetUp()
        self.addCleanup(alarm.reset_limits)
        self.addCleanup(mcp_rpc.reset_limits)
        self.client_id, self.secret = self.new_client(
            allow_receipts=True, allow_automations=True, allow_devices=True, allow_devices_with_budget=True)
        self.wide = " ".join(mcp_oauth.SCOPES_SUPPORTED)
        self.access_token = self.tokens(self.client_id, self.secret, scope=self.wide)[0]["access_token"]
        self.wire_audit()
        self.rt.alarm_engine = None
        self.rt.state.switches[LAMP] = False
        self.rt.state.reported_switches.add(LAMP)
        self.sent = []
        real = proxy.process_control_op

        async def record(rt, op):
            if op["op"] == "assistant_set":
                return await real(rt, op)
            self.sent.append(op)
            return {"ok": True}

        patch = mock.patch.object(proxy, "process_control_op", record)
        patch.start()
        self.addCleanup(patch.stop)
        await proxy.process_control_op(self.rt, {"op": "assistant_set", "target": LAMP, "allowed": True})

    async def test_combined_client_lists_and_calls_all_four_tool_groups(self):
        listed = (await (await self.rpc("tools/list")).json())["result"]["tools"]
        names = {tool["name"] for tool in listed}
        self.assertTrue({"budget_accounts", "list_receipts", DEVICE, "automation_update"} <= names)
        version = mcp_automations.version(self.rt.engine.store.rules[self.RULE_ID])
        for tool, args in (
                ("budget_accounts", {}),
                ("list_receipts", {}),
                (DEVICE, {"node": LAMP, "switch": True}),
                ("automation_update", {"id": self.RULE_ID, "patch": {"enabled": False}, "expected_version": version})):
            with self.subTest(tool=tool):
                result = await self.call(tool, args)
                self.assertFalse(result["isError"], result)
        self.assertEqual(self.sent, [{"op": "switch", "node": LAMP, "on": True}])
        self.assertFalse(self.rt.engine.store.rules[self.RULE_ID].enabled)
