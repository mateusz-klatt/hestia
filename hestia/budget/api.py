"""Default-off, owner-private stored banking data and browser-only controls."""
from __future__ import annotations

import asyncio
import base64
import contextvars
from datetime import date
import hashlib
import hmac
import logging
import os
import re
import time
from urllib.parse import urlsplit

from aiohttp import web
from pydantic import ValidationError

from .. import alarm as alarm_mod, auth, authz, store_sql
from ..api_contract import (ACCOUNT_CLOSED_VERSION, ACCOUNT_HOLDER_VERSION, BudgetAccountHolderRequest, BudgetBackgroundSelectionRequest,
                            BudgetConnectionStateRequest, BudgetCreditLimitRequest, BudgetKindRequest,
                            BudgetRefreshRequest, BudgetSelectionRequest, RECEIPT_LINK_CHECK_VERSION)
from ..db import init_db
from . import device_token, jobs
from .delegated_audit import record_delegated_read
from .config import BudgetConfigError
from .job_store import BudgetJobError, IDEMPOTENCY_KEY
from .store import BudgetStoreError
from .views import (BudgetAccessDenied, BudgetControlConflict, BudgetHTTPStore, BudgetNotFound,
                    BudgetQueryError, BudgetUsersBackendRequired)


PREFIX = "/api/budget"
_now = time.time
READS = ("connections", "accounts", "status", "transactions", "balances", "limits", "jobs")
MUTATIONS = {
    "account-selection": (BudgetSelectionRequest, "set_account_selected", "account", "account_id", "selected"),
    "account-kind": (BudgetKindRequest, "confirm_account_kind", "account", "account_id", "kind"),
    "account-credit-limit": (BudgetCreditLimitRequest, "set_account_credit_limit", "account", "account_id", "credit_limit"),
    "account-holder": (BudgetAccountHolderRequest, "set_account_holder", "account", "account_id", "holder"),
    "connection-state": (BudgetConnectionStateRequest, "set_connection_paused", "connection", "connection_id", "paused"),
    "background-selection": (BudgetBackgroundSelectionRequest, "set_connection_background", "connection",
                             "connection_id", "enabled"),
    "refresh": (BudgetRefreshRequest, "enqueue_refresh", "job", "connection_id", None),
}
JOBS_KEY = web.AppKey("budget_jobs", object)
PRIVATE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
log = logging.getLogger("hestia.budget.api")
# Delegates never read request-limit state or job history; ingress already routes these owner-only (#413).
_OWNER_ONLY_READS = frozenset({"limits", "jobs"})
_DELEGATE_MASKED_CAPABILITIES = ("account_controls", "background_selection", "consent", "refresh")
_LEGACY_ACCOUNT_OPERATIONS = frozenset({"accounts", "account-selection", "account-kind", "account-credit-limit"})
_ACCOUNT_OPERATIONS = _LEGACY_ACCOUNT_OPERATIONS | {"account-holder"}
_QUERY_FIELDS = {"accounts": {"connection_id"}, "jobs": {"connection_id"}, "balances": {"account_id"},
                 "transactions": {"account_id", "date_from", "date_to", "limit", "cursor"}}


class _Rejected(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


def _error(status, code, **extra):
    return web.json_response({"ok": False, "error": code, **extra}, status=status, headers=PRIVATE_HEADERS)


def actor_digest(username):
    payload = b"hestia/actor/v1\0" + username.encode("utf-8")
    return base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b"=").decode("ascii")


def expected_actor_matches(request, user):
    headers = getattr(request, "headers", {})
    getall = getattr(headers, "getall", None)
    values = [] if getall is None else getall("X-Hestia-Expected-Actor", [])
    if not values:
        return True
    if len(values) != 1:
        return False
    encoded = values[0]
    return len(encoded) == 43 and encoded.isascii() and hmac.compare_digest(encoded, actor_digest(user))


def request_actor(request, principal):
    """Return ``(actor, device_id)`` for a budget request (#413).

    A native ``hdt1.`` call sets the principal to the token's ledger owner, so the human caller and
    the device come from the keys the middleware stored for the verified token. A browser call's
    actor is the session user.
    """
    device_id = request.get(device_token.REQUEST_KEY)
    if device_id is None:
        return principal, None
    return request.get(device_token.ACTOR_REQUEST_KEY) or principal, device_id


def _principal(request, auth_enabled, *, allow_budget_disabled=False):
    if not allow_budget_disabled and os.environ.get("HESTIA_BUDGET_HTTP_ENABLED") != "1":
        raise _Rejected(404, "budget_disabled")
    user = request.get("hestia_user")
    if not auth_enabled() or not isinstance(user, str) or not user:
        raise _Rejected(401, "budget_not_signed_in")
    # The expected-actor guard is a browser concern: a native call's principal is the ledger owner,
    # not the human the device's actor tag names (#413).
    if request.get(device_token.REQUEST_KEY) is None and not expected_actor_matches(request, user):
        raise _Rejected(409, "budget_actor_changed")
    if os.environ.get("HESTIA_PERSIST", "json").lower() != "sqlite":
        raise BudgetUsersBackendRequired()
    return user


def _secret(session_secret):
    secret = session_secret()
    if not isinstance(secret, bytes) or not secret:
        raise BudgetConfigError("Budget HTTP requires configured authentication")
    return secret


def validate_browser_context(request, *, actor, now):
    """Verify the validated ingress browser cookie context and return original cookie bytes."""
    if "Authorization" in request.headers:
        raise _Rejected(403, "budget_browser_session_required")
    ctx = request.get("hestia_session_context")
    token = request.cookies.get("hestia_session", "")
    if (
        ctx is None
        or ctx.carrier != "cookie"
        or not isinstance(actor, str)
        or not actor
        or ctx.username != actor
        or not token
        or not hmac.compare_digest(token, ctx.raw_token)
        or now >= ctx.expiry
    ):
        raise _Rejected(401, "budget_not_signed_in")
    if ctx.session_phase == store_sql.SESSION_PHASE_V2:
        if ctx.version != 2:
            raise _Rejected(401, "budget_browser_session_upgrade_required")
        if ctx.purpose != auth.SESSION_PURPOSE_BROWSER:
            raise _Rejected(401, "budget_not_signed_in")
    elif ctx.version != 1:
        raise _Rejected(401, "budget_not_signed_in")
    return token


def _browser(request, user, secret, *, allow_same_origin_fetch=False):
    del secret
    validate_browser_context(request, actor=user, now=_now())
    origin = os.environ.get("HESTIA_BUDGET_PUBLIC_ORIGIN", "")
    try:
        parsed = urlsplit(origin)
        if (not origin.isascii() or any(char.isspace() for char in origin) or "\\" in origin
                or parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.path or parsed.query or parsed.fragment
                or (parsed.port is not None and not 1 <= parsed.port <= 65535)):
            raise ValueError
    except ValueError:
        raise BudgetConfigError("Budget HTTP requires a fixed HTTPS public origin") from None
    origins = request.headers.getall("Origin", [])
    if origins == [origin]:
        return
    # Same-origin browser GETs usually omit Origin. Fetch Metadata is set by
    # the browser; JS in a different origin cannot forge a same-origin value.
    if not (allow_same_origin_fetch and not origins
            and request.headers.getall("Sec-Fetch-Site", []) == ["same-origin"]):
        raise _Rejected(403, "budget_origin_required")


def _query(request, operation):
    allowed = _QUERY_FIELDS.get(operation, set())
    values = {}
    for key in request.query:
        if key not in allowed or len(request.query.getall(key)) != 1:
            raise BudgetQueryError()
        value = request.query[key]
        maximum = 8192 if key == "cursor" else 128
        if not value or len(value) > maximum:
            raise BudgetQueryError()
        values[key] = value
    if operation in ("transactions", "balances") and "account_id" not in values:
        raise BudgetQueryError()
    if "limit" in values:
        if not re.fullmatch(r"[0-9]{1,3}", values["limit"]) or not 1 <= int(values["limit"]) <= 200:
            raise BudgetQueryError()
        values["limit"] = int(values["limit"])
    for key in ("date_from", "date_to"):
        if key in values:
            try:
                if date.fromisoformat(values[key]).isoformat() != values[key]:
                    raise ValueError
            except ValueError:
                raise BudgetQueryError() from None
    return values


def _store(secret):
    engine, sessions = init_db()
    with sessions() as session:
        store_sql.auth_session_phase(session)
        authz.require_supported_policy_phase(session)
    if not store_sql.is_users_db_authoritative(engine):
        raise BudgetUsersBackendRequired()
    return BudgetHTTPStore(sessions, cursor_secret=secret)


def _read(principal, operation, query, secret, service, consent=False, *, actor=None, device_id=None,
          receipt_link_check=False):
    store = _store(secret)
    actor = principal if actor is None else actor
    owner = store.bind_viewer(actor, device_id=device_id, owner=principal)
    delegated = actor != owner
    if delegated and operation in _OWNER_ONLY_READS:
        raise BudgetAccessDenied(403)
    result = getattr(store, operation)(owner, **query)
    if delegated:
        if operation == "accounts":
            result = [{**account, "kind_confirmed_by": None} for account in result]
        record_delegated_read(store.sessions, owner=owner, actor=actor, operation=operation,
                              now=store.clock(), device_id=device_id)
    if operation == "connections":
        capabilities = {
            "analytics": os.environ.get("HESTIA_BUDGET_ANALYTICS_ENABLED") == "1",
            "receipt_transaction_search": os.environ.get("HESTIA_BUDGET_RECEIPTS_ENABLED") == "1",
            "stored_reads": True, "account_controls": True, "background_selection": True, "consent": consent,
            "refresh": service is not None and service.accepting,
            "background_polling": service is not None and service.accepting and service.poller}
        if delegated:
            capabilities.update(dict.fromkeys(_DELEGATE_MASKED_CAPABILITIES, False))
        result = {"connections": result, "capabilities": capabilities}
        if receipt_link_check and not delegated:
            result["receipt_link_check_failing"] = store.receipt_link_check_failing(owner)
        return result
    return {operation: result} if operation in ("accounts", "status", "limits", "jobs") else result


def _payload(operation, body):
    model = MUTATIONS[operation][0]
    missing_version = isinstance(body, dict) and "expected_version" not in body
    validated = model.model_validate({**body, "expected_version": 1} if missing_version else body)
    values = validated.model_dump()
    if missing_version:
        values["expected_version"] = None
    return values


def _write(owner, operation, values, secret):
    _, method, response_key, target, change = MUTATIONS[operation]
    if change is None:
        result = _store(secret).enqueue_refresh(owner, values[target], expected_version=values["expected_version"],
                                                idempotency_key=values["idempotency_key"],
                                                account_id=values["account_id"], operation=values["operation"])
    else:
        result = getattr(_store(secret), method)(owner, values[target], values[change],
                                                expected_version=values["expected_version"], actor=owner, origin="web")
    return {"ok": True, response_key: result}


def _idempotency_key(request):
    values = request.headers.getall("Idempotency-Key", [])
    if len(values) != 1 or not IDEMPOTENCY_KEY.fullmatch(values[0]):
        raise _Rejected(400, "budget_invalid_request")
    return values[0]


def _executor(request):
    service = request.app[JOBS_KEY].service
    if service is None or not service.accepting:
        raise _Rejected(503, "budget_refresh_unavailable")
    return service


async def _settled_thread(operation):
    """Drain the executor result across repeated cancellations before propagating one."""
    # Run in a copy of this context, so the ingress credential bound for the request reaches the store.
    worker = alarm_mod.track_quorum_write(
        asyncio.get_running_loop().run_in_executor(None, contextvars.copy_context().run, operation)
    )
    cancelled = None
    while not worker.done():
        try:
            await asyncio.wait({worker})
        except asyncio.CancelledError as exc:  # NOSONAR S7497: re-raised after the database write settles.
            cancelled = exc
    error = worker.exception()
    if error is not None:
        raise cancelled or error
    if cancelled is not None:
        raise cancelled
    return worker.result()


def _without_account_holder(account):
    return {key: value for key, value in account.items() if key != "holder"}


def _account_for(account, version, operation):
    """The account without the fields that a client of ``version`` doesn't know."""
    hidden = set()
    if operation in _LEGACY_ACCOUNT_OPERATIONS and version < ACCOUNT_HOLDER_VERSION:
        hidden.add("holder")
    if version < ACCOUNT_CLOSED_VERSION:
        hidden.add("closed")
    return {key: value for key, value in account.items() if key not in hidden}


def _failure(exc, operation, *, version=ACCOUNT_CLOSED_VERSION):
    if isinstance(exc, (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported)):
        return _error(503, "authorization_bridge_incompatible")
    if isinstance(exc, (_Rejected, device_token.DeviceTokenError)):
        return _error(exc.status, exc.code)
    if isinstance(exc, BudgetAccessDenied):
        return _error(exc.status, "budget_not_signed_in" if exc.status == 401 else "budget_forbidden")
    if isinstance(exc, BudgetControlConflict):
        current = _account_for(exc.current, version, operation) if operation in _ACCOUNT_OPERATIONS else exc.current
        return _error(409, "budget_version_conflict", current=current)
    if isinstance(exc, BudgetUsersBackendRequired):
        return _error(409, "budget_requires_sqlite_users")
    if isinstance(exc, BudgetNotFound):
        return _error(404, "budget_not_found")
    if isinstance(exc, BudgetJobError):
        return _error(exc.status, exc.code)
    if isinstance(exc, (BudgetStoreError, ValidationError)):
        return _error(400, "budget_invalid_request")
    if isinstance(exc, BudgetConfigError):
        return _error(503, "budget_unavailable")
    log.error("Budget API operation=%s exception=%s", operation, type(exc).__name__)
    return _error(500, "budget_internal_error")


def register(app, read_json_body, *, auth_enabled, session_secret, login_limiter, secure_cookie=lambda: False):
    from . import analytics_api, consent_api, gmail_api, payslip_api, receipt_api
    async def private_headers(request, response):
        if request.path == PREFIX or request.path.startswith(PREFIX + "/"):
            response.headers.update(PRIVATE_HEADERS)

    async def handle(request):
        operation = request.path.rsplit("/", 1)[-1]
        version = ACCOUNT_CLOSED_VERSION
        try:
            owner = _principal(request, auth_enabled)
            secret = _secret(session_secret)
            if operation in _ACCOUNT_OPERATIONS:
                version = analytics_api._requested_version(request)
            if request.method == "GET":
                query = _query(request, operation)
                service = request.app[JOBS_KEY].service
                actor, device_id = request_actor(request, owner)
                receipt_link_check = (operation == "connections"
                                      and analytics_api._requested_version(request) >= RECEIPT_LINK_CHECK_VERSION)
                result = await asyncio.to_thread(
                    _read, owner, operation, query, secret, service, consent_api.enabled(request.app),
                    actor=actor, device_id=device_id, receipt_link_check=receipt_link_check,
                )
                if operation == "accounts":
                    result["accounts"] = [_account_for(account, version, operation) for account in result["accounts"]]
                return web.json_response(result, headers=PRIVATE_HEADERS)
            _browser(request, owner, secret)
            refresh = operation == "refresh"
            key = _idempotency_key(request) if refresh else None
            service = _executor(request) if refresh else None
            body, error = await read_json_body(request, 16384, reject_duplicates=True)
            if error:
                return body
            values = _payload(operation, body) | ({"idempotency_key": key} if refresh else {})
            owner = _principal(request, auth_enabled)
            secret = _secret(session_secret)
            _browser(request, owner, secret)
            if refresh:
                service = _executor(request)
            result = await _settled_thread(lambda: _write(owner, operation, values, secret))
            if operation in _ACCOUNT_OPERATIONS:
                result["account"] = _account_for(result["account"], version, operation)
            if refresh and result["job"]["created"]:
                service.wake()
            return web.json_response(result, status=202 if refresh else 200, headers=PRIVATE_HEADERS)
        except Exception as exc:
            return _failure(exc, operation, version=version)

    app.on_response_prepare.append(private_headers)
    from . import household_api
    consent_api.register(app, read_json_body, auth_enabled=auth_enabled, session_secret=session_secret,
                         secure_cookie=secure_cookie)
    analytics_api.register(app, read_json_body, auth_enabled=auth_enabled, session_secret=session_secret)
    household_api.register(app, read_json_body, auth_enabled=auth_enabled, session_secret=session_secret)
    receipt_api.register(app, read_json_body, auth_enabled=auth_enabled, session_secret=session_secret,
                         login_limiter=login_limiter)
    gmail_api.register(app, read_json_body, auth_enabled=auth_enabled, session_secret=session_secret)
    payslip_api.register(app, read_json_body, auth_enabled=auth_enabled, session_secret=session_secret)
    jobs.register(app, JOBS_KEY, auth_enabled=auth_enabled)
    for operation in READS:
        app.router.add_get(PREFIX + "/" + operation, handle, allow_head=False)
    for operation in MUTATIONS:
        app.router.add_post(PREFIX + "/" + operation, handle)
