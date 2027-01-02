"""The remote MCP tools for home automations: list, read and edit existing rules. No create, delete or "run now".

Reading and editing have a scope each. Any client may ask for the one for reading, but only a client registered with
``allow_automations`` can be granted the one for editing. Both also need what ``/api/automations`` needs:
``ioc.configure`` or, in the legacy phase, the admin role. That is checked in the same snapshot as the token, its
grant, the client and the user (:func:`_authorize`), for an edit under the save lock.

An edit replaces whole top-level fields of one rule and is saved the way the web saves it
(:func:`hestia.proxy._commit_automation`): durably first, then live. Saving runs no action and leaves the edge and
debounce state of the other rules alone. The merged rule goes through :meth:`hestia.automations.Rule.from_dict`. On
top of that the tool refuses what an assistant could get wrong without anybody noticing:

* a rule that changed since it was read (:func:`version`),
* changing or switching on a rule unless every device it acts on may be controlled by assistants
  (:func:`hestia.proxy.assistant_targets`) and is not used by the alarm (switching a rule off skips that check),
* a new trigger, condition or action that names something the server does not know (:class:`_Known`), or that
  compares a field with a value it never reports,
* adding a ``raw`` or ``ir`` action, or changing anything other than ``enabled`` on a rule that has one
  (:func:`_read_only`),
* a new value for a field that was not shown exactly (:func:`_shown`), so that no clipped text is written back,
* more than :data:`MAX_PARTS` conditions or actions, because a run of thousands would hold up the home and flood the
  event log,
* more than :data:`CHANGE_LIMIT` changes an hour through one connection.

The address of a phone never leaves Hestia: the tools have a reference in its place (:func:`_phone`).
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from zoneinfo import ZoneInfo

from . import authz, mcp_oauth, store_sql
from .alarm import PERMISSION_VIEW as ALARM_VIEW, QuotaTable, configured_zone
from .automations import Rule, rule_uses_household, rule_vocab, spec_uses_household, spec_version
from .budget import ingress_credential
from .budget.views import BudgetAccessDenied
from .registry import KLIMA_KEY

CONFIGURE = "ioc.configure"
FIELDS = ("enabled", "modes", "debounce", "trigger", "conditions", "actions")
MESSAGES = {
    "version_conflict": ("The automation is not the version you read, so nothing was saved. Read it again with "
                         "automation_get. If your change is already there, an earlier call saved it."),
    "unknown_device": ("Hestia does not know this device, channel or phone, or the device is marked inactive. Nothing "
                       "was saved. A phone gets a new reference when Hestia restarts, so read that again."),
    "action_not_allowed": ("Raw and infrared actions cannot be added here. Nothing was saved. The user can add them in "
                           "Hestia."),
    "field_not_editable": ("This field is in read_only_fields, so it cannot be changed here: it could not be shown "
                           "exactly, or the automation has a raw or infrared action. Nothing was saved. The user can "
                           "change it in Hestia."),
    "too_many_changes": ("Too many changes were made through this connection in the last hour. Nothing was saved. Tell "
                         "the user, who can make the change in Hestia, or try again later."),
    "save_failed": "The change could not be stored, so nothing was saved. Try again later.",
}
# Saved changes are rows in the household's own history, which a looping assistant must not push out. This table is
# apart from those of mcp_rpc: a charge there drops every bucket that was idle for a minute, so no hour would add up.
CHANGE_LIMIT = 30
_CHANGE_WINDOW = 3600.0
# How many conditions, and how many actions, an assistant may give an automation.
MAX_PARTS = 20
CHANGES = QuotaTable()
_log = logging.getLogger(__name__)
_AUDIT_TARGET_MAX = 256
_AUDIT_VALUE_MAX = 600
_PHONE_KEY = secrets.token_bytes(32)
_MAX_SAFE_INTEGER = 2**53 - 1
# Every device action but a raw frame. A new kind of action stays refused until somebody adds it here.
_DEVICE_OPS = frozenset({"cover", "level", "switch", "lights", "thermostat", "thermostat_power"})
# The fields that do not report a number, with what they report. Compared with anything else, a test never changes.
_REPORTED = {"door": ("open", "closed"), "motion": (True, False), "switch": (True, False),
             "thermostat_on": (True, False)}
# Where a ValueError of Rule.from_dict says the mistake is. The rest of its text can quote the patch.
_PATH = re.compile(r"(?:rule\.)?((?:enabled|modes|debounce|trigger|conditions|actions)(?:\[\d+\])?(?:\.[a-z_]+)?)")

_EDIT_ANNOTATIONS = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False}
_ID = {"type": "string", "minLength": 1, "maxLength": 4096, "description": "The id from automations_list."}
_VERSION = {"type": "string", "minLength": 1, "maxLength": 64,
            "description": "The version of the automation you read. If it has changed since, nothing is saved."}


def _patch_schema() -> dict:
    vocab = rule_vocab()
    nodeless = " and ".join(name for name, is_global in vocab["state_fields"].items() if is_global)
    days = {"type": "array", "minItems": 1, "items": {"type": "integer", "minimum": 0, "maximum": 6},
            "description": "Only on these days, 0 is Monday. Leave out for every day."}
    clock = {"type": "string", "pattern": r"^([01][0-9]|2[0-3]):[0-5][0-9]$", "description": "HH:MM in time_zone."}
    channel = {"type": "integer", "enum": [1, 2], "description": "One channel of a double switch."}
    test = {
        "node": {"type": "integer", "minimum": 0,
                 "description": f"The number of the device. Leave it out for {nodeless}."},
        "field": {"type": "string", "enum": list(vocab["state_fields"])},
        "op": {"type": "string", "enum": vocab["cmp_ops"]},
        "value": {"anyOf": [{"type": "boolean"}, {"type": "number"}, {"type": "string"}],
                  "description": "door: open or closed. motion, switch and thermostat_on: true or false (true is "
                                 "motion or on). These four only with eq or ne. The other fields: a number."},
        "endpoint": channel,
    }
    return {
        "type": "object", "additionalProperties": False, "minProperties": 1,
        "description": "Only the fields to change. Each one replaces the whole field.",
        "properties": {
            "enabled": {"type": "boolean", "description": "Whether the automation is on."},
            "modes": {"type": "array", "minItems": 1, "items": {"type": "string", "enum": vocab["modes"]},
                      "description": "The server modes in which it runs."},
            "debounce": {"type": "number", "minimum": 0,
                         "description": "The least number of seconds between two runs."},
            "trigger": {
                "type": "object", "additionalProperties": False, "required": ["type"],
                "description": "What starts it. scene: node, scene_id. state: node, field, op, value. time: at, days. "
                               "sun: event, offset_min, days. presence: phone, event. cron: expr. household: state.",
                "properties": {
                    "type": {"type": "string", "enum": vocab["trigger_types"]},
                    **test, "at": clock, "days": days,
                    "scene_id": {"type": "integer", "minimum": 0, "description": "The scene number of the button."},
                    "event": {"type": "string", "enum": [*vocab["sun_events"], *vocab["presence_events"]]},
                    "offset_min": {"type": "integer", "minimum": -1440, "maximum": 1440,
                                   "description": "Minutes after the sun event, negative for before it. Default 0."},
                    "phone": {"type": "string", "description": "A phone that an automation already uses, by the "
                                                               "reference that the tools show for it."},
                    "expr": {"type": "string", "description": "Five cron fields in time_zone: minute, hour, day, month "
                                                              "and weekday (0 and 7 are Sunday)."},
                    "state": {"type": "string", "enum": vocab["household_trigger_states"],
                              "description": "Whole-household presence from enrolled phones: occupied, empty, or any "
                                             "(any requires a time_window condition)."},
                },
            },
            "conditions": {
                "type": "array", "maxItems": MAX_PARTS,
                "description": "All must hold when the trigger fires. A state test: node, field, op, value. A time "
                               "window: type time_window, start, end, days. Whole-household presence: type household, "
                               "state (occupied or empty).",
                "items": {"type": "object", "additionalProperties": False,
                          "properties": {"type": {"type": "string", "enum": vocab["condition_types"]}, **test,
                                         "start": clock, "end": clock, "days": days,
                                         "state": {"type": "string", "enum": vocab["household_states"],
                                                   "description": "Whole-household presence required: occupied or empty."}}},
            },
            "actions": {
                "type": "array", "minItems": 1, "maxItems": MAX_PARTS,
                "description": "What it does, in order. cover and level: node, value. switch: node, on, and endpoint "
                               "for one channel. lights: channels. thermostat: node, celsius. thermostat_power: node, "
                               "on.",
                "items": {
                    "type": "object", "additionalProperties": False, "required": ["op"],
                    "properties": {
                        "op": {"type": "string", "enum": sorted(_DEVICE_OPS)},
                        "node": {"type": "integer", "minimum": 0, "maximum": 255,
                                 "description": "The number of the device."},
                        "value": {"type": "integer", "minimum": 0, "maximum": 99,
                                  "description": "0 is closed or off, 99 is fully open or full brightness."},
                        "on": {"type": "boolean"},
                        "endpoint": channel,
                        "celsius": {"type": "number", "minimum": 4, "maximum": 28},
                        "channels": {"type": "array", "minItems": 1, "maxItems": 255,
                                     "items": {"type": "array", "minItems": 2, "maxItems": 2,
                                               "items": {"type": "integer"}},
                                     "description": "Pairs of node and value (0 to 99)."},
                    },
                },
            },
        },
    }


def tools(tool) -> tuple:
    """The catalog entries, built with ``tool`` (:class:`hestia.mcp_tools.Tool`)."""
    read = {"scope": mcp_oauth.SCOPE_AUTOMATIONS_READ, "permission": CONFIGURE}
    return (
        tool(name="automations_list", title="Home automations", **read, properties={}, run=_reader(_list),
             description="The home automations: id, whether each one is on, what triggers it, and its version. "
                         "not_listed counts those whose id cannot be shown. devices lists what an automation can "
                         "use: the node number, and the name, room, type and channel names where Hestia has them."),
        tool(name="automation_get", title="One home automation", **read, properties={"id": _ID}, required=("id",),
             run=_reader(_get),
             description="One automation in full: the trigger, the conditions that must all hold, the actions, the "
                         "modes and the debounce in seconds. Times and days are in time_zone. Devices are node "
                         "numbers, and automations_list has their names. A phone is a reference that stands for it "
                         "until Hestia restarts. A field in read_only_fields cannot be changed here."),
        tool(name="automation_update", title="Change a home automation",
             scope=mcp_oauth.SCOPE_AUTOMATIONS_WRITE, permission=CONFIGURE,
             properties={"id": _ID, "patch": _patch_schema(), "expected_version": _VERSION},
             required=("id", "patch", "expected_version"), annotations=_EDIT_ANNOTATIONS, run=_update,
             description="Change an existing automation. It controls real blinds, heating, lights and switches, so use "
                         "this only for a change the user asked for, and tell them what changed. Read the automation "
                         "first and send its version as expected_version. Changing or switching on an automation "
                         "works only if every device it acts on has can_control in device_status; switching one off "
                         "does not check the devices or the alarm. A field in patch replaces the whole field: "
                         "for conditions and actions, send back everything that should stay. Saving does not run the "
                         "automation, but a trigger that already holds may start it soon after. previous has the "
                         "earlier values of the changed fields: send them as patch to undo the change."),
    )


class _Refused(Exception):
    """A refusal with its error code and, where it helps, the path of the field or missing OAuth scope."""

    def __init__(self, code, field=None, *, scope=None):
        super().__init__(code)
        self.code, self.field, self.scope = code, field, scope


@dataclass
class _Attempt:
    """What the audit row says about one edit. Text from the patch is in it only once it has become a saved rule."""

    target: "str | None" = None
    fields: tuple = ()
    before: "Rule | None" = None
    rule: "Rule | None" = None  # the new rule, once it passed every check


def _phone(mac) -> str:
    """What stands for a phone here, so that its address stays in Hestia. A restart gives it another one."""
    return "phone-" + hmac.new(_PHONE_KEY, mac.encode(), hashlib.sha256).hexdigest()[:12]


def _public(rule, phone=_phone) -> dict:
    """The rule as the tools have it, with ``phone(mac)`` for the address of a phone and no ``days`` for every day."""
    spec = rule.to_dict()
    trigger = {name: value for name, value in spec["trigger"].items() if value is not None}
    if "mac" in trigger:
        trigger["phone"] = phone(trigger.pop("mac"))
    return {**spec, "trigger": trigger}


def version(rule) -> str:
    """An opaque digest of the rule as the tools have it, so nobody can find out the address of a phone from it either."""
    return spec_version(_public(rule))


def _shown(value):
    """``value`` as results show it: sanitised, and as text if it is a number that not every JSON reader keeps.

    A field that differs from what is shown can be read here, but not replaced."""
    from .mcp_tools import sanitize

    if isinstance(value, dict):
        return {_shown(name): _shown(item) for name, item in value.items()}
    if isinstance(value, list):
        return [_shown(item) for item in value]
    if isinstance(value, str):
        return sanitize(value.encode("utf-8", "replace").decode())
    if isinstance(value, (int, float)) and not abs(value) <= _MAX_SAFE_INTEGER:  # NaN too
        return str(value)
    return value


def _normal(value):
    """``value`` as assistants mean it: 5.0 is the integer 5, and a null in an object is a key left out."""
    from .mcp_tools import _integer

    if isinstance(value, dict):
        return {name: _normal(item) for name, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_normal(item) for item in value]
    return _integer(value)


def _canonical(value) -> str:
    return json.dumps(_normal(value), sort_keys=True)


def _size(spec) -> int:
    return len(json.dumps(spec, ensure_ascii=False).encode())


def _read_only(stored) -> list:
    """The fields that cannot be replaced here. Hestia cannot check what a raw frame or an infrared signal does, so no
    assistant decides when a rule with one runs: it can only switch such a rule on or off."""
    if any(action["op"] not in _DEVICE_OPS for action in stored["actions"]):
        return [name for name in FIELDS if name != "enabled"]
    return [name for name in FIELDS if _shown(stored[name]) != stored[name]]


def _details(rule) -> dict:
    return {"automation": _shown(_public(rule)), "version": version(rule),
            "read_only_fields": _read_only(rule.to_dict())}


def _addressable(rule) -> bool:
    """Whether results show the rule's id exactly. No call can name another one."""
    return _shown(rule.id) == rule.id


def _find(rules, rule_id) -> Rule:
    rule = rules.get(rule_id)
    if rule is None:
        raise _Refused("not_found")
    return rule


def time_zone() -> str:
    """The name of the zone whose clock time triggers follow: this process's local time.

    A container often has the zone's data (a mounted ``/etc/localtime``) but not its name. So a likely name counts
    only if its offsets match local time through the coming year. If none does, this is the offset of today."""
    now = time.time()
    moments = [now + week * 7 * 86400 for week in range(53)]
    offsets = [time.localtime(moment).tm_gmtoff for moment in moments]
    linked = os.path.realpath("/etc/localtime").partition("/zoneinfo/")[2]
    for name in (os.environ.get("TZ", ""), linked, configured_zone().key, "UTC"):
        try:
            zone = ZoneInfo(name)
        except (KeyError, ValueError):  # not the name of a zone
            continue
        if [datetime.fromtimestamp(moment, zone).utcoffset().total_seconds() for moment in moments] == offsets:
            return name
    return datetime.fromtimestamp(now).astimezone().strftime("UTC%:z")


def _device(node, entry, *, multi_channel: bool = False) -> dict:
    labels = {"name": entry.get("name"), "room": entry.get("room"), "type": entry.get("type"),
              "multi_channel": True if multi_channel else None, "channels": entry.get("endpoint_names")}
    return {"node": int(node), **{name: _shown(value) for name, value in labels.items() if value}}


def _list(rt, *, can_household: bool = True) -> dict:
    from .proxy import _known_endpoints, _merged_discovery

    rules, listed, reg = _store(rt).rules, [], rt.registry.nodes
    visible = [rule for rule in rules.values() if can_household or not rule_uses_household(rule)]
    for rule in filter(_addressable, visible):
        listed.append({"id": rule.id, "enabled": rule.enabled, "trigger": _shown(_public(rule)["trigger"]),
                       "version": version(rule)})
    return {"automations": listed, "not_listed": len(visible) - len(listed),
            "devices": [_device(node, entry, multi_channel=bool(_known_endpoints(rt, int(node), reg.get(node, {}))))
                        for node, entry in _merged_discovery(rt).items()]}


def _get(rt, rule_id, *, can_household: bool = True) -> dict:
    rule = _find(_store(rt).rules, rule_id)
    if not can_household and rule_uses_household(rule):
        raise _Refused("not_found")
    return {**_details(rule), "time_zone": time_zone()}


def _whole_switch_known(entry: dict, *, switch_reported: bool = False, single_channel: bool = False) -> bool:
    """Whether ``entry`` has reported a whole-device state, plug meter reading, or admin single-channel mark."""
    if single_channel or (switch_reported and entry["switch"] is not None) or entry["level"] is not None:
        return True
    return entry["type"] == "plug" and (entry.get("power_w") is not None or entry.get("energy_kwh") is not None)


class _Known:
    """What a new trigger, condition or action may name: a device that ``/api/discovery`` lists (seen on the gateway or
    kept in the registry, and not marked inactive), a channel seen or named on it, or a phone some rule already uses."""

    def __init__(self, rt, rules):
        from .proxy import _merged_discovery

        self._rt, self._devices = rt, _merged_discovery(rt)
        self._phones = {rule.trigger["mac"] for rule in rules.values() if rule.trigger["type"] == "presence"}

    def _channels(self, node) -> set:
        from .proxy import _known_endpoints

        return _known_endpoints(self._rt, node, self._rt.registry.nodes.get(str(node), {}))

    def _device(self, node, endpoint) -> bool:
        if str(node) not in self._devices:
            return False
        return endpoint is None or endpoint in self._channels(node)

    def check(self, part, path) -> None:
        nodes = [node for node, _value in part["channels"]] if "channels" in part else [part.get("node")]
        if not all(node is None or self._device(node, part.get("endpoint")) for node in nodes):
            raise _Refused("unknown_device", path)
        op = part.get("op")
        if op in ("cover", "level", "lights", "switch") and part.get("endpoint") is None:
            if any(self._channels(node) for node in nodes):
                raise _Refused("invalid_arguments", path)
            from .registry import channel_mode
            if any(not _whole_switch_known(
                    self._devices[str(node)],
                    switch_reported=node in self._rt.state.reported_switches,
                    single_channel=channel_mode(self._rt.registry, node) == "one")
                   and not (op == "cover" and self._devices[str(node)]["type"] == "blind")
                   for node in nodes):
                raise _Refused("invalid_arguments", path)

    def addressed(self, trigger):
        """A trigger from a patch, with the address of the phone it names."""
        if not isinstance(trigger, dict) or trigger.get("type") != "presence":
            return trigger  # if it names one anyway, that is a field which its type does not have
        if "mac" in trigger or not isinstance(trigger.get("phone"), str):
            raise _Refused("invalid_arguments", "trigger.phone")
        for mac in self._phones:
            if _phone(mac) == trigger["phone"]:
                return {**{name: value for name, value in trigger.items() if name != "phone"}, "mac": mac}
        raise _Refused("unknown_device", "trigger")


def _check_test(asked, part, path) -> None:
    """Check a new trigger or condition, ``asked`` in the patch and ``part`` as the rule engine reads it."""
    ignored = set(asked) - set(part)
    if asked.get("type") == "state":
        ignored.discard("type")  # a condition's default kind, which is stored without one
    if ignored:
        raise _Refused("invalid_arguments", path)
    if "field" in part:
        value, reported = part["value"], _REPORTED.get(part["field"])
        fits = (type(value) in (int, float) if reported is None
                else part["op"] in ("eq", "ne") and type(value) is type(reported[0]) and value in reported)
        if not fits:
            raise _Refused("invalid_arguments", path + ".value")


def _between(value, top) -> bool:
    return type(value) is int and 0 <= value <= top


def _check_action(action, path) -> None:
    """Check a new action, by the rules of ``/api/control`` for the ops that has."""
    from .web import _validate_control_payload

    if action["op"] not in _DEVICE_OPS:
        raise _Refused("action_not_allowed", path)
    if action["op"] == "lights":
        channels = action.get("channels")
        valid = (set(action) == {"op", "channels"} and isinstance(channels, list) and 0 < len(channels) <= 255
                 and all(isinstance(pair, list) and len(pair) == 2 and _between(pair[0], 255) and _between(pair[1], 99)
                         for pair in channels))
    else:
        valid = _validate_control_payload(action) is None
    if not valid:
        raise _Refused("invalid_arguments", path)


def _new_rule(known, stored, patch) -> "tuple[dict, Rule]":
    """The merged specification, and the rule that :meth:`Rule.from_dict` makes of it."""
    from .web import MAX_RULE_BODY

    try:
        if _size({**stored, **patch}) > MAX_RULE_BODY >= _size(stored):
            raise ValueError("too large for the web to save again")
        spec = {**stored, **{name: _normal(value) for name, value in patch.items()}}
        if "trigger" in patch:
            spec["trigger"] = known.addressed(spec["trigger"])
        rule = Rule.from_dict(spec, allow_legacy_ir_controls=True)
        for name in ("conditions", "actions"):
            if name in patch and len(getattr(rule, name)) > MAX_PARTS:
                raise ValueError(f"{name}: more than an assistant may set")
        return spec, rule
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        path = _PATH.match(str(exc))
        raise _Refused("invalid_arguments", path[1] if path else None) from None


def _settled(known, name, asked, parts, stored) -> list:
    """``parts`` of the new rule, each either already in the stored rule, and then exactly as it is there, or checked.
    A stored part counts once, so that a second copy of it is new."""
    left = defaultdict(list)
    for part in stored:
        left[_canonical(part)].append(part)
    settled = []
    for index, part in enumerate(parts):
        same = left[_canonical(part)]
        if not same:
            path = name if name == "trigger" else f"{name}[{index}]"
            if name == "actions":
                _check_action(part, path)
            else:
                _check_test(asked[index], part, path)
            known.check(part, path)
        settled.append(same.pop(0) if same else part)
    return settled


def _merge(known, rule, patch) -> "tuple[Rule, list]":
    """``rule`` with ``patch`` applied, and the names of the fields that differ."""
    stored = rule.to_dict()
    for name in _read_only(stored):
        if name in patch:
            raise _Refused("field_not_editable", name)
    spec, merged = _new_rule(known, stored, patch)
    if "trigger" in patch:
        merged.trigger, = _settled(known, "trigger", [spec["trigger"]], [merged.trigger], [stored["trigger"]])
    if "conditions" in patch:
        merged.conditions = _settled(known, "conditions", spec["conditions"], merged.conditions, stored["conditions"])
    if "actions" in patch:
        merged.actions = _settled(known, "actions", spec["actions"], merged.actions, stored["actions"])
    changed = [name for name in FIELDS if _canonical(getattr(merged, name)) != _canonical(stored[name])]
    for name in changed:
        if _shown(getattr(merged, name)) != getattr(merged, name):
            raise _Refused("invalid_arguments", name)  # it could not be read back exactly, or changed here again
    return merged, changed


def _authorize(access, permission, scope) -> bool:
    """The live checks, in one snapshot: the token, its grant, the client and the user, then the permission.
    Returns whether this connection may also see whole-household presence (``alarm.view`` + ``hestia.home.read``)."""
    with store_sql.authorization_snapshot() as session:
        return _verify(session, access, permission, scope)


def _verify(session, access, permission, scope, *, require_household: bool = False) -> bool:
    from . import mcp_tools

    credential = mcp_tools._credential(access, scope)
    ingress_credential.verify_ingress_credential(session, credential)
    granted = mcp_tools.permissions_in(session, access.username) & credential.mcp_ceiling
    if permission not in granted:
        raise BudgetAccessDenied(403)
    can_household = ALARM_VIEW in granted
    if require_household and not can_household:
        raise BudgetAccessDenied(403)
    return can_household


def _require_current_accounts() -> None:
    """Refuse with JSON persistence: there the web takes accounts and roles from ``users.json``, so the ones in the
    database, which this connector checks, may be out of date."""
    if os.environ.get("HESTIA_PERSIST", "json").lower() != "sqlite":
        raise _Refused("unavailable")


def _store(rt):
    """The live rules."""
    _require_current_accounts()
    engine = getattr(rt, "engine", None)
    if engine is None:
        raise _Refused("unavailable")
    return engine.store


async def _answer(access, tool, work) -> dict:
    """Check the scope, then return what ``work`` returns, or the error code of whatever it raises."""
    from . import mcp_tools

    if tool.scope not in access.scopes:
        return mcp_tools.error_result("insufficient_scope", scope=tool.scope)
    try:
        return await work()
    except _Refused as exc:
        return mcp_tools.error_result(exc.code, scope=exc.scope, field=exc.field)
    except Exception as exc:
        return mcp_tools.error_result(mcp_tools._failure_code(exc))


def _reader(payload):
    """The ``run`` of a tool that answers with ``payload(rt, *arguments)``."""
    async def run(access, tool, args, rt) -> dict:
        from . import mcp_tools

        async def work():
            arguments = mcp_tools.arguments(tool, args)
            if arguments is None:
                raise _Refused("invalid_arguments")
            can_household = await asyncio.to_thread(_authorize, access, tool.permission, tool.scope)
            return mcp_tools.success_result(
                payload(rt, *(value for _name, value in arguments), can_household=can_household)
            )

        return await _answer(access, tool, work)

    return run


def _edit(args, attempt) -> dict:
    """The arguments of an edit, checked for their form. ``attempt`` learns which fields it is about."""
    from .mcp_tools import _valid

    args = args if isinstance(args, dict) else {}
    patch = args.get("patch")
    if not isinstance(patch, dict) or not patch or not set(patch) <= set(FIELDS):
        raise _Refused("invalid_arguments", "patch")
    attempt.fields = tuple(name for name in FIELDS if name in patch)
    if (set(args) != {"id", "patch", "expected_version"} or not _valid(_ID, args["id"])
            or not _valid(_VERSION, args["expected_version"])):
        raise _Refused("invalid_arguments")
    return args


def _switching_off(patch, merged, changed) -> bool:
    return "enabled" in patch and not merged.enabled and set(changed) <= {"enabled"}


def _action_targets(action) -> "list | None":
    """The targets in :func:`hestia.proxy.assistant_targets` that ``action`` controls, or ``None`` when ``action``
    cannot be pinned to them (a raw frame, another infrared remote, or a malformed stored action)."""
    from . import proxy

    op = action.get("op")
    if op == "lights":
        channels = action.get("channels")
        if not isinstance(channels, list) or not channels:
            return None
        targets = [pair[0] for pair in channels
                   if isinstance(pair, (list, tuple)) and len(pair) == 2 and _between(pair[0], 255)]
        return targets if len(targets) == len(channels) else None
    if op in _DEVICE_OPS:
        node = action.get("node")
        return [node] if _between(node, 255) else None
    if op == "ir" and proxy.KLIMA and proxy._is_klima_ir_file(action.get("file"), proxy.KLIMA.get("file")):
        return [KLIMA_KEY]
    return None


def _allowed_targets(rt) -> dict:
    from . import proxy

    try:
        return proxy.assistant_targets(rt)
    except Exception as exc:
        _log.warning("automation_update could not read assistant targets (%s)", type(exc).__name__)
        raise _Refused("unavailable") from None


def _checked_action_targets(rt, actions) -> list:
    """Every action must act only on devices that an administrator allowed for assistants. Returns the node targets
    still to ask the alarm about, each with the first action path that named it."""
    allowed = _allowed_targets(rt)
    nodes, seen = [], set()
    for index, action in enumerate(actions):
        path = f"actions[{index}]"
        targets = _action_targets(action)
        if targets is None or not all(allowed.get(target) is True for target in targets):
            raise _Refused("device_not_allowed", path)
        for target in targets:
            if target != KLIMA_KEY and target not in seen:
                seen.add(target)
                nodes.append((target, path))
    return nodes


async def _verify_alarm_allows(rt, nodes) -> None:
    from . import proxy

    if not nodes:
        return
    engine = getattr(rt, "alarm_engine", None)
    if engine is None or not getattr(engine, "_recovered", True):
        raise _Refused("unavailable")
    for node, path in nodes:
        objection = await proxy._alarm_objection(rt, node)
        if objection is not None:
            raise _Refused("device_not_allowed" if objection == proxy.ALARM_SENSOR_IN_USE else "unavailable",
                           path if objection == proxy.ALARM_SENSOR_IN_USE else None)


async def _save(access, args, rt, attempt) -> dict:
    from .mcp_tools import success_result
    from .proxy import _commit_automation

    args = _edit(args, attempt)
    store = _store(rt)
    if rt.audit_engine is None:
        raise _Refused("unavailable")  # no change while there is nowhere to record it
    result = merged = rule = None
    changed = []

    async def guard():
        nonlocal changed, merged, rule
        can_household = await asyncio.to_thread(_authorize, access, CONFIGURE, mcp_oauth.SCOPE_AUTOMATIONS_WRITE)
        rule = _find(store.rules, args["id"])
        if not can_household and rule_uses_household(rule):
            raise _Refused("not_found")
        attempt.target = rule.id[:_AUDIT_TARGET_MAX]
        if version(rule) != args["expected_version"]:
            raise _Refused("version_conflict")
        merged, changed = _merge(_Known(rt, store.rules), rule, args["patch"])
        touches_household = rule_uses_household(rule) or rule_uses_household(merged)
        if touches_household and not can_household:
            if mcp_oauth.SCOPE_HOME not in access.scopes:
                raise _Refused("insufficient_scope", scope=mcp_oauth.SCOPE_HOME)
            raise BudgetAccessDenied(403)
        if not _switching_off(args["patch"], merged, changed):
            await _verify_alarm_allows(rt, _checked_action_targets(rt, merged.actions))
            # again: the access may have ended while the alarm was asked
            can_household = await asyncio.to_thread(_authorize, access, CONFIGURE, mcp_oauth.SCOPE_AUTOMATIONS_WRITE)
            if touches_household and not can_household:
                raise BudgetAccessDenied(403)

    def change(rules):
        nonlocal result
        if not _switching_off(args["patch"], merged, changed):
            _checked_action_targets(rt, merged.actions)
        earlier = _shown(_public(rule))
        result = success_result({**_details(merged if changed else rule), "changed": changed,
                                 "previous": {name: earlier[name] for name in changed}})
        if result["isError"]:
            raise _Refused("too_large")  # before the save, not in place of its result
        attempt.fields = tuple(changed)
        if not changed:
            return None
        if CHANGES.take((access.grant_id,), CHANGE_LIMIT, _CHANGE_WINDOW, time.time()) is not None:
            raise _Refused("too_many_changes")
        attempt.before = rule
        rules[rule.id] = attempt.rule = merged
        return rule.id

    def check(session):  # the access may end while the save waits for the database
        authz.require_supported_policy_phase(session)
        _verify(
            session, access, CONFIGURE, mcp_oauth.SCOPE_AUTOMATIONS_WRITE,
            require_household=rule_uses_household(rule) or rule_uses_household(merged),
        )

    try:
        await _commit_automation(rt, change, guard=guard, check=check)
    except OSError as exc:
        if isinstance(exc.__cause__, BudgetAccessDenied):
            raise exc.__cause__ from None
        _log.warning("automation_update could not save (%s)", type(exc.__cause__ or exc).__name__)
        raise _Refused("save_failed") from None
    return result


def _values(attempt) -> str:
    """The old and the new values of a saved change, so that a person can see what it was and put it back.

    The history outlives the rule, and other people may read it: a phone is only the end of its address there."""
    before, after = (_shown(_public(rule, phone=lambda mac: "…" + mac[-5:])) for rule in (attempt.before, attempt.rule))

    def text(value):
        full = json.dumps(_normal(value), ensure_ascii=False)
        return full if len(full) <= _AUDIT_VALUE_MAX else full[:_AUDIT_VALUE_MAX] + "…"

    return "".join(f"; {name}: {text(before[name])} → {text(after[name])}" for name in attempt.fields)


def without_values(event) -> dict:
    """An audit row as somebody who does not manage the household's accounts sees it."""
    if event["action"] != "automation_set" or event["detail"] is None:
        return event
    return {**event, "detail": event["detail"].partition("; ")[0]}


async def _update(access, tool, args, rt) -> dict:
    """The ``run`` of ``automation_update``. Every attempt leaves an audit row with the assistant's client as the actor.

    A saved change is an ``automation_set`` in the household's history, as from the web, and :data:`CHANGE_LIMIT` of
    them fit into an hour. Any other attempt goes to the connector's own rows, which are capped apart. So the calls of a
    looping assistant cannot push that history out."""
    from .mcp_api import _client_actor
    from .proxy import _audit

    attempt, result = _Attempt(), None
    try:
        result = await _answer(access, tool, lambda: _save(access, args, rt, attempt))
        return result
    finally:  # a cancelled call too: its rule may be saved
        saved = attempt.rule is not None and rt.engine.store.rules.get(attempt.rule.id) is attempt.rule
        if saved:
            outcome = "ok"
        elif result is None:
            outcome = "cancelled"
        else:
            outcome = result["structuredContent"]["error"]["code"] if result["isError"] else "unchanged"
        touches_household = (
            rule_uses_household(attempt.before)
            or rule_uses_household(attempt.rule)
            or (isinstance(args, dict) and spec_uses_household(args.get("patch")))
        )
        detail = (
            f"tool={tool.name}"
            + (" household=1" if touches_household else "")
            + (" fields=" + ",".join(attempt.fields) if attempt.fields else "")
        )
        row = _audit(rt, _client_actor(access.client_id), "automation_set" if saved else store_sql.AUDIT_TOOL_CALL,
                     target=attempt.target, detail=detail + (_values(attempt) if saved else ""), result=outcome)
        if row is not None:
            await asyncio.wait({row})
