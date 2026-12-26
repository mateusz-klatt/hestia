"""The MCP tool that reads the home's devices: what it shows, what it withholds and who may call it."""
import copy
import json
import os
from types import SimpleNamespace
import unittest
from unittest import mock

from sqlalchemy import select

from hestia import alarm, api_contract, db, mcp_devices, mcp_oauth, mcp_rpc, mcp_tools, proxy, store_sql
from hestia.classifier import DeviceType
from hestia.registry import KLIMA_KEY, Registry, assistant_allowed
from tests.mcp_fixture import ALL_SCOPES, McpHttpBase
from tests.test_mcp_rpc import _Rpc

READ = "hestia.devices.read"
TOOL = "device_status"
SEEN = "2026-12-24T10:00:00Z"
KLIMA = {"file": "/ext/infrared/synthetic.ir", "modes": {"heat": [21]}, "power_on": {}, "presets": ["off"]}
NODES = {
    "7": {"type": "door", "name": "Synthetic door", "room": "Synthetic hall", "battery": 0, "last_seen": SEEN},
    "11": {"type": "blind", "last_seen": SEEN},
    "20": {"type": "light", "endpoint_names": {"1": "Synthetic left", "2": "Synthetic right"}},
    "21": {"type": "plug", "name": "Synthetic\x07 plug"},
    "30": {"type": "motion", "name": "Synthetic sensor", "battery": 80, "last_seen": SEEN},
    "31": {"type": "unknown", "last_seen": SEEN},
    "40": {"type": "thermostat", "last_seen": SEEN},
    "41": {"type": "thermostat", "name": "Synthetic removed", "inactive": True, "last_seen": SEEN},
}


class CatalogTests(unittest.TestCase):
    def test_the_scope_means_seeing_the_home_and_no_other_scope_does(self):
        self.assertEqual(mcp_oauth.scope_ceiling([READ]), {"ioc.view"})
        self.assertNotIn("ioc.view", mcp_oauth.scope_ceiling(set(mcp_oauth.SCOPES_SUPPORTED) - {READ}))
        self.assertIn("whether somebody is at home", mcp_oauth.SCOPE_DESCRIPTIONS[READ])
        self.assertIn(READ, mcp_oauth.ADDED_READ_SCOPES)

    def test_the_tool_only_reads(self):
        tool = mcp_tools.TOOLS[TOOL].descriptor()
        self.assertEqual(tool["securitySchemes"][0]["scopes"], [READ])
        self.assertEqual((tool["annotations"]["readOnlyHint"], tool["inputSchema"]["properties"]), (True, {}))

    def test_every_field_of_a_device_is_classified(self):
        """A new field of a device must be judged here before an assistant sees it."""
        shown = {*mcp_devices._STATE, "type", "battery", "last_seen", "name", "room", "endpoints", "endpoint_names"}
        withheld = {"motion", "power", "confidence", "thermostat_last_cmd", "voltage_v"}
        self.assertFalse(shown & withheld)
        self.assertEqual(shown | withheld, set(api_contract.DeviceInfo.model_fields))


class DeviceTests(_Rpc, McpHttpBase):
    def runtime(self):
        return proxy.ProxyRuntime(registry=Registry(self.path.with_name("registry.json"), copy.deepcopy(NODES)))

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.addCleanup(alarm.reset_limits)
        self.addCleanup(mcp_rpc.reset_limits)
        self.client_id, self.secret = self.new_client()
        self.access_token = self.sign_in()
        self.wire_audit()
        klima = mock.patch.object(proxy, "KLIMA", KLIMA)
        klima.start()
        self.addCleanup(klima.stop)

    def sign_in(self, user="admin", scope=READ):
        return self.tokens(self.client_id, self.secret, user=user, scope=scope)[0]["access_token"]

    async def names(self, token=None):
        listed = (await (await self.rpc("tools/list", token=token)).json())["result"]["tools"]
        return [tool["name"] for tool in listed]

    async def status(self):
        result = await self.call(TOOL)
        self.assertFalse(result["isError"], result)
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        return result["structuredContent"]

    async def assert_refused(self, code, token=None, arguments=None):
        result = await self.call(TOOL, arguments, token=token)
        self.assertTrue(result["isError"], result)
        self.assertEqual(result["structuredContent"]["error"]["code"], code)

    async def test_what_the_devices_last_reported(self):
        state = self.rt.state
        state.doors[7], state.levels[11], state.gang[20] = "closed", 0, {1: True, 2: False}
        state.switches[21], state.plug_w[21], state.plug_kwh[21], state.plug_v[21] = False, 0.0, 1.5, 230.0
        state.thermostat_setpoint[40], state.thermostat_on[40], state.temperature[40] = 21.5, True, 20.0
        devices = {device["node"]: device for device in (await self.status())["devices"]}
        self.assertEqual(devices, {
            7: {"node": 7, "name": "Synthetic door", "room": "Synthetic hall", "type": "door", "battery": 0,
                "state": {"door": "closed"}},
            11: {"node": 11, "type": "blind", "last_seen": SEEN, "state": {"level": 0}},
            20: {"node": 20, "type": "light", "multi_channel": True,
                 "channel_names": {"1": "Synthetic left", "2": "Synthetic right"},
                 "state": {"channels": {"1": True, "2": False}}},
            21: {"node": 21, "name": "Synthetic plug", "type": "plug",
                 "state": {"switch": False, "power_w": 0.0, "energy_kwh": 1.5}},
            30: {"node": 30, "name": "Synthetic sensor", "type": "motion", "battery": 80, "state": {}},
            31: {"node": 31, "type": "unknown", "state": {}},
            40: {"node": 40, "type": "thermostat", "last_seen": SEEN,
                 "state": {"setpoint": 21.5, "thermostat_on": True, "temperature": 20.0}},
        })

    async def test_access_that_ends_while_the_alarm_is_asked_reads_nothing(self):
        grant_id = mcp_oauth.authenticate_access(self.access_token).grant_id

        async def revoke_during_alarm(_rt, _allowed):
            self.assertTrue(mcp_oauth.revoke_grant(grant_id, actor="admin"))
            return frozenset()

        with mock.patch.object(mcp_devices, "_blocked_targets", revoke_during_alarm):
            await self.assert_refused("unauthorized")

    async def test_a_stored_multi_channel_mark_is_shown_before_any_channel_reports(self):
        self.rt.registry.nodes["21"]["multi_channel"] = True
        self.rt.state.switches[21] = True
        devices = {device["node"]: device for device in (await self.status())["devices"]}
        self.assertEqual(devices[21], {"node": 21, "name": "Synthetic plug", "type": "plug",
                                       "multi_channel": True, "state": {"switch": True}})

    async def test_motion_changes_nothing_in_the_result(self):
        self.rt.state.temperature[31] = 19.0
        results = []
        for motion in (True, False):
            for node in (30, 31, 40):  # 31 has no type, and somebody gave 40 the wrong one
                self.rt.state.motion[node] = motion
            for node in ("7", "30", "31", "40"):
                self.rt.registry.nodes[node]["last_seen"] = f"2026-12-24T11:00:0{int(motion)}Z"
            results.append(await self.status())
        self.assertEqual(results[0], results[1])
        self.assertNotIn("2026-12-24T11", json.dumps(results))
        self.assertEqual(results[0]["devices"][5], {"node": 31, "type": "unknown", "state": {"temperature": 19.0}})

    async def test_a_sensor_for_doors_or_motion_never_says_when_it_reported(self):
        """Not even while no motion is known, for example when the saved state is lost."""
        shown = {device["type"] for device in (await self.status())["devices"] if "last_seen" in device}
        self.assertEqual(shown, {"blind", "thermostat"})
        self.assertEqual({kind.value for kind in DeviceType} - mcp_devices._TIMED, {"door", "motion", "unknown"})

    async def test_the_sensors_that_have_a_reading(self):
        self.assertEqual((await self.status())["sensors"], {})
        state = self.rt.state
        state.outdoor_temp, state.outdoor_temp_ts, state.crib_temp, state.crib_humidity = -3.0, 0.0, 20.5, 45
        self.assertEqual((await self.status())["sensors"], {
            "crib": {"temperature": 20.5, "humidity": 45},
            "outdoor": {"temperature": -3.0, "measured_at": "1970-01-01T00:00:00Z"}})

    async def test_the_air_conditioning_only_has_the_last_command(self):
        self.assertEqual((await self.status())["air_conditioning"], {"confirmed": False, "last_command": None})
        self.rt.state.klima = {"power": False, "mode": "heat", "temp": None}
        shown = await self.status()
        self.assertEqual(shown["air_conditioning"],
                         {"confirmed": False, "last_command": {"power": False, "mode": "heat"}})
        self.assertNotIn("infrared", json.dumps(shown))
        self.rt.registry.nodes[KLIMA_KEY] = {"inactive": True}
        self.assertIsNone((await self.status())["air_conditioning"])
        del self.rt.registry.nodes[KLIMA_KEY]
        with mock.patch.object(proxy, "KLIMA", {}):
            self.assertIsNone((await self.status())["air_conditioning"])

    async def test_a_connection_from_before_the_scope_sees_nothing(self):
        before = self.sign_in(scope=ALL_SCOPES)
        self.assertEqual(await self.names(), [TOOL])
        self.assertNotIn(TOOL, await self.names(before))
        await self.assert_refused("insufficient_scope", before)

    async def test_the_person_needs_to_see_the_home_right_now(self):
        viewer = self.sign_in("viewer")
        self.assertEqual(await self.names(viewer), [])  # the legacy phase: administrators only
        await self.assert_refused("forbidden", viewer)
        store_sql.activate_catalog_compat(path=self.path)
        self.grant("viewer")
        self.assertEqual(await self.names(viewer), [])
        await self.assert_refused("forbidden", viewer)
        self.grant("viewer", "ioc.view")
        self.assertEqual(await self.names(viewer), [TOOL])
        self.assertFalse((await self.call(TOOL, token=viewer))["isError"])
        self.grant("viewer")
        await self.assert_refused("forbidden", viewer)

    def grant(self, user, *permissions):
        grants = [{"permission_id": permission, "target_owner": None} for permission in permissions]
        store_sql.replace_user_grants(user, grants, actor="admin", path=self.path)

    async def test_a_revoked_connection_an_argument_and_old_accounts_are_refused(self):
        await self.assert_refused("invalid_arguments", arguments={"node": 7})
        with mock.patch.object(mcp_oauth, "is_live", return_value=False):
            await self.assert_refused("unauthorized")
        with mock.patch.dict(os.environ, {"HESTIA_PERSIST": "json"}):
            await self.assert_refused("unavailable")

    async def test_a_ticked_device_used_by_the_alarm_or_with_an_unreadable_alarm_is_not_shown_controllable(self):
        for target in (11, 21, KLIMA_KEY):
            self.rt.registry.set_assistant(target, True)
        with self.sessions() as session:
            before_settings = session.execute(select(db.AlarmSettings.__table__)).all()
        # Before the alarm watches 11 or 21, both and the air conditioning are controllable, without mutating alarm rows.
        shown = await self.status()
        self.assertEqual([item["node"] for item in shown["devices"] if item.get("can_control")], [11, 21])
        self.assertTrue(shown["air_conditioning"]["can_control"])
        with self.sessions() as session:
            self.assertEqual(session.execute(select(db.AlarmSettings.__table__)).all(), before_settings)
        # Adding node 11 to the alarm hides can_control in device_status without deleting the stored tick.
        self.rt.alarm_engine.put_settings({"enabled_sensors": [{"node": 11, "kind": "door"}]}, "admin")
        shown = await self.status()
        self.assertEqual([item["node"] for item in shown["devices"] if item.get("can_control")], [21])
        self.assertTrue(assistant_allowed(self.rt.registry, 11))
        # Also works with a stub alarm engine, and hides all ticked devices when the alarm cannot be asked.
        with mock.patch.object(self.rt, "alarm_engine", SimpleNamespace(uses_sensor=lambda node: node == 21)):
            shown = await self.status()
            self.assertEqual([item["node"] for item in shown["devices"] if item.get("can_control")], [11])
        with self.assertLogs("hestia.proxy", "ERROR"), mock.patch.object(self.rt.alarm_engine, "_recovered", False):
            shown = await self.status()
            self.assertEqual([item["node"] for item in shown["devices"] if item.get("can_control")], [])
            self.assertTrue(shown["air_conditioning"]["can_control"])
        broken = SimpleNamespace(uses_sensor=mock.Mock(side_effect=RuntimeError("synthetic")))
        with self.assertLogs("hestia.proxy", "ERROR"), mock.patch.object(self.rt, "alarm_engine", broken):
            shown = await self.status()
            self.assertEqual([item["node"] for item in shown["devices"] if item.get("can_control")], [])
