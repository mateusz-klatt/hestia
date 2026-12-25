"""HTTP routes for the away-alarm surface under ``/api/alarm``."""
from __future__ import annotations

import asyncio
import functools
import logging
import os
import re
import time
from http import HTTPStatus

from aiohttp import web
from alembic.util import CommandError
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from . import alarm as alarm_mod
from . import api_contract, auth, authz, presence_history, store_sql
from .budget import device_token, ingress_credential
from .budget.views import BudgetAccessDenied
from .proxy import _audit

log = logging.getLogger("hestia.alarm_api")

_USER_KEY = "hestia_user"
_RATE_PRESENCE_DEVICE = 60
_RATE_PRESENCE_IP = 10
_RATE_MODE = 20
_RATE_SETTINGS = 20
_RATE_ACK = 20
_RATE_ACK_ALL = 5
_RATE_UNENROLL = 20
_RATE_WITHDRAW = 20
_RATE_LEAVE_OUT = 20
_RATE_HISTORY_CONSENT = 20
_RATE_WINDOW = 60.0
_HISTORY_DAYS = 7


def _rt(request):
    from . import web as webmod
    return request.app[webmod._RT_KEY]


def _json(status: int, payload: dict) -> web.Response:
    return web.json_response(payload, status=status)


def _fail(status: int, code: str, *, retry: "int | None" = None) -> web.Response:
    response = _json(status, {"ok": False, "error": code})
    if retry is not None:
        response.headers["Retry-After"] = str(retry)
    return response


def _actor(request) -> str:
    return request.get(device_token.ACTOR_REQUEST_KEY) or request.get(_USER_KEY) or "anonymous"


def _device_id(request, actor: str) -> str:
    _ = actor
    token_id = request.get(device_token.REQUEST_KEY)
    if not token_id:
        raise ValueError("alarm_device_invalid")
    return str(token_id)


def _require_permission(request) -> "web.Response | None":
    from . import web as webmod
    if not webmod._AUTH_ENABLED:
        return _fail(HTTPStatus.UNAUTHORIZED, "auth_unauthenticated")
    permission_id = webmod._required_permission(request.method, request.path)
    token_id = request.get(device_token.REQUEST_KEY)
    if permission_id == alarm_mod.PERMISSION_REPORT:
        if not token_id:
            return _fail(HTTPStatus.UNAUTHORIZED, "auth_unauthenticated")
        scoped = request.get(device_token.PERMISSIONS_REQUEST_KEY) or frozenset()
        if permission_id not in scoped:
            return _fail(HTTPStatus.FORBIDDEN, "auth_forbidden")
        actor = _actor(request)
    else:
        if token_id:
            return _fail(HTTPStatus.FORBIDDEN, "auth_forbidden")
        actor = request.get(_USER_KEY)
        if not actor:
            return _fail(HTTPStatus.UNAUTHORIZED, "auth_unauthenticated")
    try:
        with store_sql.authorization_snapshot() as session:
            allowed = webmod._catalog_allows(session, actor, permission_id)
    except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
        return _fail(HTTPStatus.SERVICE_UNAVAILABLE, "authorization_bridge_incompatible")
    if allowed:
        return None
    return _fail(HTTPStatus.FORBIDDEN, "auth_forbidden")


async def quorum_context(engine):
    """Keep ``engine`` told about withdrawn devices for the lifetime of the HTTP service."""
    try:
        with alarm_mod.watching_quorum(engine):
            try:
                yield
            finally:
                await alarm_mod.drain_quorum_writes()
    finally:
        await engine.shutdown()


def _rt_audit(rt):
    def write(actor, action, **kw):
        if getattr(rt, "audit_engine", None) is None:
            return None
        return _audit(rt, actor, action, **kw)
    return write


def attach_engine(rt, *, recover: bool = True) -> alarm_mod.AlarmEngine:
    engine = getattr(rt, "alarm_engine", None)
    if engine is None:
        engine = alarm_mod.AlarmEngine(
            event_bus=getattr(rt, "event_bus", None),
            audit=_rt_audit(rt),
            registry=getattr(rt, "registry", None),
        )
        rt.alarm_engine = engine
    if engine.event_bus is None:
        engine.event_bus = getattr(rt, "event_bus", None)
    if engine.registry is None:
        engine.registry = getattr(rt, "registry", None)
    if engine._audit is None and getattr(rt, "audit_engine", None) is not None:
        engine._audit = _rt_audit(rt)
    if recover and not engine._recovered:
        try:
            engine.recover()
        except (OSError, SQLAlchemyError, CommandError):
            if os.environ.get("HESTIA_PERSIST", "json").lower() == "sqlite":
                raise
            log.warning("alarm database unavailable in JSON mode", exc_info=True)
    return engine


def _engine(request) -> alarm_mod.AlarmEngine:
    engine = attach_engine(_rt(request))
    if not engine._recovered:
        raise web.HTTPServiceUnavailable(
            text='{"ok": false, "error": "alarm_unavailable"}', content_type="application/json",
        )
    return engine


def _version(request) -> tuple:
    """The negotiated contract version; an invalid header reads as unversioned, like the other optional fields."""
    from . import web as webmod
    try:
        return webmod._contract_version(request)
    except ValueError:
        return (0, 0, 0)


def _status_response(payload: dict, version: tuple) -> dict:
    if version < api_contract.ALARM_MEMBERS_VERSION:
        payload.pop("uncounted_members")
        if payload["auto_idle_reason"] == alarm_mod.IDLE_MEMBER_NOT_COUNTED:
            payload["auto_idle_reason"] = alarm_mod.IDLE_LOCATION_UNKNOWN
    if version < api_contract.ALARM_IDLE_VERSION:
        payload.pop("auto_idle_reason")
    return payload


def _settings_response(payload: dict, version: tuple) -> dict:
    if version < api_contract.ALARM_DEVICES_VERSION:
        payload.pop("silent_device_threshold_s")
    return payload


def _devices_response(payload: dict, version: tuple) -> dict:
    if version < api_contract.ALARM_CREDENTIAL_VERSION:
        for device in payload["devices"]:
            del device["credential_ends_at"], device["credential_ending"]
    return payload


def _require_devices_contract(request) -> "web.Response | None":
    if _version(request) < api_contract.ALARM_DEVICES_VERSION:
        return _fail(HTTPStatus.BAD_REQUEST, "contract_version_invalid")
    return None


def _require_history_contract(request) -> "web.Response | None":
    if _version(request) < api_contract.PRESENCE_HISTORY_VERSION:
        return _fail(HTTPStatus.BAD_REQUEST, "contract_version_invalid")
    return None


def _session_write_check(request):
    """Re-check the session and its route permission after acquiring the write lock."""
    from . import web as webmod
    context = request[webmod._SESSION_CONTEXT_KEY]
    requirement = webmod._required_permission(request.method, request.path)

    def check(session) -> None:
        envelope = auth.decode_session(context.raw_token, now=webmod._now(), secret=webmod._SESSION_SECRET)
        if envelope is None:
            raise BudgetAccessDenied(HTTPStatus.UNAUTHORIZED)
        ingress_credential.verify_ingress_credential(session, ingress_credential.from_session_context(context))
        if not webmod._catalog_allows(session, context.username, requirement):
            raise BudgetAccessDenied(HTTPStatus.FORBIDDEN)

    return check


def _access_withdrawn(exc: BudgetAccessDenied) -> web.Response:
    code = "auth_unauthenticated" if exc.status == HTTPStatus.UNAUTHORIZED else "auth_forbidden"
    return _fail(exc.status, code)


def _device_route(handler):
    """Answer database and authorization outages with the documented JSON 503."""
    @functools.wraps(handler)
    async def guarded(request):
        try:
            return await handler(request)
        except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
            return _fail(HTTPStatus.SERVICE_UNAVAILABLE, "authorization_bridge_incompatible")
        except (OSError, SQLAlchemyError, CommandError):
            log.warning("alarm database unavailable", exc_info=True)
            return _fail(HTTPStatus.SERVICE_UNAVAILABLE, "alarm_unavailable")
    return guarded


async def _body(request, read_json_body, model):
    payload, err = await read_json_body(request)
    if err:
        return payload, True
    if alarm_mod.forbidden_coordinates(payload):
        return _fail(HTTPStatus.BAD_REQUEST, "alarm_coordinates_forbidden"), True
    if not isinstance(payload, dict):
        return _fail(HTTPStatus.BAD_REQUEST, "alarm_invalid_request"), True
    try:
        return model.model_validate(payload), False
    except ValidationError:
        return _fail(HTTPStatus.BAD_REQUEST, "alarm_invalid_request"), True


def register(app, read_json_body) -> None:
    @_device_route
    async def presence(request):
        denied = _require_permission(request)
        if denied is not None:
            return denied
        parsed, err = await _body(request, read_json_body, api_contract.AlarmPresenceRequest)
        if err:
            return parsed
        actor = _actor(request)
        device_id = _device_id(request, actor)
        moment = time.time()
        wait = alarm_mod.take_quota(("presence", "device", device_id), _RATE_PRESENCE_DEVICE, _RATE_WINDOW, moment)
        if wait is None:
            wait = alarm_mod.take_quota(("presence", "ip", device_token.client_ip(request)),
                                        _RATE_PRESENCE_IP, _RATE_WINDOW, moment)
        if wait is not None:
            return _fail(HTTPStatus.TOO_MANY_REQUESTS, "alarm_rate_limited", retry=wait)
        try:
            result = await _engine(request).report_presence_async(device_id, actor, parsed.state)
        except (device_token.DeviceTokenError, BudgetAccessDenied):
            return _fail(HTTPStatus.FORBIDDEN, "alarm_device_forbidden")
        except ValueError as exc:
            code = str(exc)
            if code == alarm_mod.PRESENCE_REPLACED:
                wanted = alarm_mod.replaced_code_wanted(request.headers)
                return _fail(HTTPStatus.FORBIDDEN, code if wanted else "alarm_device_forbidden")
            status = HTTPStatus.FORBIDDEN if code == "alarm_device_forbidden" else HTTPStatus.BAD_REQUEST
            return _fail(status, code)
        return _json(HTTPStatus.OK, {"ok": True, **result})

    @_device_route
    async def withdraw(request):
        device_id = request.get(device_token.REQUEST_KEY)
        if not device_id:
            return _fail(HTTPStatus.UNAUTHORIZED, "auth_unauthenticated")
        if _version(request) < api_contract.PRESENCE_WITHDRAW_VERSION:
            return _fail(HTTPStatus.BAD_REQUEST, "contract_version_invalid")
        wait = alarm_mod.take_quota(("withdraw", device_id), _RATE_WITHDRAW, _RATE_WINDOW, time.time())
        if wait is not None:
            return _fail(HTTPStatus.TOO_MANY_REQUESTS, "alarm_rate_limited", retry=wait)
        try:
            result = await _engine(request).withdraw_presence_async(device_id, _actor(request))
        except device_token.DeviceTokenError as exc:
            return _fail(exc.status, exc.code)
        except BudgetAccessDenied:  # the account was disabled meanwhile; the next request revokes the token
            return _fail(HTTPStatus.UNAUTHORIZED, "device_token_invalid")
        return _json(HTTPStatus.OK, {"ok": True, **result})

    @_device_route
    async def status(request):
        denied = _require_permission(request)
        if denied is not None:
            return denied
        # A read only: the engine's own timers settle what time has changed.
        result = await asyncio.to_thread(_engine(request).status_projection)
        return _json(HTTPStatus.OK, _status_response(result, _version(request)))

    @_device_route
    async def mode(request):
        denied = _require_permission(request)
        if denied is not None:
            return denied
        parsed, err = await _body(request, read_json_body, api_contract.AlarmModeRequest)
        if err:
            return parsed
        actor = _actor(request)
        wait = alarm_mod.take_quota(("mode", actor), _RATE_MODE, _RATE_WINDOW, time.time())
        if wait is not None:
            return _fail(HTTPStatus.TOO_MANY_REQUESTS, "alarm_rate_limited", retry=wait)
        try:
            result = _engine(request).set_mode(parsed.mode, actor, _session_write_check(request))
        except BudgetAccessDenied as exc:
            return _access_withdrawn(exc)
        except ValueError as exc:
            return _fail(HTTPStatus.BAD_REQUEST, str(exc))
        return _json(HTTPStatus.OK, {"ok": True, **result})

    @_device_route
    async def settings_get(request):
        denied = _require_permission(request)
        if denied is not None:
            return denied
        return _json(HTTPStatus.OK, _settings_response(_engine(request).get_settings(), _version(request)))

    @_device_route
    async def settings_put(request):
        denied = _require_permission(request)
        if denied is not None:
            return denied
        parsed, err = await _body(request, read_json_body, api_contract.AlarmSettingsRequest)
        if err:
            return parsed
        version = _version(request)
        body = parsed.model_dump(exclude_unset=True)
        if "silent_device_threshold_s" in body and version < api_contract.ALARM_DEVICES_VERSION:
            # Before the field existed the strict DTO refused it; an older client keeps that answer.
            return _fail(HTTPStatus.BAD_REQUEST, "alarm_invalid_request")
        actor = _actor(request)
        wait = alarm_mod.take_quota(("settings", actor), _RATE_SETTINGS, _RATE_WINDOW, time.time())
        if wait is not None:
            return _fail(HTTPStatus.TOO_MANY_REQUESTS, "alarm_rate_limited", retry=wait)
        try:
            result = _engine(request).put_settings(body, actor, _session_write_check(request))
        except BudgetAccessDenied as exc:
            return _access_withdrawn(exc)
        except ValueError as exc:
            return _fail(HTTPStatus.BAD_REQUEST, str(exc))
        return _json(HTTPStatus.OK, {"ok": True, **_settings_response(result, version)})

    @_device_route
    async def events(request):
        denied = _require_permission(request)
        if denied is not None:
            return denied
        try:
            limit = int(request.query.get("limit", "50"))
        except (TypeError, ValueError):
            return _fail(HTTPStatus.BAD_REQUEST, "alarm_page_invalid")
        try:
            result = _engine(request).list_events(
                limit=limit, cursor=request.query.get("cursor"), actor=_actor(request),
                include_fire_at=_version(request) >= api_contract.ALARM_ACK_ALL_VERSION,
            )
        except ValueError as exc:
            return _fail(HTTPStatus.BAD_REQUEST, str(exc))
        return _json(HTTPStatus.OK, result)

    @_device_route
    async def ack(request):
        denied = _require_permission(request)
        if denied is not None:
            return denied
        parsed, err = await _body(request, read_json_body, api_contract.AlarmAckRequest)
        if err:
            return parsed
        actor = _actor(request)
        wait = alarm_mod.take_quota(("ack", actor), _RATE_ACK, _RATE_WINDOW, time.time())
        if wait is not None:
            return _fail(HTTPStatus.TOO_MANY_REQUESTS, "alarm_rate_limited", retry=wait)
        engine = _engine(request)
        try:
            # The write may wait for the lock, which must not hold up the loop's alarm timers.
            result = await asyncio.to_thread(engine.ack_event, parsed.id, actor, _session_write_check(request))
        except BudgetAccessDenied as exc:
            return _access_withdrawn(exc)
        except KeyError:
            return _fail(HTTPStatus.NOT_FOUND, "alarm_event_missing")
        except ValueError as exc:
            return _fail(HTTPStatus.CONFLICT, str(exc))
        return _json(HTTPStatus.OK, {"ok": True, "event": result})

    @_device_route
    async def ack_all(request):
        denied = _require_permission(request)
        if denied is not None:
            return denied
        if _version(request) < api_contract.ALARM_ACK_ALL_VERSION:
            return _fail(HTTPStatus.BAD_REQUEST, "contract_version_invalid")
        parsed, err = await _body(request, read_json_body, api_contract.AlarmAckAllRequest)
        if err:
            return parsed
        actor = _actor(request)
        wait = alarm_mod.take_quota(("ack-all", actor), _RATE_ACK_ALL, _RATE_WINDOW, time.time())
        if wait is not None:
            return _fail(HTTPStatus.TOO_MANY_REQUESTS, "alarm_rate_limited", retry=wait)
        engine = _engine(request)
        try:
            count = await asyncio.to_thread(engine.ack_events_through, parsed.through, actor, _session_write_check(request))
        except BudgetAccessDenied as exc:
            return _access_withdrawn(exc)
        except KeyError:
            return _fail(HTTPStatus.NOT_FOUND, "alarm_event_missing")
        except ValueError as exc:
            return _fail(HTTPStatus.CONFLICT, str(exc))
        return _json(HTTPStatus.OK, {"ok": True, "acknowledged": count})

    @_device_route
    async def devices(request):
        from . import web as webmod
        if not webmod._AUTH_ENABLED:
            return _fail(HTTPStatus.UNAUTHORIZED, "auth_unauthenticated")
        if request.get(device_token.REQUEST_KEY):
            return _fail(HTTPStatus.FORBIDDEN, "auth_forbidden")
        actor = request.get(_USER_KEY)
        if not actor:
            return _fail(HTTPStatus.UNAUTHORIZED, "auth_unauthenticated")
        denied = _require_devices_contract(request)
        if denied is not None:
            return denied
        version = _version(request)
        try:
            with store_sql.authorization_snapshot() as session:
                manager = alarm_mod.manager_permitted(session, actor, alarm_mod.PERMISSION_CONTROL)
                own = (
                    not manager
                    and version >= api_contract.ALARM_OWN_DEVICES_VERSION
                    and (
                        alarm_mod.permitted(session, actor, alarm_mod.PERMISSION_VIEW)
                        or alarm_mod.permitted(session, actor, alarm_mod.PERMISSION_REPORT)
                    )
                )
        except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
            return _fail(HTTPStatus.SERVICE_UNAVAILABLE, "authorization_bridge_incompatible")
        if not manager and not own:
            return _fail(HTTPStatus.FORBIDDEN, "auth_forbidden")
        payload = (
            _engine(request).list_own_devices(actor)
            if own else _devices_response(_engine(request).list_devices(), version)
        )
        response = _json(HTTPStatus.OK, payload)
        response.headers["Cache-Control"] = "no-store"
        return response

    @_device_route
    async def unenroll(request):
        denied = _require_permission(request) or _require_devices_contract(request)
        if denied is not None:
            return denied
        parsed, err = await _body(request, read_json_body, api_contract.AlarmDeviceUnenrollRequest)
        if err:
            return parsed
        actor = _actor(request)
        wait = alarm_mod.take_quota(("unenroll", actor), _RATE_UNENROLL, _RATE_WINDOW, time.time())
        if wait is not None:
            return _fail(HTTPStatus.TOO_MANY_REQUESTS, "alarm_rate_limited", retry=wait)
        try:
            result = _engine(request).remove_device(parsed.device_id, actor, _session_write_check(request))
        except BudgetAccessDenied as exc:
            return _access_withdrawn(exc)
        except KeyError:
            return _fail(HTTPStatus.NOT_FOUND, "alarm_device_missing")
        return _json(HTTPStatus.OK, {"ok": True, **result})

    @_device_route
    async def leave_out(request):
        denied = _require_permission(request)
        if denied is not None:
            return denied
        if _version(request) < api_contract.ALARM_MEMBERS_VERSION:
            return _fail(HTTPStatus.BAD_REQUEST, "contract_version_invalid")
        parsed, err = await _body(request, read_json_body, api_contract.AlarmMemberLeaveOutRequest)
        if err:
            return parsed
        actor = _actor(request)
        wait = alarm_mod.take_quota(("leave-out", actor), _RATE_LEAVE_OUT, _RATE_WINDOW, time.time())
        if wait is not None:
            return _fail(HTTPStatus.TOO_MANY_REQUESTS, "alarm_rate_limited", retry=wait)
        try:
            result = _engine(request).leave_member_out(
                parsed.username, parsed.left_out, actor, _session_write_check(request))
        except BudgetAccessDenied as exc:
            return _access_withdrawn(exc)
        except KeyError:
            return _fail(HTTPStatus.NOT_FOUND, "alarm_member_missing")
        except ValueError as exc:
            return _fail(HTTPStatus.CONFLICT, str(exc))
        return _json(HTTPStatus.OK, {"ok": True, **result})

    @_device_route
    async def history(request):
        denied = _require_permission(request) or _require_history_contract(request)
        if denied is not None:
            return denied
        days = request.query.get("days", str(_HISTORY_DAYS))
        if re.fullmatch(r"[1-9][0-9]?", days) is None or int(days) > presence_history.RETENTION_DAYS:
            return _fail(HTTPStatus.BAD_REQUEST, "alarm_history_invalid")
        result = await asyncio.to_thread(
            presence_history.read, _engine(request)._factory, _actor(request), time.time(), int(days))
        response = _json(HTTPStatus.OK, result)
        response.headers["Cache-Control"] = "no-store"
        return response

    async def history_consent(request, change):
        denied = _require_permission(request) or _require_history_contract(request)
        if denied is not None:
            return denied
        actor = _actor(request)
        wait = alarm_mod.take_quota(("history-consent", actor), _RATE_HISTORY_CONSENT, _RATE_WINDOW, time.time())
        if wait is not None:
            return _fail(HTTPStatus.TOO_MANY_REQUESTS, "alarm_rate_limited", retry=wait)
        try:
            # The write may wait for the lock, which must not hold up the loop's alarm timers.
            since = await alarm_mod.run_quorum_write(
                change, _engine(request)._factory, actor, _session_write_check(request))
        except BudgetAccessDenied as exc:
            return _access_withdrawn(exc)
        except PermissionError:  # not in the household
            return _fail(HTTPStatus.FORBIDDEN, "auth_forbidden")
        return _json(HTTPStatus.OK, {"ok": True, "recorded_since": since})

    @_device_route
    async def history_accept(request):
        return await history_consent(request, lambda factory, actor, check: presence_history.accept(
            factory, actor, time.time, check))

    @_device_route
    async def history_withdraw(request):
        return await history_consent(request, presence_history.withdraw)

    app.router.add_get(alarm_mod.PATH_PRESENCE_HISTORY, history, allow_head=False)
    app.router.add_put(alarm_mod.PATH_PRESENCE_HISTORY_CONSENT, history_accept)
    app.router.add_delete(alarm_mod.PATH_PRESENCE_HISTORY_CONSENT, history_withdraw)
    app.router.add_post(alarm_mod.PATH_PRESENCE, presence)
    app.router.add_delete(alarm_mod.PATH_PRESENCE, withdraw)
    app.router.add_get(alarm_mod.PATH_STATUS, status, allow_head=False)
    app.router.add_put(alarm_mod.PATH_MODE, mode)
    app.router.add_get(alarm_mod.PATH_SETTINGS, settings_get, allow_head=False)
    app.router.add_put(alarm_mod.PATH_SETTINGS, settings_put)
    app.router.add_get(alarm_mod.PATH_EVENTS, events, allow_head=False)
    app.router.add_post(alarm_mod.PATH_ACK, ack)
    app.router.add_post(alarm_mod.PATH_ACK_ALL, ack_all)
    app.router.add_get(alarm_mod.PATH_DEVICES, devices, allow_head=False)
    app.router.add_post(alarm_mod.PATH_DEVICES_UNENROLL, unenroll)
    app.router.add_post(alarm_mod.PATH_MEMBERS_LEAVE_OUT, leave_out)
