"""The remote MCP tool that reads the home's devices. It changes nothing.

It has a scope of its own, because what lamps, doors and plugs do can show whether somebody is at home: whoever
connected an assistant before the scope existed did not agree to that. It also needs what ``/api/discovery`` needs,
``ioc.view`` or, in the legacy phase, the admin role, checked in the same snapshot as the token, its grant, the client
and the user (:func:`hestia.mcp_automations._authorize`).

Only the fields named here leave Hestia (:data:`_STATE` and :func:`_device`). Left out on purpose:

* whether a sensor detects motion, and when a sensor for motion or doors last reported (:data:`_TIMED`): that says
  directly when somebody was there,
* devices that an administrator marked inactive, as in the apps,
* infrared files and buttons, addresses, and how sure Hestia is about the type.
"""
from __future__ import annotations

import asyncio

from . import mcp_oauth
from .mcp_automations import _Refused, _answer, _authorize, _require_current_accounts, _shown

VIEW = "ioc.view"
# The live fields of api_contract.DeviceInfo that are shown, under the names that automations use for them too.
_STATE = ("level", "switch", "door", "setpoint", "thermostat_on", "temperature", "power_w", "energy_kwh")
_MOTION = "motion"
# The types whose last report is shown. Not those that report when somebody walks past or opens a door, and not
# "unknown", which may be one of them.
_TIMED = frozenset({"light", "blind", "thermostat", "plug", "smoke", "water"})
_SENSORS = {"crib": ("crib_temp", "crib_humidity", "crib_temp_ts"),
            "outdoor": ("outdoor_temp", "outdoor_humidity", "outdoor_temp_ts")}


def _known(**fields) -> dict:
    """The fields that have a value. False and 0 are values."""
    return {name: _shown(value) for name, value in fields.items() if value is not None}


def _device(node, entry, allowed, *, multi_channel: bool = False) -> dict:
    state = {name: entry[name] for name in _STATE}
    channels = {str(channel): on for channel, on in (entry["endpoints"] or {}).items()}
    timed = entry["type"] in _TIMED and entry[_MOTION] is None  # a user may have given a motion sensor another type
    return {"node": int(node), **_known(
        name=entry.get("name"), room=entry.get("room"), type=entry["type"], battery=entry["battery"],
        multi_channel=True if multi_channel else None,
        channel_names=entry.get("endpoint_names") or None, last_seen=entry["last_seen"] if timed else None,
        state=_known(**state, channels=channels or None), can_control=allowed or None)}


def _air_conditioning(rt, allowed) -> "dict | None":
    """What the last infrared command asked for, or None without an air conditioning."""
    from . import proxy

    if not proxy.KLIMA or proxy.is_inactive(rt.registry, proxy.KLIMA_KEY):
        return None
    sent = rt.state.klima
    shown = {"confirmed": False, "last_command": _known(**sent) if sent else None}
    return {**shown, "can_control": True, "options": _shown(proxy.KLIMA["power_on"])} if allowed else shown


def _watched_by_alarm(engine, nodes: list[int], default_watched: set[int]) -> set[int]:
    from . import alarm

    if not getattr(engine, "_recovered", True):
        raise LookupError("alarm not recovered")
    if not isinstance(engine, alarm.AlarmEngine):
        return {node for node in nodes if engine.uses_sensor(node)}
    with engine._factory()() as session:
        row = session.get(alarm.AlarmSettings, 1)
        raw = None if row is None else row.enabled_sensors
    watched = default_watched if raw is None else {item["node"] for item in alarm.parse_sensors(raw)}
    return watched.intersection(nodes)


async def _blocked_targets(rt, allowed: dict) -> set[int]:
    from . import alarm
    from .proxy import KLIMA_KEY, log

    ticked = [target for target, marked in allowed.items() if marked and target != KLIMA_KEY]
    engine = getattr(rt, "alarm_engine", None)
    if not ticked or engine is None:
        return set()
    default_watched = {item["node"] for item in alarm.sensors_from_registry(getattr(engine, "registry", None))}
    try:
        return await asyncio.to_thread(_watched_by_alarm, engine, ticked, default_watched)
    except Exception:
        log.exception("the alarm settings could not be read")
        return set(ticked)


def _status(rt, blocked: "set[int] | None" = None) -> dict:
    from .proxy import KLIMA_KEY, _known_endpoints, _merged_discovery, assistant_targets, globals_snapshot

    _require_current_accounts()
    allowed = assistant_targets(rt)
    if blocked:
        allowed = {target: (False if target in blocked else marked) for target, marked in allowed.items()}
    readings = globals_snapshot(rt.state)
    sensors = {name: _known(temperature=readings[temperature], humidity=readings[humidity], measured_at=readings[at])
               for name, (temperature, humidity, at) in _SENSORS.items()}
    reg = rt.registry.nodes
    return {"devices": [_device(node, entry, allowed.get(int(node), False),
                                multi_channel=bool(_known_endpoints(rt, int(node), reg.get(node, {}))))
                        for node, entry in _merged_discovery(rt).items()],
            "sensors": {name: reading for name, reading in sensors.items() if reading},
            "air_conditioning": _air_conditioning(rt, allowed.get(KLIMA_KEY, False))}


async def _run_status(access, tool, args, rt) -> dict:
    from . import mcp_tools
    from .proxy import assistant_targets

    async def work():
        if mcp_tools.arguments(tool, args) is None:
            raise _Refused("invalid_arguments")
        await asyncio.to_thread(_authorize, access, tool.permission, tool.scope)
        _require_current_accounts()
        blocked = await _blocked_targets(rt, assistant_targets(rt))
        await asyncio.to_thread(_authorize, access, tool.permission, tool.scope)  # it may have ended while that waited
        return mcp_tools.success_result(_status(rt, blocked))

    return await _answer(access, tool, work)


def tools(tool) -> tuple:
    """The catalog entries, built with ``tool`` (:class:`hestia.mcp_tools.Tool`)."""
    return (
        tool(name="device_status", title="Home devices", scope=mcp_oauth.SCOPE_DEVICES_READ, permission=VIEW,
             properties={}, run=_run_status,
             description="The devices of the home with their name, room, type, battery (percent) and state. state is "
                         "what Hestia last heard from the device, which can be a while ago. A field it does not know "
                         "is missing: never guess it. level: 0 is closed or off, 99 is fully open or full brightness. "
                         "switch and thermostat_on: true is on. door: open or closed. multi_channel: true when a "
                         "switch has numbered channels (1, 2), even before their states or names are known. "
                         "channels: whether each channel "
                         "of a double switch is on, channel_names has their names. setpoint and temperature are in "
                         "degrees Celsius, power_w in watts, energy_kwh is the total so far. last_seen (UTC) is when "
                         "the gateway last mentioned the device, so it does not prove that the device works. Sensors "
                         "for doors and motion do not have it, and motion is not shown at all. sensors: temperature "
                         "and humidity (percent) of the crib and outdoor sensors, with the time in measured_at. "
                         "air_conditioning: it reports nothing, so last_command is what Hestia last sent and "
                         "confirmed is always false: somebody may have used the remote control since. null means "
                         "that there is none. can_control marks what an administrator allows assistants to control: "
                         "only a connection with that permission has the tools for it, and options lists the modes and "
                         "temperatures of the air conditioning. This tool changes nothing."),
    )
