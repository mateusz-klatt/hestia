"""JSON → SQLite shadow import (Phase 2 of #57).

Mirrors the live JSON stores (registry, automations, users) into the SQLite DB as a
SHADOW: the JSON files stay the source of truth for every read/write; this only keeps a
DB copy in sync so Phase 3 can cut over to it. Replace-mirror semantics — upsert every
present row AND delete DB rows absent from the JSON — so the DB is an EXACT copy and the
import is idempotent (re-running on each boot can never let the shadow drift from JSON).

Losslessness: a registry node is stored as its exact entry dict serialised to JSON (so
unknown / future fields survive verbatim — a normalised table would drop them); an
automation rule as its canonical ``Rule.to_dict`` JSON (the form already written to
``automations.json``); a user as its scrypt hash string verbatim.

``shadow_import`` is best-effort: any failure is logged and swallowed so a DB problem can
never stop the JSON-backed house from booting (the live path stays on JSON in Phase 2).
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import time

from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker

from . import auth, authz
from .automations import AutomationStore, HOUSEHOLD_AUDIT_DETAIL, Rule, household_timing_hash
from .budget.i18n import preferred_languages
from .db import (AlarmPresence, AppMeta, Audit, AuthSessionRevocation, Automation, BudgetHouseholdMember,
                 BudgetReceiptDeviceToken, BudgetReceiptPairCode, NativeLoginCode, Node, PermissionGrant, User,
                 UserSetting, _is_sqlite_contention, db_path, init_db, make_engine, session_scope)
from .registry import Registry, usable_nodes

log = logging.getLogger("hestia.store_sql")

# RBAC roles (#73). Ranked low→high: the web authz middleware admits a request when the user's role
# rank ≥ the route's required floor. ``admin`` is the legacy/pre-roles role — accounts that predate
# roles (migration backfill + json→sqlite cutover imports) get it so the operator keeps full access;
# ``viewer`` is the least-privilege default a brand-new account gets unless the CLI sets one explicitly.
ROLE_RANK = {"viewer": 0, "operator": 1, "admin": 2}
LEGACY_ROLE = "admin"
DEFAULT_NEW_ROLE = "viewer"

# app_meta markers: set once at cutover so subsequent boots load from the DB instead of re-importing
# the (now-frozen) JSON. registry + automations cut over together (Phase 3); users separately (Phase 4).
_AUTHORITATIVE = "registry_authoritative"
_USERS_AUTHORITATIVE = "users_authoritative"
_SESSION_PHASE_KEY = "auth_session_phase"
SESSION_PHASE_LEGACY = "legacy"
SESSION_PHASE_V2 = "v2"
_SUPPORTED_SESSION_PHASES = frozenset({SESSION_PHASE_LEGACY, SESSION_PHASE_V2})
_LEGACY_VIEWER_GRANTS = frozenset({
    "ioc.view", "calendar.view", "system.audit.view",
})
_LEGACY_OPERATOR_GRANTS = _LEGACY_VIEWER_GRANTS | frozenset({
    "ioc.control", "calendar.edit", "presence.report",
})
_LEGACY_ADMIN_GRANTS = _LEGACY_OPERATOR_GRANTS | frozenset({
    "ioc.configure", "system.manage_users", "alarm.view", "alarm.control",
})
_LEGACY_SELF_BUDGET_GRANTS = frozenset({
    "budget.view",
    "budget.edit",
    "budget.receipts.add",
    "budget.receipts.view",
    "budget.receipts.edit",
    "budget.receipts.match",
})
_DEVICE_STATE_KEY = "device_state"
_HOUSEHOLD_LEVELS_KEY = "automation_household_levels"


class SessionPhaseUnsupported(RuntimeError):
    """Raised when SQLite holds an unsupported ``auth_session_phase`` value."""

    def __init__(self, phase: str) -> None:
        self.phase = phase
        super().__init__(f"unsupported auth session phase: {phase!r}")


@dataclass(frozen=True)
class AuthState:
    """Authorization bridge state for a single identity lookup."""

    backend: str
    session_phase: str
    policy_phase: str
    enabled: bool
    role: "str | None"
    generation: int
    revoked: bool = False


@dataclass(frozen=True)
class LoginSnapshot:
    """Pre-scrypt account snapshot consumed by ``finish_sqlite_login``."""

    username: str
    backend: str
    password_hash: "str | None"
    generation: int
    policy_phase: str
    session_phase: str
    db_path: "Path | None" = None


@dataclass(frozen=True)
class IssuedLogin:
    """Issued token envelope metadata produced by ``finish_sqlite_login``."""

    token: str
    session_phase: str
    generation: int
_ROOM_ICONS_KEY = "room_icons"
_STATS_TABLES = (
    ("app_meta", AppMeta),
    ("nodes", Node),
    ("automations", Automation),
    ("users", User),
    ("user_settings", UserSetting),
    ("audit", Audit),
)


def _dump(obj) -> str:
    """Deterministic JSON for a stored payload (sorted keys → stable, idempotent rows)."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False)


def _upsert(session: Session, model, pk_name: str, pk_value, values: dict) -> None:
    """Insert ``model(pk=pk_value, **values)`` or update the existing row's ``values``."""
    obj = session.get(model, pk_value)
    if obj is None:
        session.add(model(**{pk_name: pk_value, **values}))
    else:
        for field, value in values.items():
            setattr(obj, field, value)


def mirror_json_to_db(session: Session, *, registry: Registry, store: AutomationStore, users: dict) -> None:
    """Replace-mirror the JSON stores into the DB within ``session`` (caller commits).
    Never modifies ``users`` once ``users_authoritative`` is set, and validates bridge phases first."""
    auth_session_phase(session)
    authz.require_supported_policy_phase(session)
    _upsert(session, AppMeta, "key", "mode", {"value": registry.mode})

    node_keys = set(registry.nodes)
    for key, entry in registry.nodes.items():
        _upsert(session, Node, "key", key, {"entry_json": _dump(entry)})
    session.execute(delete(Node).where(Node.key.not_in(node_keys)))

    rule_ids = set(store.rules)
    for position, (rule_id, rule) in enumerate(store.rules.items()):
        _upsert(session, Automation, "id", rule_id, {"position": position, "rule_json": _dump(rule.to_dict())})
    session.execute(delete(Automation).where(Automation.id.not_in(rule_ids)))

    if session.get(AppMeta, _USERS_AUTHORITATIVE) is None:
        usernames = set(users)
        for username, password_hash in users.items():
            # JSON users predate roles -> import them as admin (legacy single-tier).
            _upsert(session, User, "username", username,
                    {"password_hash": password_hash, "role": LEGACY_ROLE})
        session.execute(delete(User).where(User.username.not_in(usernames)))
        session.flush()
        sync_legacy_grants(session)


def shadow_import(registry: Registry, store: AutomationStore, users: dict, *, path=None) -> bool:
    """Open/upgrade the DB and replace-mirror the JSON stores into it under a write lock.
    Returns True on success. Best-effort: ANY failure is logged and returns False."""
    engine = None
    try:
        engine = _immediate_engine(path)
        with Session(engine) as session, session.begin():
            mirror_json_to_db(session, registry=registry, store=store, users=users)
        return True
    except Exception:   # shadow is best-effort; a DB issue must NOT stop a JSON-backed boot
        log.exception("SQLite shadow import failed — continuing on JSON")
        return False
    finally:
        if engine is not None:   # always release the pool/WAL handle, even on the failure path
            engine.dispose()


# --- Phase 3: DB as the authoritative backend -------------------------------------------------
# The cutover reuses ALL of hestia's cancel-safe persistence machinery (_write_and_settle /
# _persist_obj / _commit_automation / _control_graduate) unchanged: those call obj.write_payload
# with the SAME serialized JSON payload they'd write to disk. We just give the store a backend
# `writer` that lands that payload in the DB instead. A DB error is raised as OSError so every
# existing `except OSError` handler (autosave, graduate) treats it exactly like a failed file write.


def _payload_to_db(engine, payload: bytes, mirror, check=None) -> None:
    """Apply a serialized store payload to the DB in one SYNCHRONOUS, blocking transaction —
    returns only after the commit lands, so the executor-thread completion semantics match
    ``os.replace``. This is the hard persistence boundary: ANY failure (DB error, bad JSON, or a
    malformed payload shape) is re-raised as
    ``OSError`` — chained, so the real cause is still logged — so the cancel-safe write path
    (``_persist_obj`` re-arms ``dirty``; autosave logs+retries) handles it exactly like a failed
    file write and a leaked non-OSError can never kill the autosave loop.

    ``check(session)`` runs first in that transaction, which then holds the writer lock from its start: what it reads
    stays true until the commit. What it raises aborts the write and is the cause of the ``OSError``."""
    try:
        data = json.loads(payload)
        with sessionmaker(engine).begin() if check is None else _immediate_transaction(engine) as session:
            if check is not None:
                check(session)
            mirror(session, data)
    except Exception as exc:   # hard boundary: never leak a non-OSError into the OSError-only handlers
        raise OSError(f"SQLite persist failed: {exc!r}") from exc


def _mirror_registry_payload(session: Session, data: dict) -> None:
    _upsert(session, AppMeta, "key", "mode", {"value": data.get("mode", "proxy")})
    nodes = data.get("nodes", {})
    for key, entry in nodes.items():
        _upsert(session, Node, "key", key, {"entry_json": _dump(entry)})
    session.execute(delete(Node).where(Node.key.not_in(set(nodes))))


def _valid_household_hashes(rule_specs) -> "dict[str, str]":
    hashes: dict[str, str] = {}
    for spec in rule_specs:
        if not isinstance(spec, dict):
            continue
        try:
            rule = Rule.from_dict(spec, allow_legacy_ir_controls=True)
        except ValueError:
            continue
        if rule.trigger["type"] == "household":
            hashes[rule.id] = household_timing_hash(rule)
    return hashes


def _prune_household_levels_in_session(session: Session, rule_specs) -> None:
    row = session.get(AppMeta, _HOUSEHOLD_LEVELS_KEY)
    if row is None:
        return
    valid = _valid_household_hashes(rule_specs)
    kept = {
        rid: [thash, lvl]
        for rid, (thash, lvl) in _parse_household_levels(row.value).items()
        if valid.get(rid) == thash
    }
    if kept:
        row.value = _dump(kept)
    else:
        session.delete(row)


def _mirror_automations_payload(session: Session, data: dict) -> None:
    rules = data.get("rules", [])
    ids = set()
    for position, rule in enumerate(rules):
        ids.add(rule["id"])
        _upsert(session, Automation, "id", rule["id"], {"position": position, "rule_json": _dump(rule)})
    session.execute(delete(Automation).where(Automation.id.not_in(ids)))
    _prune_household_levels_in_session(session, rules)


def registry_db_writer(engine):
    """A ``write_payload`` backend for a Registry that lands the payload in the DB."""
    return lambda payload: _payload_to_db(engine, payload, _mirror_registry_payload)


def automations_db_writer(engine):
    """A ``write_payload`` backend for an AutomationStore that lands the payload in the DB."""
    return lambda payload, check=None: _payload_to_db(engine, payload, _mirror_automations_payload, check)


def read_mode(engine) -> str:
    """The persisted runtime mode from the DB (``app_meta.mode``), defaulting to ``proxy``."""
    with Session(engine) as session:
        row = session.get(AppMeta, "mode")
    return row.value if row is not None else "proxy"


def is_db_authoritative(engine) -> bool:
    """True once the one-time cutover import has run (DB is the source of truth, not the JSON)."""
    with Session(engine) as session:
        return session.get(AppMeta, _AUTHORITATIVE) is not None


def load_registry(engine, path, *, writer) -> Registry:
    """Build a Registry from the DB rows, wired to persist back to the DB via ``writer``. What can't be read is left
    out and logged. The next save replaces or deletes such a row, so its text goes to ``app_meta`` first."""
    with Session(engine) as session:
        rows = {row.key: row.entry_json for row in session.execute(select(Node)).scalars()}
    stored = {}
    for key, raw in rows.items():
        try:
            stored[key] = json.loads(raw)
        except ValueError as exc:
            log.warning("registry DB: skipping entry %r (%s)", key, exc)
    nodes = usable_nodes(stored)
    damaged = [key for key in rows if key not in nodes or nodes[key] != stored.get(key)]
    if damaged:
        with sessionmaker(engine).begin() as session:
            for key in damaged:
                kept = f"damaged_node:{key}:{hashlib.sha256(rows[key].encode()).hexdigest()[:8]}"
                _upsert(session, AppMeta, "key", kept, {"value": rows[key]})
                log.warning("registry DB: the text of entry %r is kept in app_meta under %r", key, kept)
    return Registry(path, nodes=nodes, mode=read_mode(engine), writer=writer)


def _parse_household_levels(raw: "str | None") -> "dict[str, tuple[str, bool]]":
    if not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, tuple[str, bool]] = {}
    for rid, entry in parsed.items():
        if (isinstance(rid, str) and isinstance(entry, list) and len(entry) == 2
                and isinstance(entry[0], str) and isinstance(entry[1], bool)):
            out[rid] = (entry[0], entry[1])
    return out


def save_household_levels(levels: "dict[str, tuple[str, bool]]", *, engine=None) -> bool:
    """Persist per-rule ``{rule_id: [timing_hash, level_bool]}`` in SQLite ``app_meta``.

    When the database is authoritative for automations, filters ``levels`` against the live ``Automation``
    rows inside the same ``BEGIN IMMEDIATE`` transaction so an out-of-date writer can never resurrect a
    deleted or edited rule's level.
    """
    own_engine = engine is None
    if own_engine and not _settings_enabled():
        return False
    db_engine = None
    try:
        if own_engine:
            db_engine, _ = init_db()
        else:
            db_engine = engine
        with _immediate_transaction(db_engine) as session:
            candidates = dict(levels)
            if session.get(AppMeta, _AUTHORITATIVE) is not None:
                specs = []
                for rule_json in session.scalars(select(Automation.rule_json)):
                    try:
                        specs.append(json.loads(rule_json))
                    except ValueError:
                        continue
                valid = _valid_household_hashes(specs)
                candidates = {rid: entry for rid, entry in candidates.items() if valid.get(rid) == entry[0]}
            payload = {rid: [thash, lvl] for rid, (thash, lvl) in sorted(candidates.items())}
            if payload:
                _upsert(session, AppMeta, "key", _HOUSEHOLD_LEVELS_KEY, {"value": _dump(payload)})
            else:
                session.execute(delete(AppMeta).where(AppMeta.key == _HOUSEHOLD_LEVELS_KEY))
        return True
    except Exception as error:
        if _is_sqlite_contention(error):
            log.warning("automation household levels save skipped, database busy")
        else:
            log.exception("automation household levels save failed")
        return False
    finally:
        if own_engine and db_engine is not None:
            db_engine.dispose()


def load_household_levels(*, engine=None) -> "dict[str, tuple[str, bool]]":
    """Load persisted ``{rule_id: (timing_hash, level_bool)}`` from SQLite ``app_meta``."""
    own_engine = engine is None
    if own_engine and not _settings_enabled():
        return {}
    db_engine = None
    try:
        if own_engine:
            db_engine, _ = init_db()
        else:
            db_engine = engine
        with Session(db_engine) as session:
            row = session.get(AppMeta, _HOUSEHOLD_LEVELS_KEY)
        return {} if row is None else _parse_household_levels(row.value)
    except Exception:
        log.exception("automation household levels load failed")
        return {}
    finally:
        if own_engine and db_engine is not None:
            db_engine.dispose()


def attach_household_levels(automation_engine) -> None:
    """Wire SQLite ``app_meta`` level persistence onto ``automation_engine`` when not already wired."""
    if automation_engine is None or not _settings_enabled():
        return
    if automation_engine._household_levels_writer is None:
        automation_engine._household_levels_writer = save_household_levels
        automation_engine.adopt_household_levels(load_household_levels())


def load_automations(engine, path, *, writer) -> AutomationStore:
    """Build an AutomationStore from the DB rows (eval order = ``position``), persisting via ``writer``.
    A row that fails validation is skipped+logged — one bad rule can't lock out the rest (mirrors
    ``AutomationStore.load``)."""
    store = AutomationStore(path, writer=writer)
    with Session(engine) as session:
        rows = session.execute(select(Automation).order_by(Automation.position)).scalars().all()
        levels_row = session.get(AppMeta, _HOUSEHOLD_LEVELS_KEY)
    for row in rows:
        try:
            rule = Rule.from_dict(json.loads(row.rule_json), allow_legacy_ir_controls=True)
        except ValueError as exc:
            log.warning("automations DB: skipping invalid rule %r (%s)", row.id, exc)
            continue
        store.rules[rule.id] = rule
    raw_levels = _parse_household_levels(None if levels_row is None else levels_row.value)
    store._initial_household_levels = {
        rid: entry for rid, entry in raw_levels.items()
        if rid in store.rules and store.rules[rid].trigger["type"] == "household"
        and entry[0] == household_timing_hash(store.rules[rid])
    }
    store._household_levels_writer = lambda levels: save_household_levels(levels, engine=engine)
    return store


def _valid_username(username) -> bool:
    """Return True iff ``username`` is a non-empty UTF-8-encodable string safe for SQLite binding."""
    if not isinstance(username, str) or not username:
        return False
    try:
        username.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


@contextmanager
def _read_snapshot(engine):
    """Run multiple SQLite reads in one explicit ``BEGIN`` snapshot."""
    with Session(engine) as session:
        session.execute(text("BEGIN"))
        try:
            yield session
        finally:
            session.rollback()


@contextmanager
def authorization_snapshot(*, path=None):
    """Read catalog grants and account state from one consistent SQLite snapshot."""
    engine, _ = init_db(path)
    with _read_snapshot(engine) as session:
        auth_session_phase(session)
        authz.require_supported_policy_phase(session)
        yield session


@contextmanager
def _immediate_transaction(engine):
    """Run work inside an explicit ``BEGIN IMMEDIATE`` write transaction on ``engine``."""
    with Session(engine) as session:
        session.execute(text("BEGIN IMMEDIATE"))
        try:
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise


def cutover_import(engine, registry: Registry, store: AutomationStore, users: dict) -> None:
    """One-time: replace-mirror the current JSON-loaded state into the DB and set the authority
    marker, in ONE transaction — after this the DB is the source of truth for registry+automations.
    The mode mirrored here is the JSON registry's persisted mode; the shipped docker-compose leaves
    HESTIA_MODE unset so the DB mode stays the single source of truth (an env override that is later
    removed would surface the DB mode on the next boot — don't mix HESTIA_MODE with the sqlite backend)."""
    with _immediate_transaction(engine) as session:
        auth_session_phase(session)
        authz.require_supported_policy_phase(session)
        if session.get(AppMeta, _AUTHORITATIVE) is not None:
            return
        mirror_json_to_db(session, registry=registry, store=store, users=users)
        _upsert(session, AppMeta, "key", _AUTHORITATIVE, {"value": "1"})


def open_stores(*, registry_path, automations_path, users_path, persist=None):
    """Return ``(registry, store)`` for the selected backend. ``HESTIA_PERSIST`` (default ``json``)
    keeps the JSON files authoritative; ``sqlite`` makes the DB authoritative — importing the
    current JSON once (then marking it) and loading from the DB thereafter, with DB-backed writers
    so every save lands in the DB. Reuses the cancel-safe write path unchanged."""
    persist = (persist if persist is not None else os.environ.get("HESTIA_PERSIST", "json")).lower()
    if persist != "sqlite":
        return Registry.load(registry_path), AutomationStore.load(automations_path)
    engine, _ = init_db()
    with _read_snapshot(engine) as session:
        auth_session_phase(session)
        authz.require_supported_policy_phase(session)
        registry_auth = session.get(AppMeta, _AUTHORITATIVE) is not None
        users_auth = session.get(AppMeta, _USERS_AUTHORITATIVE) is not None
    if not registry_auth:
        registry = Registry.load(registry_path)
        if registry.damaged:  # a single import, so what is left out now would never come in
            raise ValueError(f"{registry_path} can't be read completely. Repair it, or move it away to start empty")
        cutover_import(engine, registry, AutomationStore.load(automations_path), auth.load_users(Path(users_path)))
    if not users_auth:                          # Phase 4: flip users (independent of the registry cutover)
        users = auth.load_users(Path(users_path))
        if users:                               # only promote a REAL, non-empty users.json: load_users returns
            cutover_users(engine, users)        # {} for a missing/unreadable/malformed file, and promoting that
            #                                     would wipe the DB users + set the marker → permanent lockout.
            #                                     Empty/bad → skip (stay on JSON, retry next boot).
    return (load_registry(engine, registry_path, writer=registry_db_writer(engine)),
            load_automations(engine, automations_path, writer=automations_db_writer(engine)))


def export_to_json(*, registry_path, automations_path, path=None) -> bool:
    """Rebuild the registry + automations JSON files from the DB (rollback escape hatch: switch back
    to HESTIA_PERSIST=json with current data). Returns True on success. NOTE: ``users.json`` is NOT
    rewritten — in Phase 3 the auth users stay JSON-authoritative (the DB user rows are only the
    frozen cutover snapshot, so writing them back would clobber any post-cutover account change)."""
    engine, _ = init_db(path)
    try:
        with Session(engine) as session:
            nodes = {n.key: json.loads(n.entry_json) for n in session.execute(select(Node)).scalars()}
            rules = [json.loads(r.rule_json)
                     for r in session.execute(select(Automation).order_by(Automation.position)).scalars()]
        mode = read_mode(engine)
        out = AutomationStore(automations_path)
        out.rules = {r["id"]: Rule.from_dict(r, allow_legacy_ir_controls=True) for r in rules}
        Registry(registry_path, nodes=nodes, mode=mode).save()
        out.save()
        return True
    finally:
        engine.dispose()


# --- Phase 4: auth users → DB --------------------------------------------------------------------
# Users cut over separately from registry+automations (own marker), since the live box was already
# cut over for registry in Phase 3 with users still JSON-authoritative. Reads happen only at LOGIN
# (rare — the auth middleware gates per-request on the signed cookie, not a user lookup), so a short
# per-login engine is fine; the stdlib auth primitives (hash/verify/session) stay backend-agnostic.


def auth_session_phase(session: Session) -> str:
    """Read ``app_meta.auth_session_phase``, defaulting absent to ``legacy`` and failing closed."""
    row = session.get(AppMeta, _SESSION_PHASE_KEY)
    phase = SESSION_PHASE_LEGACY if row is None else row.value
    if phase not in _SUPPORTED_SESSION_PHASES:
        raise SessionPhaseUnsupported(phase)
    return phase


def check_supported_policy_phase(*, path=None) -> str:
    """Validate SQLite session and policy phases before startup or middleware auth-off bypass."""
    engine, _ = init_db(path)
    with Session(engine) as session:
        auth_session_phase(session)
        return authz.require_supported_policy_phase(session)


def _is_managed_grant(row: PermissionGrant) -> bool:
    return (
        (row.target_owner is None and row.permission_id in _LEGACY_ADMIN_GRANTS)
        or (row.target_owner == row.username and row.permission_id in _LEGACY_SELF_BUDGET_GRANTS)
        or (row.target_owner is not None and row.permission_id == "household.view")
    )


def _desired_legacy_grants(session: Session) -> set[tuple[str, str, "str | None"]]:
    role_grants = {
        "viewer": _LEGACY_VIEWER_GRANTS,
        "operator": _LEGACY_OPERATOR_GRANTS,
        "admin": _LEGACY_ADMIN_GRANTS,
    }
    users_by_name = {u.username: u for u in session.execute(select(User)).scalars()}
    desired: set[tuple[str, str, "str | None"]] = set()
    for user in users_by_name.values():
        for pid in role_grants.get(user.role, ()):
            desired.add((user.username, pid, None))
        if user.role == "admin" and user.budget_owner:
            for pid in _LEGACY_SELF_BUDGET_GRANTS:
                desired.add((user.username, pid, user.username))
    for hm in session.execute(select(BudgetHouseholdMember)).scalars():
        member = users_by_name.get(hm.member_username)
        owner = users_by_name.get(hm.owner)
        if (
            member is not None
            and owner is not None
            and hm.member_username != hm.owner
            and member.role in {"viewer", "operator"}
            and owner.role == "admin"
            and owner.budget_owner
        ):
            desired.add((hm.member_username, "household.view", hm.owner))
    return desired


def sync_legacy_grants(session: Session) -> None:
    """Reconcile legacy role and household grant projections in ``catalog_compat``.
    Requires caller to hold a write-locked ``BEGIN IMMEDIATE`` transaction."""
    session.flush()
    phase = authz.require_supported_policy_phase(session)
    if phase in (authz.POLICY_PHASE_LEGACY, authz.POLICY_PHASE_CUSTOM):
        return
    desired = _desired_legacy_grants(session)
    existing_rows = session.execute(select(PermissionGrant)).scalars().all()
    existing_managed = {
        (r.username, r.permission_id, r.target_owner): r
        for r in existing_rows
        if _is_managed_grant(r)
    }
    for key, row in existing_managed.items():
        if key not in desired:
            session.delete(row)
    for username, pid, owner in desired:
        if (username, pid, owner) not in existing_managed:
            session.add(PermissionGrant(username=username, permission_id=pid, target_owner=owner))


def is_users_db_authoritative(engine) -> bool:
    with Session(engine) as session:
        return session.get(AppMeta, _USERS_AUTHORITATIVE) is not None


def users_db_authoritative() -> bool:
    """Whether the DB is the authoritative users store right now (own short engine). Uses init_db so
    a fresh DB (e.g. the auth CLI running before the daemon ever booted) has its schema — then the
    marker is simply absent and this returns False, so the caller falls back to JSON."""
    engine, _ = init_db()
    try:
        with Session(engine) as session:
            auth_session_phase(session)
            authz.require_supported_policy_phase(session)
            return session.get(AppMeta, _USERS_AUTHORITATIVE) is not None
    finally:
        engine.dispose()


def load_users_db(engine) -> dict:
    # ENABLED users only — a disabled account is filtered out here so it can't authenticate at login.
    with Session(engine) as session:
        rows = session.execute(select(User).where(User.disabled.is_(False))).scalars()
        return {u.username: u.password_hash for u in rows}


def cutover_users(engine, users: dict) -> None:
    """One-time: replace-mirror users.json into the DB and set the users authority marker (one txn)."""
    with _immediate_transaction(engine) as session:
        auth_session_phase(session)
        authz.require_supported_policy_phase(session)
        if session.get(AppMeta, _USERS_AUTHORITATIVE) is not None:
            return
        for username, password_hash in users.items():
            # legacy (pre-roles) JSON accounts -> admin so the operator keeps full access after cutover
            _upsert(session, User, "username", username,
                    {"password_hash": password_hash, "role": LEGACY_ROLE})
        session.execute(delete(User).where(User.username.not_in(set(users))))
        _upsert(session, AppMeta, "key", _USERS_AUTHORITATIVE, {"value": "1"})
        sync_legacy_grants(session)


def set_user_db(username: str, password_hash: str, role: "str | None" = None, *, path=None) -> str:
    """Upsert one user and revoke their credentials in one write-locked transaction.
    When ``role`` is ``None``, preserves an existing user's role or defaults new accounts to viewer."""
    engine = _immediate_engine(path)
    try:
        with Session(engine) as session, session.begin():
            s_phase = auth_session_phase(session)
            p_phase = authz.require_supported_policy_phase(session)
            if role is not None and p_phase == authz.POLICY_PHASE_CUSTOM:
                return "legacy_role_changes_disabled"
            row = session.get(User, username)
            if row is None:
                effective_role = DEFAULT_NEW_ROLE if role is None else role
                row = User(username=username, password_hash=password_hash, role=effective_role)
                session.add(row)
                if p_phase != authz.POLICY_PHASE_CUSTOM:
                    sync_legacy_grants(session)
                return effective_role
            effective_role = row.role if role is None else role
            role_changed = effective_role != row.role
            from .alarm import changing_quorum

            with changing_quorum(session):
                row.password_hash = password_hash
                row.role = effective_role
                _invalidate_account_credentials(session, row, s_phase=s_phase, include_owner_tokens=False)
                if role is not None and role_changed:
                    sync_legacy_grants(session)
            return effective_role
    finally:
        engine.dispose()


def get_user_db_role(username: str, *, path=None) -> "str | None":
    """The role stored for ``username`` in the DB, or ``None`` if the account doesn't exist. DB-only (no
    JSON fallback) — for tests and the auth CLI."""
    engine, _ = init_db(path)
    try:
        with Session(engine) as session:
            row = session.get(User, username)
        return row.role if row is not None else None
    finally:
        engine.dispose()


def _immediate_engine(path=None):
    """A fresh, uncached engine that emits ``BEGIN IMMEDIATE`` for every transaction so a guarded admin
    mutation holds SQLite's single write lock for its WHOLE read-modify-write. That serialises concurrent
    admins: the ≥1-enabled-admin invariant is checked AFTER the lock is held, so two admins each
    demoting/disabling the other (a TOCTOU that a deferred transaction would lose) can't strand the
    system with zero admins — the second writer waits (busy_timeout), then sees the first's commit and
    refuses. Schema is ensured via ``init_db`` (cached) first; the caller disposes this short engine."""
    resolved = str(db_path() if path is None else path)
    init_db(resolved)                                   # ensure the schema exists (idempotent, cached)
    engine = make_engine(resolved)
    # pysqlite recipe: stop the driver's implicit deferred BEGIN, emit our own write-locking one.
    event.listen(engine, "connect", lambda dbapi_conn, _rec: setattr(dbapi_conn, "isolation_level", None))
    event.listen(engine, "begin", lambda conn: conn.exec_driver_sql("BEGIN IMMEDIATE"))
    return engine


def _other_enabled_admins(session, exclude_username: str) -> int:
    """How many other enabled actors can manage accounts in the active policy phase."""
    phase = authz.policy_phase(session)
    rows = session.execute(
        select(User).where(User.disabled.is_(False), User.username != exclude_username)
    ).scalars()
    if phase == authz.POLICY_PHASE_LEGACY:
        return sum(row.role == "admin" for row in rows)
    return sum(authz.authorize(session, row.username, "system.manage_users") for row in rows)


def _revoke_receipt_devices(session: Session, username: str) -> None:
    """Revoke receipts credentials (actor-bound or legacy null-actor self) and native codes."""
    from . import alarm as alarm_mod

    when = time.time()
    token_ids = list(session.scalars(select(BudgetReceiptDeviceToken.id).where(
        (BudgetReceiptDeviceToken.actor == username)
        | (BudgetReceiptDeviceToken.actor.is_(None) & (BudgetReceiptDeviceToken.owner == username)),
        BudgetReceiptDeviceToken.revoked_at.is_(None),
    )))
    session.execute(
        update(BudgetReceiptDeviceToken)
        .where(
            (BudgetReceiptDeviceToken.actor == username)
            | (BudgetReceiptDeviceToken.actor.is_(None) & (BudgetReceiptDeviceToken.owner == username)),
            BudgetReceiptDeviceToken.revoked_at.is_(None),
        )
        .values(revoked_at=when)
    )
    for token_id in token_ids:
        alarm_mod.unenroll_device(session, token_id)
    session.execute(
        update(BudgetReceiptPairCode)
        .where(BudgetReceiptPairCode.owner == username, BudgetReceiptPairCode.consumed_at.is_(None))
        .values(consumed_at=when)
    )
    session.execute(
        update(NativeLoginCode)
        .where(NativeLoginCode.username == username, NativeLoginCode.consumed_at.is_(None))
        .values(consumed_at=when)
    )


def _invalidate_account_credentials(
    session: Session,
    user_row: User,
    *,
    s_phase: str,
    include_owner_tokens: bool,
) -> None:
    """Bump ``credential_generation`` when v2 sessions are active and revoke credentials.

    Remote MCP connector grants of the user (with their tokens) are revoked here too."""
    if s_phase == SESSION_PHASE_V2:
        user_row.credential_generation = int(user_row.credential_generation) + 1
    from . import alarm as alarm_mod
    from . import mcp_oauth

    mcp_oauth.revoke_user_grants(session, user_row.username)

    _revoke_receipt_devices(session, user_row.username)
    if include_owner_tokens:
        when = time.time()
        extra_ids = list(session.scalars(select(BudgetReceiptDeviceToken.id).where(
            BudgetReceiptDeviceToken.owner == user_row.username,
            BudgetReceiptDeviceToken.revoked_at.is_(None),
        )))
        session.execute(
            update(BudgetReceiptDeviceToken)
            .where(
                BudgetReceiptDeviceToken.owner == user_row.username,
                BudgetReceiptDeviceToken.revoked_at.is_(None),
            )
            .values(revoked_at=when)
        )
        for token_id in extra_ids:
            alarm_mod.unenroll_device(session, token_id)
    for device_id in session.scalars(select(AlarmPresence.device_id).where(
            AlarmPresence.username == user_row.username)).all():
        alarm_mod.unenroll_device(session, device_id)


def set_user_role(username: str, role: str, *, path=None) -> str:
    """Change an existing user's role under a write-locked (BEGIN IMMEDIATE) transaction. Returns
    ``"ok"``, ``"not_found"``, or ``"last_admin"``."""
    engine = _immediate_engine(path)
    try:
        with Session(engine) as session, session.begin():
            phase = authz.require_supported_policy_phase(session)
            if phase == authz.POLICY_PHASE_CUSTOM:
                return "legacy_role_changes_disabled"
            row = session.get(User, username)
            if row is None:
                return "not_found"
            if row.role == role:
                return "ok"
            if row.role == "admin" and role != "admin" and _other_enabled_admins(session, username) == 0:
                return "last_admin"
            from .alarm import changing_quorum
            from .budget.device_token import revoke_owner_tokens

            with changing_quorum(session):
                row.role = role
                revoke_owner_tokens(session, username)
                sync_legacy_grants(session)
        return "ok"
    finally:
        engine.dispose()


def set_user_disabled(username: str, disabled: bool, *, path=None) -> str:
    """Enable/disable a user under a write-locked (BEGIN IMMEDIATE) transaction. Returns ``"ok"``,
    ``"not_found"``, or ``"last_admin"``. Disabling revokes credentials and bumps generation in v2."""
    engine = _immediate_engine(path)
    try:
        with Session(engine) as session, session.begin():
            s_phase = auth_session_phase(session)
            p_phase = authz.require_supported_policy_phase(session)
            row = session.get(User, username)
            if row is None:
                return "not_found"
            if disabled == row.disabled:
                return "ok"
            if disabled:
                account_manager = (
                    row.role == "admin" if p_phase == authz.POLICY_PHASE_LEGACY
                    else authz.authorize(session, username, "system.manage_users")
                )
                if account_manager and _other_enabled_admins(session, username) == 0:
                    return "last_admin"
            from .alarm import changing_quorum

            with changing_quorum(session):
                row.disabled = disabled
                if disabled:
                    _invalidate_account_credentials(session, row, s_phase=s_phase, include_owner_tokens=True)
        return "ok"
    finally:
        engine.dispose()


def is_session_revoked(session, jti) -> bool:
    """``True`` iff the v2 session ``jti`` is on the revocation deny-list (#408).

    Runs in the caller's ``session`` so the lookup shares its snapshot or write transaction. A jti-less
    (legacy or v1) session is never revoked here."""
    return jti is not None and session.get(AuthSessionRevocation, jti) is not None


class SessionRevocationUnavailable(RuntimeError):
    """Session revocation needs the SQLite backend; logout must fail closed rather than report success."""


REVOCATION_RETENTION = 86_400
"""Seconds a revocation row outlives its envelope's expiry before pruning (#408)."""


def revoke_sessions(revocations, *, now: float, path=None) -> None:
    """Record ``(jti, username, expires_at)`` revocations and prune expired rows in ONE ``BEGIN IMMEDIATE``.

    Idempotent: an already revoked ``jti`` is left untouched (``ON CONFLICT DO NOTHING`` on the PK).
    Rows whose envelope expired more than ``REVOCATION_RETENTION`` seconds ago are deleted in the same
    transaction. The margin keeps a row past its expiry so a wall clock stepping backwards, or a request
    decoded just before expiry whose lookup runs after a prune, still finds it. Any failure
    (including JSON persistence, which must not open SQLite) propagates so the caller can fail closed."""
    if os.environ.get("HESTIA_PERSIST", "json").lower() != "sqlite":
        raise SessionRevocationUnavailable("session revocation requires HESTIA_PERSIST=sqlite")
    engine = _immediate_engine(path)
    try:
        with Session(engine) as session, session.begin():
            for jti, username, expires_at in revocations:
                session.execute(
                    sqlite_insert(AuthSessionRevocation)
                    .values(jti=jti, username=username, expires_at=int(expires_at), revoked_at=float(now))
                    .on_conflict_do_nothing(index_elements=["jti"])
                )
            session.execute(
                delete(AuthSessionRevocation).where(AuthSessionRevocation.expires_at <= now - REVOCATION_RETENTION)
            )
    finally:
        engine.dispose()


def load_auth_state(username, *, users_path=None, jti=None) -> AuthState:
    """Load the active authentication and session-bridge state for ``username``.

    ``jti`` is the presented envelope's session id: in the v2 phase it is checked against the
    revocation deny-list inside the same read snapshot as the account row (``AuthState.revoked``)."""
    persist = os.environ.get("HESTIA_PERSIST", "json").lower()
    valid_name = _valid_username(username)
    if persist != "sqlite":
        present = valid_name and username in auth.load_users(Path(users_path) if users_path is not None else None)
        return AuthState(
            backend="json",
            session_phase=SESSION_PHASE_LEGACY,
            policy_phase=authz.POLICY_PHASE_LEGACY,
            enabled=present,
            role=LEGACY_ROLE if present else None,
            generation=0,
        )
    engine, _ = init_db()
    with _read_snapshot(engine) as session:
        s_phase = auth_session_phase(session)
        p_phase = authz.require_supported_policy_phase(session)
        if session.get(AppMeta, _USERS_AUTHORITATIVE) is not None:
            row = session.get(User, username) if valid_name else None
            enabled = row is not None and not row.disabled
            role = (
                authz.project_legacy_role(session, username)
                if enabled and p_phase == authz.POLICY_PHASE_CUSTOM
                else row.role if enabled else None
            )
            return AuthState(
                backend="sqlite",
                session_phase=s_phase,
                policy_phase=p_phase,
                enabled=enabled,
                role=role,
                generation=int(row.credential_generation) if enabled else 0,
                revoked=s_phase == SESSION_PHASE_V2 and is_session_revoked(session, jti),
            )
    present = valid_name and username in auth.load_users(Path(users_path) if users_path is not None else None)
    return AuthState(
        backend="sqlite_json",
        session_phase=SESSION_PHASE_LEGACY,
        policy_phase=p_phase,
        enabled=present,
        role=LEGACY_ROLE if present else None,
        generation=0,
    )


def load_login_snapshot(username, *, users_path=None) -> LoginSnapshot:
    """Capture the pre-scrypt credential snapshot for ``username`` without holding a write lock."""
    persist = os.environ.get("HESTIA_PERSIST", "json").lower()
    valid_name = _valid_username(username)
    clean_name = username if valid_name else ""
    if persist != "sqlite":
        users = auth.load_users(Path(users_path) if users_path is not None else None)
        return LoginSnapshot(
            username=clean_name,
            backend="json",
            password_hash=users.get(clean_name) if valid_name else None,
            generation=0,
            policy_phase=authz.POLICY_PHASE_LEGACY,
            session_phase=SESSION_PHASE_LEGACY,
        )
    resolved = db_path()
    engine, _ = init_db()
    with _read_snapshot(engine) as session:
        s_phase = auth_session_phase(session)
        p_phase = authz.require_supported_policy_phase(session)
        if session.get(AppMeta, _USERS_AUTHORITATIVE) is not None:
            row = session.get(User, clean_name) if valid_name else None
            eligible = row is not None and not row.disabled
            return LoginSnapshot(
                username=clean_name,
                backend="sqlite",
                password_hash=row.password_hash if eligible else None,
                generation=int(row.credential_generation) if eligible else 0,
                policy_phase=p_phase,
                session_phase=s_phase,
                db_path=resolved,
            )
    users = auth.load_users(Path(users_path) if users_path is not None else None)
    return LoginSnapshot(
        username=clean_name,
        backend="sqlite_json",
        password_hash=users.get(clean_name) if valid_name else None,
        generation=0,
        policy_phase=p_phase,
        session_phase=SESSION_PHASE_LEGACY,
        db_path=resolved,
    )


def finish_sqlite_login(
    snapshot: LoginSnapshot,
    *,
    native: bool,
    now: float,
    secret: bytes,
) -> "IssuedLogin | None":
    """Re-verify SQLite user hash, enabled state, backend, and generation under ``BEGIN IMMEDIATE``
    after scrypt and mint a token using the active session phase."""
    if snapshot.backend != "sqlite" or os.environ.get("HESTIA_PERSIST", "json").lower() != "sqlite":
        return None
    engine = _immediate_engine(snapshot.db_path)
    try:
        with Session(engine) as session, session.begin():
            s_phase = auth_session_phase(session)
            authz.require_supported_policy_phase(session)
            if session.get(AppMeta, _USERS_AUTHORITATIVE) is None:
                return None
            row = session.get(User, snapshot.username)
            if (
                row is None
                or row.disabled
                or snapshot.password_hash is None
                or row.password_hash != snapshot.password_hash
                or int(row.credential_generation) != snapshot.generation
            ):
                return None
            if s_phase == SESSION_PHASE_V2:
                purpose = auth.SESSION_PURPOSE_NATIVE if native else auth.SESSION_PURPOSE_BROWSER
                token = auth.make_session(
                    snapshot.username,
                    now=now,
                    secret=secret,
                    generation=snapshot.generation,
                    purpose=purpose,
                )
            else:
                token = auth.make_session(snapshot.username, now=now, secret=secret)
            return IssuedLogin(token=token, session_phase=s_phase, generation=snapshot.generation)
    finally:
        engine.dispose()


def activate_catalog_compat(*, path=None) -> str:
    """Backfill the legacy projection and enter ``catalog_compat`` in one write transaction."""
    engine = _immediate_engine(path)
    try:
        with Session(engine) as session, session.begin():
            auth_session_phase(session)
            phase = authz.require_supported_policy_phase(session)
            if phase == authz.POLICY_PHASE_CUSTOM:
                return "already_custom"
            if session.get(AppMeta, _USERS_AUTHORITATIVE) is None:
                return "users_not_authoritative"
            session.execute(
                update(BudgetReceiptDeviceToken)
                .where(BudgetReceiptDeviceToken.actor.is_(None))
                .values(actor=BudgetReceiptDeviceToken.owner)
            )
            if phase == authz.POLICY_PHASE_COMPAT:
                sync_legacy_grants(session)
                return "already_active"

            for user in session.execute(select(User)).scalars():
                if user.role == "admin":
                    user.budget_owner = True
            _upsert(
                session, AppMeta, "key", authz.POLICY_PHASE_KEY,
                {"value": authz.POLICY_PHASE_COMPAT},
            )
            session.flush()
            sync_legacy_grants(session)
            return "activated"
    finally:
        engine.dispose()


def activate_sessions_v2(*, path=None) -> str:
    """Persist ``auth_session_phase=v2`` once under a write lock."""
    engine = _immediate_engine(path)
    try:
        with Session(engine) as session, session.begin():
            s_phase = auth_session_phase(session)
            authz.require_supported_policy_phase(session)
            if session.get(AppMeta, _USERS_AUTHORITATIVE) is None:
                return "users_not_authoritative"
            if s_phase == SESSION_PHASE_V2:
                return "already_active"
            _upsert(session, AppMeta, "key", _SESSION_PHASE_KEY, {"value": SESSION_PHASE_V2})
            return "activated"
    finally:
        engine.dispose()


def provision_budget_owner(username: str, *, path=None) -> str:
    """Provision an enabled legacy admin as a budget owner and seed direct self grants."""
    engine = _immediate_engine(path)
    try:
        with Session(engine) as session, session.begin():
            auth_session_phase(session)
            phase = authz.require_supported_policy_phase(session)
            if session.get(AppMeta, _USERS_AUTHORITATIVE) is None:
                return "users_not_authoritative"
            row = session.get(User, username) if _valid_username(username) else None
            if row is None:
                return "not_found"
            if row.disabled:
                return "disabled"
            if phase != authz.POLICY_PHASE_CUSTOM and row.role != "admin":
                return "not_admin"
            if row.budget_owner:
                return "already_provisioned"
            other_grant_target = session.execute(
                select(PermissionGrant.id)
                .where(
                    PermissionGrant.username == username,
                    PermissionGrant.target_owner.is_not(None),
                    PermissionGrant.target_owner != username,
                )
                .limit(1)
            ).first()
            dormant_household = session.execute(
                select(BudgetHouseholdMember.member_username)
                .where(
                    BudgetHouseholdMember.member_username == username,
                    BudgetHouseholdMember.owner != username,
                )
                .limit(1)
            ).first()
            if other_grant_target is not None or dormant_household is not None:
                return "conflict"
            row.budget_owner = True
            existing_self = set(
                session.execute(
                    select(PermissionGrant.permission_id).where(
                        PermissionGrant.username == username,
                        PermissionGrant.target_owner == username,
                    )
                ).scalars()
            )
            for pid in sorted(_LEGACY_SELF_BUDGET_GRANTS - existing_self):
                session.add(PermissionGrant(username=username, permission_id=pid, target_owner=username))
            if phase != authz.POLICY_PHASE_CUSTOM:
                sync_legacy_grants(session)
            return "ok"
    finally:
        engine.dispose()


def current_user_role(username) -> "str | None":
    """The access role of ``username`` in the ACTIVE users backend."""
    state = load_auth_state(username)
    return state.role if state.enabled else None


def current_users(*, users_path=None) -> dict:
    """The users map from the active backend: the DB when sqlite + users-authoritative, else the JSON
    file."""
    if os.environ.get("HESTIA_PERSIST", "json").lower() == "sqlite":
        engine, _ = init_db()
        try:
            with Session(engine) as session:
                auth_session_phase(session)
                authz.require_supported_policy_phase(session)
                if session.get(AppMeta, _USERS_AUTHORITATIVE) is not None:
                    return load_users_db(engine)
        finally:
            engine.dispose()
    return auth.load_users(Path(users_path) if users_path is not None else None)


# --- admin user management (#PR-D) -----------------------------------------------------------------
# The admin user-mgmt web endpoints (and the operator-facing UI) read/write through these. They NEVER
# expose a password hash: list_users returns metadata only; add/reset take a pre-computed scrypt hash.

def list_users(*, path=None) -> "list[dict]":
    """Every account's metadata (username / role / disabled), username-sorted, for the admin user list.
    **Never returns the password hash** — the web layer must not be able to leak it."""
    engine, _ = init_db(path)
    try:
        with Session(engine) as session:
            phase = authz.require_supported_policy_phase(session)
            rows = session.execute(select(User).order_by(User.username)).scalars()
            return [{
                "username": u.username,
                "role": (authz.project_legacy_role(session, u.username, include_disabled=True)
                         if phase == authz.POLICY_PHASE_CUSTOM else u.role),
                "disabled": bool(u.disabled),
            } for u in rows]
    finally:
        engine.dispose()


class GrantEditorError(ValueError):
    """A fixed grant-editor rejection that can be mapped to an HTTP response."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _grant_editor_state(session: Session, actor: str) -> str:
    auth_session_phase(session)
    phase = authz.require_supported_policy_phase(session)
    if session.get(AppMeta, _USERS_AUTHORITATIVE) is None:
        raise GrantEditorError("users_not_authoritative")
    if phase not in (authz.POLICY_PHASE_COMPAT, authz.POLICY_PHASE_CUSTOM):
        raise GrantEditorError("catalog_not_active")
    if not _valid_username(actor) or not authz.authorize(session, actor, "system.manage_users"):
        raise GrantEditorError("manage_users_required")
    return phase


def _grant_editor_user(session: Session, username: str) -> User:
    if not _valid_username(username):
        raise GrantEditorError("invalid_username")
    row = session.get(User, username)
    if row is None:
        raise GrantEditorError("not_found")
    if row.disabled:
        raise GrantEditorError("user_disabled")
    return row


def _grant_sort_key(key: tuple[str, "str | None"]):
    permission_id, target_owner = key
    return target_owner is not None, target_owner or "", permission_id


def _grant_dicts(keys: set[tuple[str, "str | None"]]) -> list[dict]:
    return [
        {"permission_id": permission_id, "target_owner": target_owner}
        for permission_id, target_owner in sorted(keys, key=_grant_sort_key)
    ]


def _grant_editor_payload(session: Session, username: str, phase: str, user_row: User) -> dict:
    rows = session.execute(
        select(PermissionGrant).where(PermissionGrant.username == username).order_by(PermissionGrant.id)
    ).scalars().all()
    direct = {(row.permission_id, row.target_owner) for row in rows}
    effective = {
        (permission_id, None)
        for permission_id in authz.effective_permissions(session, username)
    }
    for target_owner in {owner for _pid, owner in direct if owner is not None}:
        effective.update(
            (permission_id, target_owner)
            for permission_id in authz.effective_permissions(session, username, owner=target_owner)
        )
    owners = session.execute(
        select(User).where(User.disabled.is_(False), User.budget_owner.is_(True)).order_by(User.username)
    ).scalars()
    return {
        "phase": phase,
        "username": username,
        "budget_owner": bool(user_row.budget_owner),
        "budget_owners": [
            row.username for row in owners
            if phase == authz.POLICY_PHASE_CUSTOM or row.role == "admin"
        ],
        "catalog": [{
            "permission_id": spec.permission_id,
            "domain": spec.domain,
            "storage_scope": spec.storage_scope,
            "delegation": spec.delegation,
            "requires": list(spec.requires),
            "device_eligible": spec.device_eligible,
            "label": spec.label,
            "protected": spec.protected,
        } for spec in authz.CATALOG.values()],
        "direct": _grant_dicts(direct),
        "effective": _grant_dicts(effective),
    }


def get_user_grants(username: str, *, actor: str, path=None) -> dict:
    """Read one account's direct and effective grants from one authoritative snapshot."""
    engine, _ = init_db(path)
    try:
        with _read_snapshot(engine) as session:
            phase = _grant_editor_state(session, actor)
            user_row = _grant_editor_user(session, username)
            return _grant_editor_payload(session, username, phase, user_row)
    finally:
        engine.dispose()


def _selected_grants(grants) -> set[tuple[str, "str | None"]]:
    if not isinstance(grants, list):
        raise GrantEditorError("invalid_grants")
    selected = set()
    for grant in grants:
        if not isinstance(grant, dict) or set(grant) != {"permission_id", "target_owner"}:
            raise GrantEditorError("invalid_grant")
        permission_id = grant["permission_id"]
        target_owner = grant["target_owner"]
        spec = authz.CATALOG.get(permission_id) if isinstance(permission_id, str) else None
        if spec is None:
            raise GrantEditorError("unknown_permission")
        if target_owner is not None and not _valid_username(target_owner):
            raise GrantEditorError("invalid_target_owner")
        if (spec.storage_scope == "installation") != (target_owner is None):
            raise GrantEditorError("invalid_scope")
        key = permission_id, target_owner
        if key in selected:
            raise GrantEditorError("duplicate_grant")
        selected.add(key)
    return selected


def _validate_grant_targets(
    session: Session,
    username: str,
    user_row: User,
    selected: set[tuple[str, "str | None"]],
    phase: str,
) -> None:
    targets = {owner for _pid, owner in selected if owner is not None}
    if len(targets) > 1:
        raise GrantEditorError("multiple_targets")
    if user_row.budget_owner and targets - {username}:
        raise GrantEditorError("owner_target_invalid")
    if ("household.view", username) in selected:
        raise GrantEditorError("household_self_target")
    for target_owner in targets:
        owner = session.get(User, target_owner)
        if (
            owner is None
            or owner.disabled
            or not owner.budget_owner
            or (phase != authz.POLICY_PHASE_CUSTOM and owner.role != "admin")
        ):
            raise GrantEditorError("invalid_target_owner")
    for permission_id, target_owner in selected:
        if (
            target_owner is not None
            and authz.CATALOG[permission_id].delegation == "self_only"
            and username != target_owner
        ):
            raise GrantEditorError("self_only_delegation")


def _validate_manager_removal(
    session: Session,
    actor: str,
    username: str,
    selected: set[tuple[str, "str | None"]],
) -> None:
    key = "system.manage_users", None
    if key in selected or not authz.authorize(session, username, "system.manage_users"):
        return
    if username == actor:
        raise GrantEditorError("self_manage_users")
    if _other_enabled_admins(session, username) == 0:
        raise GrantEditorError("last_admin")


def _household_metadata_changed(
    metadata: "BudgetHouseholdMember | None",
    current: set[tuple[str, "str | None"]],
    selected: set[tuple[str, "str | None"]],
) -> bool:
    current_owners = {owner for pid, owner in current if pid == "household.view"}
    desired_owners = {owner for pid, owner in selected if pid == "household.view"}
    desired_owner = next(iter(desired_owners), None)
    if desired_owner is None:
        return metadata is not None
    return (
        metadata is None
        or metadata.owner != desired_owner
        or desired_owner not in current_owners
    )


def _apply_household_metadata(
    session: Session,
    username: str,
    metadata: "BudgetHouseholdMember | None",
    current: set[tuple[str, "str | None"]],
    selected: set[tuple[str, "str | None"]],
) -> None:
    current_owners = {owner for pid, owner in current if pid == "household.view"}
    desired_owner = next(iter({owner for pid, owner in selected if pid == "household.view"}), None)
    if desired_owner is None:
        if metadata is not None:
            session.delete(metadata)
        return
    if metadata is not None and metadata.owner != desired_owner:
        session.delete(metadata)
        session.flush()
        metadata = None
    if metadata is None:
        session.add(BudgetHouseholdMember(
            member_username=username,
            owner=desired_owner,
            grant_id=secrets.token_hex(32),
        ))
    elif desired_owner not in current_owners:
        metadata.grant_id = secrets.token_hex(32)


def _revoke_changed_grant_devices(session: Session, username: str) -> None:
    from . import alarm as alarm_mod
    from .budget.device_token import _issued_mask, _live_device_mask, update_issued_permissions

    rows = session.scalars(select(BudgetReceiptDeviceToken).where(
        (BudgetReceiptDeviceToken.owner == username) | (BudgetReceiptDeviceToken.actor == username),
        BudgetReceiptDeviceToken.revoked_at.is_(None),
    ))
    for row in rows:
        actor = row.actor or row.owner
        live = authz.effective_permissions(session, actor, owner=row.owner)
        installation = authz.effective_permissions(session, actor)
        issued = _issued_mask(row)
        narrowed = _live_device_mask(issued, live, installation)
        if not narrowed:
            row.revoked_at = time.time()
            alarm_mod.unenroll_device(session, row.id)
        elif narrowed != issued:
            update_issued_permissions(session, row, narrowed)


def _validate_custom_roster(session: Session) -> None:
    targets = {}
    for username, target_owner in session.execute(
        select(PermissionGrant.username, PermissionGrant.target_owner).where(
            PermissionGrant.target_owner.is_not(None),
        )
    ):
        targets.setdefault(username, set()).add(target_owner)
    for username, owners in targets.items():
        user = session.get(User, username)
        if len(owners) > 1 or (user is not None and user.budget_owner and owners != {username}):
            raise GrantEditorError("target_conflict")
        if any((owner := session.get(User, target)) is None or not owner.budget_owner for target in owners):
            raise GrantEditorError("target_conflict")


def replace_user_grants(username: str, grants, *, actor: str, path=None) -> dict:
    """Atomically replace direct grants, preserving unchanged row and household grant IDs.

    What the user could do only with a lost permission ends here too: device tokens, and their own MCP clients."""
    engine = _immediate_engine(path)
    try:
        with Session(engine) as session, session.begin():
            phase = _grant_editor_state(session, actor)
            user_row = _grant_editor_user(session, username)
            selected = _selected_grants(grants)
            rows = session.execute(
                select(PermissionGrant).where(PermissionGrant.username == username)
            ).scalars().all()
            current = {(row.permission_id, row.target_owner) for row in rows}
            metadata = session.get(BudgetHouseholdMember, username)
            grants_changed = selected != current
            metadata_changed = _household_metadata_changed(metadata, current, selected)
            write_phase = (
                authz.POLICY_PHASE_CUSTOM
                if phase == authz.POLICY_PHASE_COMPAT and (grants_changed or metadata_changed)
                else phase
            )
            _validate_grant_targets(session, username, user_row, selected, write_phase)
            _validate_manager_removal(session, actor, username, selected)
            if not grants_changed and not metadata_changed:
                return {"ok": True, "phase": phase}

            from . import mcp_oauth
            from .alarm import changing_quorum

            with changing_quorum(session):
                if phase == authz.POLICY_PHASE_COMPAT:
                    _validate_custom_roster(session)
                    _upsert(
                        session, AppMeta, "key", authz.POLICY_PHASE_KEY,
                        {"value": authz.POLICY_PHASE_CUSTOM},
                    )
                    phase = authz.POLICY_PHASE_CUSTOM
                existing = {(row.permission_id, row.target_owner): row for row in rows}
                for key in current - selected:
                    session.delete(existing[key])
                for permission_id, target_owner in sorted(selected - current, key=_grant_sort_key):
                    session.add(PermissionGrant(
                        username=username,
                        permission_id=permission_id,
                        target_owner=target_owner,
                    ))
                _apply_household_metadata(session, username, metadata, current, selected)
                if grants_changed:
                    _revoke_changed_grant_devices(session, username)
                    mcp_oauth.revoke_lost_clients(session, username, actor=actor)
                session.flush()
            return {"ok": True, "phase": phase}
    finally:
        engine.dispose()


def add_user(username: str, password_hash: str, role: str, *, path=None) -> str:
    """Insert a NEW account under ``BEGIN IMMEDIATE``. Returns ``"ok"`` or ``"exists"``."""
    engine = _immediate_engine(path)
    try:
        with Session(engine) as session, session.begin():
            phase = authz.require_supported_policy_phase(session)
            if session.get(User, username) is not None:
                return "exists"
            session.add(User(username=username, password_hash=password_hash, role=role))
            if phase != authz.POLICY_PHASE_CUSTOM:
                sync_legacy_grants(session)
        return "ok"
    finally:
        engine.dispose()


def set_user_password(
    username: str,
    password_hash: str,
    *,
    expected_hash: "str | None" = None,
    expected_generation: "int | None" = None,
    path=None,
) -> bool:
    """Replace an existing account's password hash under ``BEGIN IMMEDIATE`` with optional CAS."""
    engine = _immediate_engine(path)
    try:
        with Session(engine) as session, session.begin():
            s_phase = auth_session_phase(session)
            authz.require_supported_policy_phase(session)
            row = session.get(User, username)
            if row is None:
                return False
            if expected_hash is not None and (row.disabled or row.password_hash != expected_hash):
                return False
            if expected_generation is not None and int(row.credential_generation) != expected_generation:
                return False
            from .alarm import changing_quorum

            with changing_quorum(session):
                row.password_hash = password_hash
                _invalidate_account_credentials(session, row, s_phase=s_phase, include_owner_tokens=False)
        return True
    finally:
        engine.dispose()


# --- Phase 4b/#55: per-user UI settings --------------------------------------------------------

def _settings_enabled() -> bool:
    return os.environ.get("HESTIA_PERSIST", "json").lower() == "sqlite"


def _cap_setting(value):
    return value[:64] if isinstance(value, str) else None


def _settings_dict(row) -> dict:
    return {"locale": row.locale, "temp_scale": row.temp_scale, "theme": row.theme,
            "preferred_languages": preferred_languages(row)}


def get_user_settings(username) -> "dict | None":
    """Per-user UI settings from SQLite, or None when settings are unavailable/no row exists."""
    if not _settings_enabled():
        return None
    engine, _ = init_db()
    try:
        with Session(engine) as session:
            row = session.get(UserSetting, username)
            return None if row is None else _settings_dict(row)
    finally:
        engine.dispose()


def set_user_settings(username, **fields) -> bool:
    """Upsert ONLY the named UI-settings columns for one user (an absent kwarg is left untouched, so
    a partial update preserves the others). The merge happens inside a single transaction, so two
    concurrent partial updates can't lose each other's field. Returns False under the JSON backend."""
    if not _settings_enabled():
        return False
    engine, session_factory = init_db()
    try:
        with session_scope(session_factory) as session:
            _upsert(session, UserSetting, "username", username,
                    {key: (value if key == "preferred_languages" else _cap_setting(value))
                     for key, value in fields.items()})
        return True
    finally:
        engine.dispose()


# --- Shared room icon preferences (#54) --------------------------------------------------------

def _room_icon_map(value: str) -> dict:
    try:
        data = json.loads(value)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(room): icon for room, icon in data.items() if isinstance(icon, str)}


def get_room_icons() -> dict:
    """Shared per-room emoji choices from SQLite AppMeta, or {} when unavailable."""
    if not _settings_enabled():
        return {}
    engine, _ = init_db()
    try:
        with Session(engine) as session:
            row = session.get(AppMeta, _ROOM_ICONS_KEY)
        return {} if row is None else _room_icon_map(row.value)
    finally:
        engine.dispose()


def set_room_icon(room, icon) -> bool:
    """Set or clear one shared room emoji in a single read-merge-write transaction."""
    if not _settings_enabled():
        return False
    room_key = room[:64] if isinstance(room, str) else ""
    icon_value = icon[:16] if isinstance(icon, str) else ""
    engine, session_factory = init_db()
    try:
        with session_scope(session_factory) as session:
            row = session.get(AppMeta, _ROOM_ICONS_KEY)
            icons = {} if row is None else _room_icon_map(row.value)
            if icon_value:
                icons[room_key] = icon_value
            else:
                icons.pop(room_key, None)
            _upsert(session, AppMeta, "key", _ROOM_ICONS_KEY, {"value": _dump(icons)})
        return True
    finally:
        engine.dispose()


# --- Best-effort live device-state cache (#48a) -----------------------------------------------

def save_device_state(snapshot: dict) -> bool:
    """Persist the live telemetry snapshot in SQLite AppMeta. Best-effort and SQLite-only."""
    if not _settings_enabled():
        return False
    engine = None
    try:
        engine, session_factory = init_db()
        with session_scope(session_factory) as session:
            _upsert(session, AppMeta, "key", _DEVICE_STATE_KEY, {"value": _dump(snapshot)})
        return True
    except Exception as error:
        if _is_sqlite_contention(error):
            log.warning("device-state cache save skipped, database busy")
        else:
            log.exception("device-state cache save failed")
        return False
    finally:
        if engine is not None:
            engine.dispose()


def load_device_state() -> "dict | None":
    """Load the cached live telemetry snapshot, or None when unavailable/invalid."""
    if not _settings_enabled():
        return None
    engine = None
    try:
        engine, _ = init_db()
        with Session(engine) as session:
            row = session.get(AppMeta, _DEVICE_STATE_KEY)
        if row is None:
            return None
        data = json.loads(row.value)
        return data if isinstance(data, dict) else None
    except Exception:
        log.exception("device-state cache load failed")
        return None
    finally:
        if engine is not None:
            engine.dispose()


# --- Operator DB observability (#55/#57 P6a) ----------------------------------------------------

def _sqlite_files(path: Path) -> tuple[Path, Path, Path]:
    return path, Path(f"{path}-wal"), Path(f"{path}-shm")


def _db_file_bytes(path: Path) -> int:
    """On-disk size of the SQLite DB plus its WAL/SHM sidecars (only those that exist)."""
    return sum(os.path.getsize(f) for f in _sqlite_files(path) if f.exists())


def db_stats(path=None) -> dict:
    """SQLite file growth stats for the operator: DB/WAL/SHM bytes + per-table row counts."""
    resolved = db_path() if path is None else Path(path)
    engine, _ = init_db(path)
    try:
        with Session(engine) as session:
            tables = {
                name: int(session.execute(select(func.count()).select_from(model)).scalar_one())
                for name, model in _STATS_TABLES
            }
        return {"file_bytes": _db_file_bytes(resolved), "tables": tables}
    finally:
        engine.dispose()


# --- Phase 5: audit log (#56) --------------------------------------------------------------------
# Append-only "who did what" log in the `audit` table (actor = a username | "automation:<rule>" |
# "system"). Written off the event loop, best-effort (a failed audit write must never disturb the
# action it records). Capped by row count + age so it can't grow unbounded on the home box.

AUDIT_MAX_ROWS = int(os.environ.get("HESTIA_AUDIT_MAX_ROWS", "50000"))
AUDIT_MAX_AGE_S = float(os.environ.get("HESTIA_AUDIT_MAX_AGE_DAYS", "365")) * 86400.0
# Connector tool calls have their own row cap and feed budget: a busy (or hostile) connector can
# never evict the household's history, and HESTIA_AUDIT_MAX_ROWS cannot drop the row of the call being served.
AUDIT_TOOL_CALL = "mcp_tool_call"
TOOL_CALL_MAX_ROWS = 20000
AUDIT_FEED_ROWS = 200  # the published cap of GET /api/audit


def open_audit_engine():
    """An engine for the audit log, BEST-EFFORT: returns the engine, or ``None`` (logged) on any
    init failure so a DB problem disables auditing this run rather than preventing boot — the audit
    log is observability, never a reason the house can't start."""
    try:
        engine, _ = init_db()
        return engine
    except Exception:
        log.exception("audit DB init failed — audit log disabled this run")
        return None


def append_audit(engine, *, actor, action, target=None, detail=None, result=None, ts,
                 max_rows=AUDIT_MAX_ROWS, max_age_s=AUDIT_MAX_AGE_S) -> None:
    """Append and prune one audit row in its own transaction (see :func:`append_audit_in_session`)."""
    with Session(engine) as session, session.begin():
        append_audit_in_session(session, actor=actor, action=action, target=target, detail=detail, result=result,
                                ts=ts, max_rows=max_rows, max_age_s=max_age_s)


def append_audit_in_session(session, *, actor, action, target=None, detail=None, result=None, ts,
                            max_rows=AUDIT_MAX_ROWS, max_age_s=AUDIT_MAX_AGE_S) -> None:
    """Append one audit row in the caller's transaction, then prune to the newest ``max_rows`` and drop
    anything older than ``max_age_s`` (so the table stays bounded). Connector tool calls are capped
    apart from everything else (:data:`TOOL_CALL_MAX_ROWS`)."""
    tool_call = action == AUDIT_TOOL_CALL
    same_budget = Audit.action == AUDIT_TOOL_CALL if tool_call else Audit.action.is_distinct_from(AUDIT_TOOL_CALL)
    session.add(Audit(ts=ts, actor=actor, action=action, target=target, detail=detail, result=result))
    session.flush()
    session.execute(delete(Audit).where(Audit.ts < ts - max(max_age_s, 0.0)))
    # row cap: the id at offset max_rows (newest-first) is the first to drop — delete it + older.
    oldest_kept = session.execute(
        select(Audit.id).where(same_budget).order_by(Audit.id.desc()).limit(1)
        .offset(TOOL_CALL_MAX_ROWS if tool_call else max_rows)).scalar()
    if oldest_kept is not None:
        session.execute(delete(Audit).where(same_budget, Audit.id <= oldest_kept))


def household_audit_excluded():
    """SQLite predicate keeping audit rows that do NOT reveal a ``household`` automation rule."""
    fired = Audit.actor.startswith("automation:", autoescape=True) & (Audit.detail == HOUSEHOLD_AUDIT_DETAIL)
    edited = Audit.action.in_(("automation_set", "automation_delete", AUDIT_TOOL_CALL)) & (
        Audit.detail.startswith("household ", autoescape=True)
        | Audit.detail.startswith("tool=automation_update household=1", autoescape=True)
    )
    return (fired | edited).is_not(True)


def recent_audit(engine, limit=AUDIT_FEED_ROWS, *, where=()) -> list:
    """The most recent audit rows (newest first) as plain dicts for the feed endpoint, without the
    connector tool calls (see :func:`recent_tool_calls`). ``where`` narrows them before ``limit`` counts."""
    return _audit_rows(engine, limit, Audit.action.is_distinct_from(AUDIT_TOOL_CALL), *where)


def recent_tool_calls(engine, *, actor=None, limit=AUDIT_FEED_ROWS // 4) -> list:
    """The most recent connector tool calls (newest first), only ``actor``'s own when given."""
    own = () if actor is None else (Audit.actor == actor,)
    return _audit_rows(engine, limit, Audit.action == AUDIT_TOOL_CALL, *own)


def _audit_rows(engine, limit, *where) -> list:
    with Session(engine) as session:
        rows = session.execute(select(Audit).where(*where).order_by(Audit.id.desc()).limit(limit)).scalars().all()
    return [{"id": r.id, "ts": r.ts, "actor": r.actor, "action": r.action,
             "target": r.target, "detail": r.detail, "result": r.result} for r in rows]


def _cli(argv) -> int:  # pragma: no cover - thin env-driven wrapper around export_to_json
    if argv[:1] != ["export"]:
        print("usage: python -m hestia.store_sql export", flush=True)
        return 2
    export_to_json(registry_path=os.environ.get("HESTIA_REGISTRY", "registry.json"),
                   automations_path=os.environ.get("HESTIA_AUTOMATIONS", "automations.json"))
    print("exported DB -> JSON (registry + automations; users.json left as-is)", flush=True)
    return 0


if __name__ == "__main__":  # pragma: no cover
    import sys
    raise SystemExit(_cli(sys.argv[1:]))
