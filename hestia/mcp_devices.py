"""The remote MCP tool that reads the home's devices. It changes nothing.

It has a scope of its own, because what lamps, doors and plugs do can show whether somebody is at home: whoever
connected an assistant before the scope existed did not agree to that. It also needs what ``/api/discovery`` needs,
``ioc.view`` or, in the legacy phase, the admin role, checked in the same snapshot as the token, its grant, the client
and the user (:func:`hestia.mcp_automations._authorize`).

Only the fields named here leave Hestia (:data:`_STATE` and :func:`_device`). Left out on purpose:

* whether a sensor detects motion, and when a motion sensor last reported: that says directly who is there when,
* devices that an administrator marked inactive, as in the apps,
* infrared files and buttons, addresses, and how sure Hestia is about the type.
"""
from __future__ import annotations

from . import mcp_oauth
from .mcp_automations import _reader, _require_current_accounts, _shown

VIEW = "ioc.view"
# The live fields of api_contract.DeviceInfo that are shown, under the names that automations use for them too.
_STATE = ("level", "switch", "door", "setpoint", "thermostat_on", "temperature", "power_w", "energy_kwh")
_MOTION = "motion"
_SENSORS = {"crib": ("crib_temp", "crib_humidity", "crib_temp_ts"),
            "outdoor": ("outdoor_temp", "outdoor_humidity", "outdoor_temp_ts")}


def _known(**fields) -> dict:
    """The fields that have a value. False and 0 are values."""
    return {name: _shown(value) for name, value in fields.items() if value is not None}


def _device(node, entry) -> dict:
    state = {name: entry[name] for name in _STATE}
    channels = {str(channel): on for channel, on in (entry["endpoints"] or {}).items()}
    senses_motion = entry["type"] == _MOTION or entry[_MOTION] is not None
    return {"node": int(node), **_known(
        name=entry.get("name"), room=entry.get("room"), type=entry["type"], battery=entry["battery"],
        channel_names=entry.get("endpoint_names") or None, last_seen=None if senses_motion else entry["last_seen"],
        state=_known(**state, channels=channels or None))}


def _air_conditioning(rt) -> "dict | None":
    """What the last infrared command asked for, or None without an air conditioning."""
    from . import proxy

    if not proxy.KLIMA or proxy.is_inactive(rt.registry, proxy.KLIMA_KEY):
        return None
    sent = rt.state.klima
    return {"confirmed": False, "last_command": _known(**sent) if sent else None}


def _status(rt) -> dict:
    from .proxy import _merged_discovery, globals_snapshot

    _require_current_accounts()
    readings = globals_snapshot(rt.state)
    sensors = {name: _known(temperature=readings[temperature], humidity=readings[humidity], measured_at=readings[at])
               for name, (temperature, humidity, at) in _SENSORS.items()}
    return {"devices": [_device(node, entry) for node, entry in _merged_discovery(rt).items()],
            "sensors": {name: reading for name, reading in sensors.items() if reading},
            "air_conditioning": _air_conditioning(rt)}


def tools(tool) -> tuple:
    """The catalog entries, built with ``tool`` (:class:`hestia.mcp_tools.Tool`)."""
    return (
        tool(name="device_status", title="Home devices", scope=mcp_oauth.SCOPE_DEVICES_READ, permission=VIEW,
             properties={}, run=_reader(_status),
             description="The devices of the home with their name, room, type, battery (percent) and state, and when "
                         "each one last reported (last_seen, UTC). state is what the device last reported, and a "
                         "field Hestia has not heard since it started is missing: never guess it. level: 0 is closed "
                         "or off, 99 is fully open or full brightness. switch and thermostat_on: true is on. "
                         "channels: the same for each channel of a double switch. setpoint and temperature are in "
                         "degrees Celsius, power_w in watts, energy_kwh is the total so far. The air conditioning "
                         "reports nothing: last_command is what Hestia last sent, and somebody may have used the "
                         "remote control since. Motion is not shown here. This tool cannot control anything."),
    )
