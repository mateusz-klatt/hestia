"""Per-install device registry: the user-owned map of node → {type, name, room}.

Persisted as a flat JSON file (zero-dep, human-readable, easy to back up). The
`Classifier` may fill in / refresh the inferred type, power class and last-seen,
but **never overwrites a type the user has confirmed**. Naming or assigning a room
does NOT freeze the type — so a node you label before it is classified can still be
typed automatically later. Home Assistant is a downstream client of this file,
never the source of truth (the registry must survive HA being offline).

Node ids are normalised to decimal-string keys (`_key`), accepting int, `"5"` or
`"0x05"` so a caller/UI can't split one device across several entries.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path

log = logging.getLogger("hestia.registry")


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _key(node) -> str:
    """Canonical decimal-string key for a node id (int, '5' or '0x05' → '5')."""
    return str(int(node, 0) if isinstance(node, str) else int(node))


KLIMA_KEY = "klima"   # the registry entry of the air conditioning: an IR remote, so it has no node id


def is_inactive(registry, key, *, include_pending: bool = False) -> bool:
    """Whether an admin marked the device (a node id, or :data:`KLIMA_KEY`) as inactive: hidden from the
    clients, and not controllable. Pass ``include_pending=True`` to also see a mark whose persistence is
    still in flight."""
    key = str(key)
    nodes = getattr(registry, "nodes", None) or {}
    if nodes.get(key, {}).get("inactive") is True:
        return True
    return include_pending and key in (getattr(registry, "_pending_inactive", None) or ())


# What an admin may allow an assistant to control. A sensor or a device of unknown type can't be marked.
ASSISTANT_TYPES = frozenset({"light", "blind", "thermostat", "plug"})


def _set_type(entry, dtype) -> None:
    """A type that assistants may not control also takes the mark away: the list of devices would no longer show it."""
    entry["type"] = dtype
    if dtype not in ASSISTANT_TYPES:
        entry.pop("assistant", None)


def with_marked_channels(entry: dict, known: set) -> set:
    """The ``known`` channels of a device and those that its marks add. An administrator's 2-channel switch always has
    both: the echo of a command makes only its own channel known, and the other one must not disappear because of that.
    Without that, ``multi_channel`` only says that the device is addressed by channel. It stands for both as long as
    none is known, and then never adds one that nobody has heard of or set up."""
    both = entry.get("channels") == 2 or (not known and entry.get("multi_channel") is True)
    return known | {1, 2} if both else known


def assistant_allowed(registry, key) -> bool:
    """Whether an admin allowed assistants to control the device (a node id, or :data:`KLIMA_KEY`). The mark alone:
    whether the device may be controlled right now is for :func:`hestia.proxy.assistant_targets`."""
    return registry.nodes.get(str(key), {}).get("assistant") is True


def is_multi_channel(registry, key) -> bool:
    """Whether the device node is stored in the registry as having multiple channels."""
    if key == KLIMA_KEY:
        return False
    nodes = getattr(registry, "nodes", None) or {}
    return nodes.get(_key(key), {}).get("multi_channel") is True


def channel_mode(registry, key) -> str:
    """Stored channel count of a switch-capable node: ``"two"``, ``"one"``, or ``"unknown"``."""
    if key == KLIMA_KEY:
        return "unknown"
    entry = (getattr(registry, "nodes", None) or {}).get(_key(key), {})
    if entry.get("multi_channel") is True:
        return "two"
    if entry.get("channels") == 1:
        return "one"
    return "unknown"


def _by_channel(channels) -> "tuple[dict, list]":
    """The values of ``channels`` under the plain number of their channel (``"1"``, also if it is stored as ``"+1"``),
    and the values whose channel can't be read. If two keys are the same channel, a value that is set wins over an
    empty one, so an exclusion stays one."""
    if not isinstance(channels, dict):
        return {}, [channels] if channels else []
    known, lost = {}, []
    for key, value in channels.items():
        try:
            channel = str(int(key))
        except ValueError:
            lost.append(value)
        else:
            known[channel] = channels.get(channel) or known.get(channel) or value
    return known, lost


def _usable_entry(key, stored: dict) -> dict:
    """``stored`` without the channels that can't be read. That must not let a command reach more than before: the
    device counts as a switch with channels, and if such a channel was excluded from the whole-home scenes, the whole
    device is. An administrator can undo both on the page."""
    entry = dict(stored)
    for field in [name for name in ("endpoint_names", "endpoint_exclude") if name in entry]:
        entry[field], lost = _by_channel(entry[field])
        if lost:
            log.warning("ignoring %s without a channel number in registry entry %r", field, key)
            entry["multi_channel"] = True
            entry.pop("channels", None)
        if field == "endpoint_exclude" and any(lost):
            log.warning("excluding the whole device %r from the whole-home scenes, not only one channel", key)
            entry["exclude_from_all"] = True
    return entry


def _stored_key(key: str) -> str:
    """The key under which everything looks for a stored entry: ``"5"`` also for ``"05"`` or ``"0x05"``."""
    for base in (10, 0):
        try:
            return str(int(key, base))
        except ValueError:
            continue
    return key    # not a node, such as KLIMA_KEY


def _with_marks_of(entry: dict, other: dict) -> dict:
    """``entry`` with what keeps a command away in ``other``, a second entry of the same device."""
    marks = {mark: True for mark in ("inactive", "exclude_from_all", "multi_channel") if other.get(mark)}
    excluded = {channel: True for channel, out in other.get("endpoint_exclude", {}).items() if out}
    if excluded:
        marks["endpoint_exclude"] = entry.get("endpoint_exclude", {}) | excluded
    return entry | marks


def usable_nodes(nodes) -> dict:
    """The stored entries under their plain keys and without their damaged parts, each of them logged. One of those
    would stop the start, or take all devices off the list, or no command would see the marks of the entry."""
    if not isinstance(nodes, dict):
        log.warning("the nodes of the registry are not an object — starting empty")
        return {}
    usable = {}
    for key in sorted(nodes, key=lambda key: _stored_key(key) != key):    # the plain key first: its entry counts
        if not isinstance(nodes[key], dict):
            log.warning("ignoring registry entry %r: not an object", key)
            continue
        entry, node = _usable_entry(key, nodes[key]), _stored_key(key)
        if node != key:
            log.warning("registry entry %r belongs to device %s", key, node)
        usable[node] = _with_marks_of(usable[node], entry) if node in usable else entry
    return usable


def _user_edit_is_noop(*, name, room, dtype, exclude_from_all, ep) -> bool:
    """True when :meth:`Registry.set_user` has nothing to write: an ``ep`` edit
    carrying neither a ``name`` nor a flag, or a node edit with every field ``None``.
    Such calls must not create a stub entry or dirty the file."""
    if ep is not None:
        return name is None and exclude_from_all is None
    return name is None and room is None and dtype is None and exclude_from_all is None


class Registry:
    SCHEMA = 2
    MODES = ("proxy", "standalone")          # persisted runtime mode (Phase-3 graduation target)

    def __init__(self, path, nodes=None, mode="proxy", *, writer=None, damaged=False):
        self.path = Path(path)
        self.nodes = nodes if nodes is not None else {}
        self.mode = mode if mode in self.MODES else "proxy"   # coerce anything unknown → proxy
        self.dirty = False                          # set on any write, cleared on save
        self._pending_inactive: frozenset[str] = frozenset()
        # Optional persistence backend: callable(payload_bytes) -> None. Default (None) writes the
        # atomic JSON file below; the SQLite cutover (#57 P3) injects a DB writer that consumes the
        # SAME serialized payload, so all the cancel-safe machinery (_write_and_settle) is reused.
        self._writer = writer
        self.damaged = damaged    # a part of the file couldn't be read, so the next save keeps a copy of it

    @classmethod
    def load(cls, path) -> "Registry":
        p = Path(path)
        if not p.exists():
            return cls(path)
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:  # not %r: for text that isn't UTF-8 that is the whole file
            log.warning("registry %s unreadable (%s) — starting empty", p, exc)
            return cls(path, damaged=True)
        if not isinstance(data, dict):
            log.warning("registry %s: top level is not an object — starting empty", p)
            return cls(path, damaged=True)
        stored = data.get("nodes", {})
        nodes = usable_nodes(stored)
        # schema-1 files lack mode → proxy
        return cls(path, nodes, data.get("mode", "proxy"), damaged=nodes != stored)

    def payload_for_mode(self, mode) -> bytes:
        """Serialize the registry AS IF its mode were ``mode``, WITHOUT mutating ``self`` — this lets
        graduation write the new mode to disk and flip the in-memory mode ONLY after the write is durable,
        so a failed/cancelled write can never leave a falsely-graduated in-memory state."""
        if mode not in self.MODES:
            raise ValueError(f"mode must be one of {list(self.MODES)}, got {mode!r}")
        snap = self.snapshot()
        snap["mode"] = mode
        return json.dumps(snap, indent=2, ensure_ascii=False).encode("utf-8")

    def payload_for_inactive(self, key) -> bytes:
        """Serialize the registry AS IF ``key`` were marked inactive, WITHOUT mutating ``self``."""
        key = str(key)
        snap = self.snapshot()
        nodes = dict(snap["nodes"])
        entry = dict(nodes[key]) if key in nodes else ({} if key == KLIMA_KEY else {"first_seen": _now()})
        entry["inactive"] = True
        nodes[key] = entry
        snap["nodes"] = nodes
        return json.dumps(snap, indent=2, ensure_ascii=False).encode("utf-8")

    def set_pending_inactive(self, key, pending: bool) -> None:
        """Track an in-flight inactive mark so alarm settings validation rejects it without affecting
        committed readers (such as fresh alarm default sensor seeding)."""
        key = str(key)
        if pending:
            self._pending_inactive = self._pending_inactive | {key}
        else:
            self._pending_inactive = self._pending_inactive - {key}

    def serialize(self) -> bytes:
        """Build the JSON payload synchronously — cheap and atomic in the caller's
        thread (no `await`), so concurrent `observe()` cannot race a save."""
        return self.payload_for_mode(self.mode)

    def write_payload(self, payload: bytes) -> None:
        """Persist the serialized payload off the event loop. A backend ``writer`` (the SQLite
        cutover) takes precedence; otherwise an atomic JSON file write (temp + fsync + os.replace).
        Both are pure blocking I/O and raise ``OSError`` on failure (the DB writer wraps DB errors
        as ``OSError``), so the cancel-safe ``_write_and_settle`` handling is identical either way."""
        if self._writer is not None:
            self._writer(payload)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.damaged and self.path.exists():    # without the copy nobody could repair it, so no copy, no save
            self._write_beside(self.path.read_bytes(), prefix=f"{self.path.name}.damaged-")
        self.damaged = False
        tmp = self._write_beside(payload, suffix=".tmp")
        try:
            os.replace(tmp, self.path)
        except OSError:
            Path(tmp).unlink(missing_ok=True)
            raise

    def _write_beside(self, content: bytes, **name) -> str:
        """Write ``content`` to disk next to the registry, in a file with a new name. It is gone again if that fails."""
        fd, path = tempfile.mkstemp(dir=str(self.path.parent), **name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            Path(path).unlink(missing_ok=True)
            raise
        return path

    def save(self) -> None:
        """Atomically persist the registry: serialise, write a temp file,
        fsync, ``os.replace``. Single-call entry point for sync callers
        (`set_user`, tests); the autosave loop instead snapshots inside the
        event loop and offloads only the I/O to keep the loop responsive."""
        self.write_payload(self.serialize())
        self.dirty = False

    def set_mode(self, mode) -> None:
        """Set the persisted runtime mode (Phase-3 graduation). Dirties the registry so the next
        save (explicit `_persist` or the autosave loop) flushes it. Rejects an unknown mode."""
        if mode not in self.MODES:
            raise ValueError(f"mode must be one of {list(self.MODES)}, got {mode!r}")
        self.mode = mode
        self.dirty = True

    def observe(self, node, dtype, confidence, power=None, battery=None) -> bool:
        """Update one node from auto-discovery. A user-confirmed *type* is kept; a
        classifier verdict of ``"unknown"`` never overwrites a real prior type
        (so a fresh-start classifier doesn't trash an inference from the previous
        session). Only sets `dirty` when a meaningful field actually changes —
        `last_seen` updates in memory but doesn't trigger persistence on its own.
        Returns True iff a dirty-worthy field (type / power / battery / new node)
        changed — the proxy uses this to decide between a full `discovery_changed`
        refetch and a cheap state delta."""
        entry = self.nodes.setdefault(_key(node), {"first_seen": _now()})
        entry["last_seen"] = _now()
        changed = False
        if power is not None and entry.get("power") != power:
            entry["power"] = power
            self.dirty = True
            changed = True
        if battery is not None and entry.get("battery") != battery:
            entry["battery"] = battery                # last-known % survives a restart
            self.dirty = True
            changed = True
        if not entry.get("type_confirmed"):
            prior_type = entry.get("type")
            if dtype != "unknown" or prior_type in (None, "unknown"):
                if entry.get("type") != dtype or entry.get("confidence") != confidence:
                    _set_type(entry, dtype)
                    entry["confidence"] = confidence
                    self.dirty = True
                    changed = True
        return changed

    def set_user(self, node, *, name=None, room=None, dtype=None, ep=None,
                 exclude_from_all=None) -> None:
        """Apply a user edit. Confirming a *type* freezes it against auto-discovery;
        a name or room does not (a named-but-unclassified node can still be typed).
        When ``ep`` is given, a ``name`` labels that endpoint of a multi-gang switch
        (stored under ``endpoint_names[str(ep)]``) and ``exclude_from_all`` opts that
        single GANG out of the house-wide scene sweeps (``endpoint_exclude[str(ep)]``,
        mirroring ``endpoint_names``). Without ``ep``, ``exclude_from_all`` is the
        node-level opt-out. ``False`` re-includes; ``None`` leaves it unchanged.

        A call with nothing to write (an ``ep`` with no ``name`` and no flag, or all
        fields ``None``) is a no-op — it neither creates a stub entry nor dirties the file."""
        if _user_edit_is_noop(name=name, room=room, dtype=dtype,
                              exclude_from_all=exclude_from_all, ep=ep):
            return
        entry = self.nodes.setdefault(_key(node), {"first_seen": _now()})
        if ep is not None:
            if name is not None:
                entry.setdefault("endpoint_names", {})[str(ep)] = name
            if int(ep) >= 1:
                entry["multi_channel"] = True
                if entry.get("channels") == 1:
                    entry.pop("channels", None)
        elif name is not None:
            entry["name"] = name
        if room is not None:
            entry["room"] = room
        if dtype is not None:
            _set_type(entry, dtype)
            entry["confidence"] = "confirmed"
            entry["type_confirmed"] = True
        if exclude_from_all is not None:
            if ep is not None:                        # per-gang scene-sweep opt-out (bool)
                entry.setdefault("endpoint_exclude", {})[str(ep)] = exclude_from_all
            else:
                entry["exclude_from_all"] = exclude_from_all   # node-level scene-sweep opt-out (bool)
        self.dirty = True

    def set_inactive(self, key, inactive: bool) -> None:
        """Mark a device (a node id, or :data:`KLIMA_KEY`) as inactive or active. Its other fields stay."""
        key = str(key)
        if inactive:
            entry = self.nodes.setdefault(key, {} if key == KLIMA_KEY else {"first_seen": _now()})
            entry["inactive"] = True
        elif key in self.nodes:
            self.nodes[key].pop("inactive", None)
            self._drop_empty_klima(key)
        self.dirty = True

    def set_assistant(self, key, allowed: bool) -> None:
        """Allow assistants to control a device (a node id, or :data:`KLIMA_KEY`), or not. Its other fields stay."""
        key = str(key)
        if allowed:
            entry = self.nodes.setdefault(key, {} if key == KLIMA_KEY else {"first_seen": _now()})
            entry["assistant"] = True
        elif key in self.nodes:
            self.nodes[key].pop("assistant", None)
            self._drop_empty_klima(key)
        self.dirty = True

    def set_multi_channel(self, node, multi_channel: bool, *, both: bool = False) -> bool:
        """Mark or unmark a device node as having multiple channels. ``both``: an administrator said that it is a
        2-channel switch. Returns True when the stored mark changed."""
        if node == KLIMA_KEY:
            raise ValueError("klima has no channels")
        key = _key(node)
        if multi_channel:
            entry = self.nodes.setdefault(key, {"first_seen": _now()})
            if (entry.get("multi_channel") is True and (not both or entry.get("channels") == 2)
                    and entry.get("channels") != 1):
                return False
            entry["multi_channel"] = True
            if both:
                entry["channels"] = 2
            elif entry.get("channels") == 1:
                entry.pop("channels", None)
        else:
            entry = self.nodes.get(key)
            if entry is None or ("multi_channel" not in entry and "channels" not in entry):
                return False
            entry.pop("multi_channel", None)
            entry.pop("channels", None)
        self.dirty = True
        return True

    def set_channel_mode(self, node, mode: str) -> bool:
        """Store an explicit channel count (``"one"``, ``"two"``, or ``"unknown"``). Returns True when changed."""
        if node == KLIMA_KEY:
            raise ValueError("klima has no channels")
        if mode == "two":
            return self.set_multi_channel(node, True, both=True)
        if mode == "unknown":
            return self.set_multi_channel(node, False)
        if mode != "one":
            raise ValueError(f"invalid channel mode: {mode!r}")
        entry = self.nodes.setdefault(_key(node), {"first_seen": _now()})
        if entry.get("multi_channel") is not True and entry.get("channels") == 1:
            return False
        entry.pop("multi_channel", None)
        entry["channels"] = 1
        self.dirty = True
        return True

    def _drop_empty_klima(self, key) -> None:
        if key == KLIMA_KEY and not self.nodes[key]:
            del self.nodes[key]

    def record_scene(self, node, scene_id, batch_hex) -> bool:
        """Persist the cloud's batch reaction to a function-button scene, keyed by
        ``(node, scene_id)`` (hex of the `[1e 32]` ``0x005a`` element block). Learned
        in proxy mode, replayed in standalone mode (``docs/PROTOCOL.md`` §5.7a). The
        scene id is fixed per device and a node is either a switch or a blind, so
        ``(node, scene_id)`` uniquely identifies the scene. Idempotent: returns True
        and sets ``dirty`` only when the stored batch actually changes."""
        scenes = self.nodes.setdefault(_key(node), {"first_seen": _now()}).setdefault("scenes", {})
        key = str(int(scene_id))
        if scenes.get(key) == batch_hex:
            return False
        scenes[key] = batch_hex
        self.dirty = True
        return True

    def scene_batch(self, node, scene_id) -> "str | None":
        """Return the learned ``0x005a`` hex for ``(node, scene_id)``, or None."""
        return self.nodes.get(_key(node), {}).get("scenes", {}).get(str(int(scene_id)))

    def snapshot(self) -> dict:
        """Schema-tagged copy for persistence. The node dict is a *shallow* copy:
        safe ONLY because `serialize()` runs synchronously in the event-loop
        thread — `json.dumps` finishes before any other coroutine can call
        `observe()`. If you ever call `snapshot()` from a worker thread, take a
        deep copy of the inner entries first."""
        return {"schema": self.SCHEMA, "mode": self.mode, "nodes": dict(self.nodes)}
