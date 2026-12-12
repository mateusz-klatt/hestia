"""Alarm push registration for sessions and self-bound presence credentials."""
from __future__ import annotations

import asyncio
import time
from http import HTTPStatus

from sqlalchemy.exc import SQLAlchemyError

from . import alarm, alarm_push, api_contract, authz, store_sql, web as webmod
from .alarm_api import _access_withdrawn, _body, _fail, _json, _session_write_check
from .budget import device_token, ingress_credential
from .budget.views import BudgetAccessDenied
from .db import BudgetReceiptDeviceToken

_RATE = 10
_WINDOW = 60.0


def _authorize(request, device_id):
    if device_id is not None:
        # presence.report, or a phone that another one replaced as its person's reporter (#476)
        if (not request[device_token.ALARM_PUSH_REQUEST_KEY]
                or request[device_token.ACTOR_REQUEST_KEY] != request[webmod._USER_KEY]):
            return _fail(HTTPStatus.FORBIDDEN, "auth_forbidden")
        return None
    # The web permission middleware checks alarm.view for both session routes.
    context = request.get(webmod._SESSION_CONTEXT_KEY)
    if context is None:
        return _fail(HTTPStatus.UNAUTHORIZED, "auth_required")
    return webmod._check_core_origin(request) if context.carrier == "cookie" else None


def _device_write_check(session):
    credential = ingress_credential.bound_credential()
    ingress_credential.verify_ingress_credential(session, credential)
    store_sql.auth_session_phase(session)
    if (authz.policy_phase(session) != authz.POLICY_PHASE_LEGACY
            and not alarm.permitted(session, credential.username, alarm.PERMISSION_VIEW)):
        raise BudgetAccessDenied(HTTPStatus.FORBIDDEN)
    row = session.get(BudgetReceiptDeviceToken, credential.device_id)
    _, permissions = device_token.live_scope(session, row)
    replaced = row.presence_replaced_at is not None and authz.authorize(
        session, credential.username, alarm.PERMISSION_REPORT,
    )
    if not permissions or (alarm.PERMISSION_REPORT not in permissions and not replaced):
        raise BudgetAccessDenied(HTTPStatus.FORBIDDEN)


async def _write(actor, payload, *, registering, check):
    try:
        if registering:
            registered = await asyncio.to_thread(alarm_push.register_token, actor, payload, check=check)
            if not registered:
                return _fail(HTTPStatus.CONFLICT, "alarm_push_token_conflict")
        else:
            await asyncio.to_thread(alarm_push.unregister_install, actor, payload.device_install_id,
                                    payload.registration_id, check=check)
    except BudgetAccessDenied as exc:
        return _access_withdrawn(exc)
    except device_token.DeviceTokenError as exc:
        return _fail(exc.status, exc.code)
    except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
        return _fail(HTTPStatus.SERVICE_UNAVAILABLE, "authorization_bridge_incompatible")
    except SQLAlchemyError:
        # The database exception can contain the provider token as a bound parameter.
        return _fail(HTTPStatus.SERVICE_UNAVAILABLE, "alarm_push_unavailable")
    return _json(HTTPStatus.OK, {"ok": True})


def register(app) -> None:
    async def push_token(request):
        device_id = request.get(device_token.REQUEST_KEY)
        actor = request.get(webmod._USER_KEY)
        denied = _authorize(request, device_id)
        if denied is not None:
            return denied
        try:
            version = webmod._contract_version(request)
        except ValueError:
            return _fail(HTTPStatus.BAD_REQUEST, "contract_version_invalid")
        if version < api_contract.ALARM_PUSH_VERSION:
            return _fail(HTTPStatus.BAD_REQUEST, "contract_version_invalid")

        registering = request.method == "POST"
        model = api_contract.AlarmPushRegisterRequest if registering else api_contract.AlarmPushUnregisterRequest
        parsed, error = await _body(request, webmod._read_json_body, model)
        if error:
            return parsed
        payload = parsed.root if registering else parsed
        if payload.registration_id is not None and version < api_contract.PUSH_REGISTRATION_VERSION:
            # Before the field existed the strict DTO refused it; an older client keeps that answer.
            return _fail(HTTPStatus.BAD_REQUEST, "alarm_invalid_request")
        if device_id is not None and payload.device_install_id.lower() != device_id:
            return _fail(HTTPStatus.FORBIDDEN, "alarm_device_forbidden")
        retry = alarm.take_quota(("push-token", actor), _RATE, _WINDOW, time.time())
        if retry is not None:
            return _fail(HTTPStatus.TOO_MANY_REQUESTS, "alarm_rate_limited", retry=retry)
        check = _session_write_check(request) if device_id is None else _device_write_check
        return await _write(actor, payload, registering=registering, check=check)

    app.router.add_post(api_contract.ALARM_PUSH_PATH, push_token)
    app.router.add_delete(api_contract.ALARM_PUSH_PATH, push_token)
