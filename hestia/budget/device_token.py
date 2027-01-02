"""Receipts-scoped device tokens and one-time pairing codes.

The browser shows a pairing code once. The device shows a bearer once. The
database stores only HMAC-SHA256 digests of those secrets. Comparisons use
``hmac.compare_digest``. Nothing in this module logs a code or a bearer.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import threading
import time
import uuid

from aiohttp import web
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError

from .. import alarm, auth, authz, store_sql
from ..db import BudgetAnalyticsAudit, BudgetConnection, _is_sqlite_contention
from ..db import BudgetReceiptDeviceToken as DeviceToken
from ..db import BudgetReceiptPairCode as PairCode
from ..db import User
from . import consent_context
from .config import BudgetConfigError, _read_secret
from .ingress_credential import verify_bound_credential

FLAG = "HESTIA_BUDGET_RECEIPTS_ENABLED"
PREFIX = "/api/budget/receipts"
COOKIE = "hestia_session"
REQUEST_KEY = "hestia_device_token"
ACTOR_REQUEST_KEY = "hestia_device_actor"
PROOF_REQUEST_KEY = "hestia_device_proof"
PERMISSIONS_REQUEST_KEY = "hestia_device_permissions"
ALARM_PUSH_REQUEST_KEY = "hestia_device_alarm_push"
PAIR_PATH = PREFIX + "/device-token/pair-code"
PAIR_CANCEL_PATH = PREFIX + "/device-token/pair-code-cancel"
REDEEM_PATH = PREFIX + "/device-token/redeem"
LOGIN_PATH = PREFIX + "/device-token/login"
LIST_PATH = PREFIX + "/device-token/list"
REVOKE_PATH = PREFIX + "/device-token/revoke"
EXCHANGE_PATH = "/api/auth/device-token"
PARSE_PATH = PREFIX + "/parse-text"
CONFIRM_PATH = PREFIX + "/confirm"
LIST_RECEIPTS_PATH = PREFIX + "/list"
SEARCH_PATH = PREFIX + "/search"
TRANSACTION_SEARCH_PATH = PREFIX + "/device-token/transaction-search"
DETAIL_PATH = PREFIX + "/detail"
ATTACH_EVIDENCE_PATH = PREFIX + "/attach-evidence"
GROUP_CANDIDATES_PATH = PREFIX + "/group/candidates"
GROUP_DETAIL_PATH = PREFIX + "/device-token/group-detail"
IMAGE_PATH = PREFIX + "/image"
DELETE_PATH = PREFIX + "/delete"

WITHDRAW_PRESENCE = ("DELETE", alarm.PATH_PRESENCE)

ALLOWED = frozenset({
    ("POST", PARSE_PATH),
    ("POST", CONFIRM_PATH),
    ("POST", LIST_RECEIPTS_PATH),
    ("POST", SEARCH_PATH),
    ("POST", TRANSACTION_SEARCH_PATH),
    ("GET", DETAIL_PATH),
    ("POST", ATTACH_EVIDENCE_PATH),
    ("POST", GROUP_CANDIDATES_PATH),
    ("GET", IMAGE_PATH),
    ("POST", DELETE_PATH),
    ("POST", REVOKE_PATH),
})
NATIVE_READ_ALLOWED = frozenset({
    ("GET", "/api/budget/status"),
    ("GET", "/api/budget/analytics/monthly-budget"),
    ("GET", "/api/budget/analytics/monthly-budget/charts"),
    ("GET", "/api/budget/analytics/money"),
    ("GET", "/api/budget/analytics/transactions"),
    ("GET", "/api/budget/analytics/overview"),
    ("GET", "/api/budget/analytics/categories"),
})
NATIVE_RECEIPT_READ_ALLOWED = frozenset({("GET", GROUP_DETAIL_PATH)})
RECEIPT_READ_ROUTES = frozenset({
    ("POST", LIST_RECEIPTS_PATH),
    ("POST", SEARCH_PATH),
    ("GET", DETAIL_PATH),
    ("GET", IMAGE_PATH),
    *NATIVE_RECEIPT_READ_ALLOWED,
})
EDIT_PERMISSION = "budget.edit"
# Native budget.edit writes (#432): an hdt1 token only carries budget.edit when its exchange negotiated 0.95.0.
# The owner inbox stays owner-only and browser-only.
NATIVE_WRITE_ALLOWED = frozenset({("POST", "/api/budget/analytics/" + operation) for operation in (
    "category-create", "category-update", "category-translation-set", "category-translation-delete",
    "label-translation-set", "label-translation-delete", "translation-import", "category-colors-spread",
    "annotation", "rule-preview", "rule-save", "rule-batch-preview", "rule-batch-save", "transfer-decision",
    "spending-limit-save", "mortgage-save", "mortgage-payment-set", "month-settled", "quarantine-dismiss",
    "quarantine-dismiss-batch",
)})

PAIR_TTL = 300
MAX_ACTIVE_CODES = 3
MAX_ACTIVE_TOKENS = 5
NEW_DEVICE_LOGIN = "receipt_device_login"
DEVICE_ROTATE = "receipt_device_rotate"
DEVICE_RENEW = "receipt_device_renew"
SLIDE_TTL = 90 * 86400
HARD_TTL = 180 * 86400
SLIDE_WRITE_INTERVAL = 3600
PARSE_LIMIT = 30
PARSE_WINDOW = 60
DETAIL_LIMIT = 30
DETAIL_WINDOW = 60
REDEEM_IP_LIMIT = 10
REDEEM_GLOBAL_LIMIT = 300
REDEEM_WINDOW = 60
REDEEM_BACKOFF_AFTER = 5
_MAX_BACKOFF_EXPONENT = 5
_MAX_BUCKETS = 4096
_INSERT_ATTEMPTS = 3
_CODE_LENGTH = 8
_TOKEN_BYTES = 32
_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_CODE_TRANSLATION = str.maketrans("ILO", "110", " -")
_RULE_KEY_FILE = "HESTIA_BUDGET_RULE_KEY_FILE"
_RULE_KEY_BYTES = 32
_CODE_DOMAIN = b"hestia/budget/receipt-device-token/pair-code/v1"
_TOKEN_DOMAIN = b"hestia/budget/receipt-device-token/v1"
DEVICE_TOKEN_PREFIX = "hdt1."
_DEVICE_TOKEN_DOMAIN = b"hestia/auth/device-token/v1"
_OWNER_KEY_DOMAIN = b"hestia/auth/owner-key/v1"
_BLANK = "0" * 64
_PRIOR_INVALID = "device_token_prior_invalid"
_UUID = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
_PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_BEARER = "Bearer "
_buckets = {}
_bucket_lock = threading.Lock()


class DeviceTokenError(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code
        super().__init__(code)


def now():
    return time.time()


def receipts_enabled():
    """Read the environment directly. Callers must not go through ``receipt_api.enabled``."""
    return os.environ.get(FLAG) == "1"


def budget_http_enabled():
    return os.environ.get("HESTIA_BUDGET_HTTP_ENABLED") == "1"


def receipts_path(path):
    return isinstance(path, str) and path.startswith(PREFIX + "/")


def reset_limits():
    with _bucket_lock:
        _buckets.clear()


def client_ip(request):
    remote = getattr(request, "remote", None)
    if not isinstance(remote, str) or not remote:
        return "unknown"
    if os.environ.get(consent_context.TRUSTED_PROXY_ENV):
        try:
            return consent_context.psu_context(request).ip_address or remote
        except BudgetConfigError:
            return remote
    return remote


def _owner_eligible(session, user):
    store_sql.auth_session_phase(session)
    phase = authz.require_supported_policy_phase(session)
    return (
        user is not None
        and not user.disabled
        and (phase == authz.POLICY_PHASE_CUSTOM or user.role == "admin")
        and (phase == authz.POLICY_PHASE_LEGACY or bool(user.budget_owner))
    )


def _issued_mask(row):
    if row.issued_permissions is None:
        return authz.LEGACY_RECEIPT_PERMISSIONS if row.actor in (None, row.owner) else frozenset()
    try:
        values = json.loads(row.issued_permissions)
    except (TypeError, ValueError):
        return frozenset()
    if not isinstance(values, list) or any(
        not isinstance(value, str) or value not in authz.CATALOG for value in values
    ):
        return frozenset()
    return frozenset(values)


def presence_only(row) -> bool:
    """A credential with no budget scope at all, such as one narrowed by :meth:`DeviceTokenStore.revoke`.

    It is refused every budget route and never listed as a budget device. The legacy policy phase
    grants receipts by phase instead of by scope, so that rule has to be explicit.
    """
    return row.issued_permissions is not None and not _issued_mask(row) & authz.DEVICE_ELIGIBLE_PERMISSIONS


def _live_device_mask(issued: frozenset[str], owner_live: frozenset[str], installation_live: frozenset[str]) -> frozenset[str]:
    """Keep budget-eligible owner perms plus installation presence.report when issued and live."""
    return (issued & owner_live & authz.DEVICE_ELIGIBLE_PERMISSIONS) | (
        issued & installation_live & frozenset({alarm.PERMISSION_REPORT})
    )


def live_scope(session, row) -> tuple[frozenset[str], frozenset[str]]:
    """A modern device's stored scope, and what its person's live grants leave of it."""
    issued, actor = _issued_mask(row), row.actor or row.owner
    return issued, _live_device_mask(
        issued, authz.effective_permissions(session, actor, owner=row.owner),
        authz.effective_permissions(session, actor),
    )


def update_issued_permissions(session, row, permissions: frozenset[str], *, by_phone: bool = False) -> None:
    """Persist the scope and remove any enrollment the credential no longer authorizes.

    ``by_phone``: the phone itself asked for the scope, see :func:`alarm.unenroll_device`."""
    row.issued_permissions = json.dumps(sorted(permissions))
    if alarm.PERMISSION_REPORT not in permissions:
        alarm.unenroll_device(session, row.id, by_phone=by_phone)


def _drop_presence(session, row, moment, *, by_phone: bool) -> None:
    """Withdraw presence from ``row`` and revoke it if no permission remains."""
    remaining = _issued_mask(row) - {alarm.PERMISSION_REPORT}
    update_issued_permissions(session, row, remaining, by_phone=by_phone)
    if not remaining:
        row.revoked_at = moment


def _unused_renewal_successor(session, ended, owner, actor, moment, *, allow_presence_owner_change=False):
    """Return the live, unused, still-enrolled successor of ``ended``, if safe to rotate on retry (#643)."""
    if ended.revoked_at is not None or ended.renewed_to_id is None:
        return None
    successor = session.get(DeviceToken, ended.renewed_to_id)
    owner_ok = successor is not None and (
        successor.owner == owner
        or (allow_presence_owner_change and (
            owner == actor or (successor.owner == actor and presence_only(successor))
        ))
    )
    if (
        not owner_ok
        or (successor.actor or successor.owner) != actor
        or not alarm.device_token_live(successor, moment)
        or successor.last_used_at is not None
        or successor.presence_replaced_at is not None
        or alarm.PERMISSION_REPORT not in _issued_mask(successor)
        or not alarm.is_enrolled(session, successor.id)
    ):
        return None
    return successor


def _resolve_exchange_target(session, actor, *, self_only, budget_enabled, presence_without_budget):
    """Return ``(owner, budget_owner, live_budget_permissions)`` for :meth:`DeviceTokenStore.exchange`."""
    budget_owner = authz.resolve_budget_target(session, actor, self_only=self_only) if budget_enabled else None
    live = (
        frozenset() if budget_owner is None
        else authz.effective_permissions(session, actor, owner=budget_owner, self_only=self_only)
    )
    if presence_without_budget and budget_owner is not None and budget_owner != actor and not (
        live & authz.DEVICE_ELIGIBLE_PERMISSIONS
    ):
        # A foreign non-device grant (such as household.view alone) never exposes that owner on a presence token.
        budget_owner = None
        live = frozenset()
    if budget_owner is None:
        if not presence_without_budget:
            raise DeviceTokenError(403, "budget_forbidden")
        return actor, None, frozenset()
    return budget_owner, budget_owner, live


def _others_presence_only(row, owner):
    return (row.actor or row.owner) != owner and presence_only(row)


def _legacy_bearer_allowed(session, row):
    return (
        row.actor in (None, row.owner)
        and authz.LEGACY_RECEIPT_PERMISSIONS <= _issued_mask(row)
        and authz.has_legacy_receipt_profile(session, row.owner)
    )


def live_permissions(session, row):
    """What a device row may do right now: its issued mask cut to the live grants (#413)."""
    if row.issued_permissions is None:
        legacy = (authz.policy_phase(session) == authz.POLICY_PHASE_LEGACY
                  or _legacy_bearer_allowed(session, row))
        return authz.LEGACY_RECEIPT_PERMISSIONS if legacy else frozenset()
    actor = row.actor or row.owner
    live = _live_device_mask(
        _issued_mask(row),
        authz.effective_permissions(session, actor, owner=row.owner),
        authz.effective_permissions(session, actor),
    )
    if authz.policy_phase(session) == authz.POLICY_PHASE_LEGACY and not presence_only(row):
        return live | authz.LEGACY_RECEIPT_PERMISSIONS
    return live


def _owner_login_state(session, username):
    store_sql.auth_session_phase(session)
    phase = authz.require_supported_policy_phase(session)
    criteria = [
        User.username == username,
        User.disabled.is_(False),
        select(BudgetConnection.id).where(BudgetConnection.owner == username).exists(),
    ]
    if phase != authz.POLICY_PHASE_CUSTOM:
        criteria.append(User.role == "admin")
    if phase != authz.POLICY_PHASE_LEGACY:
        criteria.append(User.budget_owner.is_(True))
    row = session.execute(select(User.password_hash, User.credential_generation).where(*criteria)).first()
    if row is None or (
        phase != authz.POLICY_PHASE_LEGACY
        and not authz.has_legacy_receipt_profile(session, username)
    ):
        return None
    return row[0], int(row[1])


def _same(left, right):
    return hmac.compare_digest(left, right)


def _accepted(stored, digest):
    """Timing-safe HMAC check. A missing row is compared against a fixed blank digest."""
    if stored is None:
        _same(_BLANK, digest)
        return False
    return _same(stored, digest)


def ids_match(left, right):
    if (not isinstance(left, str) or not isinstance(right, str) or not left
            or not left.isascii() or not right.isascii()):
        return False
    return _same(left, right)


def _rule_key():
    root = _read_secret(os.environ.get(_RULE_KEY_FILE, ""), max_bytes=_RULE_KEY_BYTES)
    if len(root) != _RULE_KEY_BYTES:
        raise BudgetConfigError("The receipt device key must be 32 bytes")
    return root


def _mac(root, domain, value):
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=domain).derive(root)
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()


def _pairing_code():
    return "".join(_ALPHABET[byte & 31] for byte in os.urandom(_CODE_LENGTH))


def normalize_code(value):
    if not isinstance(value, str) or not value.isascii():
        return None
    folded = value.upper().translate(_CODE_TRANSLATION)
    if len(folded) != _CODE_LENGTH or any(char not in _ALPHABET for char in folded):
        return None
    return folded


def _bearer_token(value):
    if not isinstance(value, str) or len(value) > 128:
        return None
    padding = "=" * (-len(value) % 4)
    try:
        raw = base64.urlsafe_b64decode(value + padding)
    except (ValueError, UnicodeError):
        return None
    if len(raw) != _TOKEN_BYTES:
        return None
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != value:
        return None
    return value


def _modern_bearer(value):
    if not isinstance(value, str) or not value.startswith(DEVICE_TOKEN_PREFIX):
        return None
    encoded = value[len(DEVICE_TOKEN_PREFIX):]
    return value if _bearer_token(encoded) is not None else None


def _session_mac(secret, domain, value):
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=domain).derive(secret)
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()


def owner_key(secret, owner):
    digest = hmac.new(
        HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_OWNER_KEY_DOMAIN).derive(secret),
        owner.encode("utf-8"), hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _device_name(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 64 or not value.isprintable():
        return None
    return value


def _bearer(headers):
    try:
        header = headers.get("Authorization", "")
    except (AttributeError, TypeError):
        return None
    if not isinstance(header, str) or not header.startswith(_BEARER):
        return None
    token = header[len(_BEARER):]
    if not token or any(char.isspace() for char in token):
        return None
    return token


def is_modern_self_revoke(method, path, headers) -> bool:
    return (method, path) == ("POST", REVOKE_PATH) and _modern_bearer(_bearer(headers)) is not None


def receipts_route_disabled(method, path, headers, *, auth_enabled=True) -> bool:
    return (
        receipts_path(path)
        and not receipts_enabled()
        and not (auth_enabled and is_modern_self_revoke(method, path, headers))
    )


def _quota_wait(stamps, moment, window, limit, backoff_after):
    if len(stamps) >= limit:
        return max(1, math.ceil(window - (moment - stamps[0])))
    if backoff_after is not None and len(stamps) >= backoff_after:
        delay = 2 ** min(len(stamps) - backoff_after, _MAX_BACKOFF_EXPONENT)
        return math.ceil(delay - (moment - stamps[-1]))
    return 0


def _charge(keys, moment, window):
    """Reserve all quota for one request or return the largest required wait."""
    with _bucket_lock:
        stale_after = max(REDEEM_WINDOW, PARSE_WINDOW)
        for key, stamps in tuple(_buckets.items()):
            if moment - stamps[-1] >= stale_after:
                del _buckets[key]
        waits = []
        updated = {}
        available = _MAX_BUCKETS - len(_buckets)
        for key, limit, backoff_after in keys:
            if key not in _buckets:
                if available <= 0:
                    waits.append(window)
                    continue
                available -= 1
            stamps = [stamp for stamp in _buckets.get(key, ()) if moment - stamp < window]
            wait = _quota_wait(stamps, moment, window, limit, backoff_after)
            if wait > 0:
                waits.append(wait)
            else:
                updated[key] = [*stamps, moment]
        if waits:
            return max(waits)
        _buckets.update(updated)
        return None


def redeem_limited(ip, moment):
    # Charge malformed input to its source too. IPv6 privacy addresses share
    # the same /64 quota so rotating the host part cannot bypass the backoff.
    try:
        address = ipaddress.ip_address(ip)
        ip = str(ipaddress.ip_network((address, 64), strict=False)) if address.version == 6 else str(address)
    except ValueError:
        pass
    return _charge(
        ((("redeem", "ip", ip), REDEEM_IP_LIMIT, REDEEM_BACKOFF_AFTER),),
        moment, REDEEM_WINDOW,
    )


def redeem_global_limited(moment):
    """Charge the shared quota only after the request's pairing code is well formed."""
    return _charge(((("redeem", "global"), REDEEM_GLOBAL_LIMIT, None),), moment, REDEEM_WINDOW)


def parse_limited(token_id, moment):
    return _charge(((("parse", token_id), PARSE_LIMIT, None),), moment, PARSE_WINDOW)


def detail_limited(token_id, moment):
    return _charge(((("detail", token_id), DETAIL_LIMIT, None),), moment, DETAIL_WINDOW)


def json_error(decision):
    headers = dict(_PRIVATE)
    if decision.get("retry") is not None:
        headers["Retry-After"] = str(decision["retry"])
    return web.json_response(
        {"ok": False, "error": decision["code"]}, status=decision["status"], headers=headers,
    )


def disabled_response():
    return json_error({"status": 404, "code": "budget_receipts_disabled"})


def write_device_audit(session, owner, token_id, action, moment, *, actor=None, device_name=None,
                       before=None, extra=None):
    """Record device activity in the owner's budget audit."""
    details = {"actor": "device:" + token_id} if actor is None else {
        "actor": actor, "device_name": device_name, "token_id": token_id,
    }
    if extra:
        details.update(extra)
    session.add(BudgetAnalyticsAudit(
        owner=owner, subject_type="receipt_device_token", subject_id=token_id, action=action,
        before_json="null" if before is None else json.dumps(before),
        after_json=json.dumps(details), changed_at=moment,
    ))


def revoke_owner_tokens(session, owner, moment=None):
    """Invalidate the owner's device credentials and pending pairing codes together."""
    when = time.time() if moment is None else moment
    token_ids = list(session.scalars(select(DeviceToken.id).where(
        DeviceToken.owner == owner, DeviceToken.revoked_at.is_(None),
    )))
    session.execute(update(DeviceToken).where(
        DeviceToken.owner == owner, DeviceToken.revoked_at.is_(None),
    ).values(revoked_at=when))
    session.execute(update(PairCode).where(
        PairCode.owner == owner, PairCode.consumed_at.is_(None),
    ).values(consumed_at=when))
    for token_id in token_ids:
        alarm.unenroll_device(session, token_id)


def open_store(*, clock=None, session_secret=None):
    from .views import BudgetUsersBackendRequired
    from ..db import init_db

    if os.environ.get("HESTIA_PERSIST", "json").lower() != "sqlite":
        raise BudgetUsersBackendRequired()
    engine, sessions = init_db()
    with sessions() as session:
        store_sql.auth_session_phase(session)
        authz.require_supported_policy_phase(session)
    if not store_sql.is_users_db_authoritative(engine):
        raise BudgetUsersBackendRequired()
    if session_secret is None:
        session_secret = os.environ.get("HESTIA_SESSION_SECRET", "").encode("utf-8")
    return DeviceTokenStore(sessions, clock=clock or now, session_secret=session_secret)


def live_session(token, moment, secret) -> bool:
    """``True`` iff ``token`` is a session envelope that is still live (#408).

    An unexpired v2 envelope whose ``jti`` is on the revocation deny-list is treated exactly like an
    expired one, so no budget response tells a revoked bearer apart from a dead one. An unsupported
    phase cannot read the deny-list; the envelope then counts as live and the later gates answer 503.
    """
    envelope = auth.decode_session(token, now=moment, secret=secret)
    if envelope is None:
        return False
    try:
        return not store_sql.load_auth_state(envelope.username, jti=envelope.jti).revoked
    except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
        return True


def _route_permissions(route):
    """Permissions a device must hold right now for this route to be accepted, or to renew its lease."""
    if route in NATIVE_WRITE_ALLOWED:
        return frozenset({"budget.view", EDIT_PERMISSION})
    if route in NATIVE_READ_ALLOWED:
        return frozenset({"budget.view"})
    if route in alarm.DEVICE_TOKEN_ROUTES:
        return frozenset({alarm.PERMISSION_REPORT})
    return frozenset()


def _permits(permissions, required, receipts):
    """Whether a device may use a route. A receipts route, whose own rules are the store's, needs some budget scope."""
    return required <= set(permissions) and (
        not receipts or not authz.DEVICE_ELIGIBLE_PERMISSIONS.isdisjoint(permissions)
    )


def decide(method, path, headers, cookies, secret, moment, *, clock=None):
    """Classify a bearer without logging it.

    ``moment`` is the ingress time. ``clock`` gives the current time once the renewal lock is held, so a
    token that expired while waiting for it is refused, not renewed (#432).

    Login sessions pass through to the web session policy. Database errors propagate to the caller.
    Device-shaped credentials are restricted to allowlisted budget and alarm routes.
    """
    from ..api_contract import ALARM_PUSH_PATH
    from .views import BudgetUsersBackendRequired

    receipts = receipts_path(path)
    try:
        has_cookie = "Cookie" in headers or COOKIE in cookies
        has_authorization = "Authorization" in headers
    except TypeError:
        return {"action": "pass"}
    token = _bearer(headers)
    device_shaped = _modern_bearer(token) is not None or _bearer_token(token) is not None
    if (receipts or device_shaped) and has_cookie and has_authorization:
        return {"action": "response", "status": 400, "code": "budget_auth_ambiguous"}
    if receipts and not budget_http_enabled() and not is_modern_self_revoke(method, path, headers):
        return {"action": "response", "status": 404, "code": "budget_disabled"}
    if token is None:
        return {"action": "pass"}
    if live_session(token, moment, secret):
        return {"action": "pass"}
    modern = _modern_bearer(token) is not None
    route = method, path
    required = _route_permissions(route)
    # Giving up access (#408, #483) works whatever grants are left, and renews no lease.
    giving_up = path == REVOKE_PATH or route == WITHDRAW_PRESENCE
    presence_binding = path == ALARM_PUSH_PATH and method in {"POST", "DELETE"}
    native_receipt_read = route in NATIVE_RECEIPT_READ_ALLOWED
    allow = (
        route in ALLOWED
        or (modern and (route in alarm.DEVICE_TOKEN_ROUTES or route == WITHDRAW_PRESENCE or presence_binding))
        or (modern and (route in NATIVE_READ_ALLOWED or native_receipt_read or route in NATIVE_WRITE_ALLOWED))
    )
    if not modern and _bearer_token(token) is None:
        if route in ALLOWED or native_receipt_read:
            return {"action": "response", "status": 401, "code": "device_token_invalid"}
        return {"action": "pass"}
    if not allow:
        return {"action": "response", "status": 403, "code": "budget_forbidden"}
    try:
        found = open_store(clock=clock or (lambda: moment), session_secret=secret).identify(
            token, slide=not giving_up, require_profile=not giving_up, required=required,
            receipts=receipts, opportunistic_write=route in RECEIPT_READ_ROUTES,
        )
    except (authz.PolicyPhaseUnsupported, store_sql.SessionPhaseUnsupported):
        return {"action": "response", "status": 503, "code": "authorization_bridge_incompatible"}
    except (BudgetUsersBackendRequired, BudgetConfigError):
        found = {"status": "unknown"}
    if found.get("status") == "unknown":
        return {"action": "response", "status": 401, "code": "device_token_invalid"}
    if (route == ("POST", alarm.PATH_PRESENCE) and found.get("presence_replaced")
            and found.get("status") in ("ok", "revoked") and alarm.PERMISSION_REPORT not in found.get("permissions", ())
            and alarm.replaced_code_wanted(headers)):
        return {"action": "response", "status": 403, "code": alarm.PRESENCE_REPLACED}
    if found.get("status") == "forbidden":
        return {"action": "response", "status": 403, "code": "budget_forbidden"}
    if found.get("status") == "revoked" and path != REVOKE_PATH:
        return {"action": "response", "status": 401, "code": "device_token_revoked"}
    if found.get("status") == "expired":
        return {"action": "response", "status": 401, "code": "device_token_expired"}
    if found.get("status") not in ("ok", "revoked") or not found.get("owner") or not found.get("token_id"):
        return {"action": "response", "status": 401, "code": "device_token_invalid"}
    if path != REVOKE_PATH and not _permits(found.get("permissions", ()), required, receipts):
        return {"action": "response", "status": 403, "code": "budget_forbidden"}
    return {
        "action": "accept", "owner": found["owner"], "actor": found["actor"],
        "token_id": found["token_id"], "permissions": found.get("permissions", ()),
        "credential_hmac": found.get("credential_hmac"), "alarm_push": found.get("alarm_push", False),
    }


def _insert_unique(session, factory):
    error = None
    for _attempt in range(_INSERT_ATTEMPTS):
        row = factory()
        try:
            with session.begin_nested():
                session.add(row)
                session.flush()
        except IntegrityError as exc:
            error = exc
            continue
        return row
    raise DeviceTokenError(503, "budget_unavailable") from error


class DeviceTokenStore:
    def __init__(self, sessions, *, clock, session_secret=b""):
        self.sessions = sessions
        self.clock = clock
        self.session_secret = session_secret

    @contextmanager
    def _transaction(self):
        from sqlalchemy import text
        with self.sessions.begin() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            yield session

    def _moment(self):
        moment = self.clock()
        if type(moment) not in (int, float) or not math.isfinite(moment) or moment < 0:
            raise DeviceTokenError(503, "budget_unavailable")
        return float(moment)

    def _require_owner(self, session, owner):
        verify_bound_credential(session)  # a revoked session is 401 before the 403 owner gate
        user = session.get(User, owner)
        if not _owner_eligible(session, user):
            raise DeviceTokenError(403, "budget_forbidden")
        return user

    def _owner_ok(self, session, owner):
        return _owner_eligible(session, session.get(User, owner))

    def _require_legacy_receipts(self, session, owner):
        self._require_owner(session, owner)
        if (authz.policy_phase(session) != authz.POLICY_PHASE_LEGACY
                and not authz.has_legacy_receipt_profile(session, owner)):
            raise DeviceTokenError(403, "budget_forbidden")

    def issue_code(self, owner):
        root = _rule_key()
        with self._transaction() as session:
            self._require_legacy_receipts(session, owner)
            moment = self._moment()
            active = session.scalar(select(func.count()).select_from(PairCode).where(
                PairCode.owner == owner, PairCode.consumed_at.is_(None), PairCode.expires_at > moment,
            ))
            if active >= MAX_ACTIVE_CODES:
                raise DeviceTokenError(409, "device_pair_limit")
            issued = {}

            def factory():
                code = _pairing_code()
                issued["code"] = code
                return PairCode(
                    id=str(uuid.uuid4()), owner=owner, code_hmac=_mac(root, _CODE_DOMAIN, code),
                    created_at=moment, expires_at=moment + PAIR_TTL, consumed_at=None,
                )

            row = _insert_unique(session, factory)
            code = issued["code"]
            return {"code_id": row.id, "code": code, "expires_at": row.expires_at,
                    "qr_payload": "hestia-pair:" + code}

    def cancel_code(self, owner, code_id):
        with self._transaction() as session:
            self._require_owner(session, owner)
            moment = self._moment()
            session.execute(update(PairCode).where(
                PairCode.id == code_id, PairCode.owner == owner,
                PairCode.consumed_at.is_(None), PairCode.expires_at > moment,
            ).values(consumed_at=moment))
        return {"ok": True}

    def login(self, username, password, name):
        with self.sessions() as session:
            state = _owner_login_state(session, username)
        stored = None if state is None else state[0]
        # Every valid-shaped attempt does one scrypt. Ineligible users take the
        # same dummy-hash path as unknown users, even with a correct password.
        if not auth.authenticate(username, password, {username: stored}):
            return None
        with self._transaction() as session:
            # Recheck under the same write lock used for account mutations. A
            # password reset, generation bump, or demotion during scrypt cannot issue a new token.
            if _owner_login_state(session, username) != state:
                return None
            return self._issue_token(session, username, name, self._moment(), _rule_key(), rotate=True)

    def redeem(self, code, device_name):
        normalized = normalize_code(code)
        name = _device_name(device_name)
        if normalized is None or name is None:
            return None
        root = _rule_key()
        digest = _mac(root, _CODE_DOMAIN, normalized)
        with self._transaction() as session:
            store_sql.auth_session_phase(session)
            phase = authz.require_supported_policy_phase(session)
            moment = self._moment()
            conditions = [
                PairCode.code_hmac == digest,
                PairCode.consumed_at.is_(None),
                PairCode.expires_at > moment,
                User.disabled.is_(False),
            ]
            if phase != authz.POLICY_PHASE_CUSTOM:
                conditions.append(User.role == "admin")
            if phase != authz.POLICY_PHASE_LEGACY:
                conditions.append(User.budget_owner.is_(True))
            row = session.scalar(select(PairCode).join(User, PairCode.owner == User.username).where(*conditions))
            if not _accepted(None if row is None else row.code_hmac, digest):
                return None
            if (phase != authz.POLICY_PHASE_LEGACY
                    and not authz.has_legacy_receipt_profile(session, row.owner)):
                return None
            row.consumed_at = moment
            return self._issue_token(session, row.owner, name, moment, root)

    def _make_token_room(self, session, owner, name, moment, *, rotate):
        self_slot = or_(DeviceToken.actor == owner, DeviceToken.actor.is_(None))
        rotated = False
        if rotate:
            # A name alone is not proof of an earlier new-device alert.
            # Unaudited and expired credentials must still produce an alert.
            # A phone cut down to presence is no budget device, so a login never replaces it (#476).
            replacing = next((row for row in session.scalars(select(DeviceToken).where(
                DeviceToken.owner == owner, DeviceToken.device_name == name, self_slot,
                DeviceToken.revoked_at.is_(None),
                DeviceToken.expires_at > moment, DeviceToken.hard_expires_at > moment,
            ).order_by(DeviceToken.created_at.desc(), DeviceToken.id.desc())) if not presence_only(row)), None)
            # Only the token actually being replaced decides whether this is a
            # rotation: an older password-login sibling must not hide the alert.
            rotated = replacing is not None and session.scalar(select(BudgetAnalyticsAudit.id).where(
                BudgetAnalyticsAudit.owner == owner,
                BudgetAnalyticsAudit.subject_id == replacing.id,
                BudgetAnalyticsAudit.subject_type == "receipt_device_token",
                BudgetAnalyticsAudit.action == NEW_DEVICE_LOGIN,
            ).limit(1)) is not None
            if replacing is None:
                if len(self._budget_slots(session, owner, self_slot, moment)) >= MAX_ACTIVE_TOKENS:
                    raise DeviceTokenError(409, "device_token_limit_reached")
            else:
                alarm.unenroll_device(session, replacing.id, by_phone=True)  # it signs in again without presence
                replacing.revoked_at = moment
        for row in self._budget_slots(session, owner, self_slot, moment)[MAX_ACTIVE_TOKENS - 1:]:
            alarm.unenroll_device(session, row.id)
            row.revoked_at = moment
        return rotated

    @staticmethod
    def _budget_slots(session, owner, self_slot, moment):
        """The owner's live budget devices, most recently used first. One cut down to presence takes no slot, as in
        the native exchange, so a legacy pairing never evicts a reporting phone."""
        return [row for row in session.scalars(select(DeviceToken).where(
            DeviceToken.owner == owner, self_slot, DeviceToken.revoked_at.is_(None),
            DeviceToken.expires_at > moment, DeviceToken.hard_expires_at > moment,
        ).order_by(func.coalesce(DeviceToken.last_used_at, DeviceToken.created_at).desc(),
                   DeviceToken.created_at.desc(), DeviceToken.id)) if not presence_only(row)]

    def _issue_token(self, session, owner, name, moment, root, *, rotate=False):
        rotated = self._make_token_room(session, owner, name, moment, rotate=rotate)
        issued = {}

        def factory():
            token = base64.urlsafe_b64encode(os.urandom(_TOKEN_BYTES)).rstrip(b"=").decode("ascii")
            issued["token"] = token
            return DeviceToken(
                id=str(uuid.uuid4()), owner=owner, actor=owner, device_name=name,
                token_hmac=_mac(root, _TOKEN_DOMAIN, token),
                created_at=moment, expires_at=moment + SLIDE_TTL, hard_expires_at=moment + HARD_TTL,
                sliding_written_at=moment, last_used_at=None, revoked_at=None,
            )

        row = _insert_unique(session, factory)
        write_device_audit(session, owner, row.id, NEW_DEVICE_LOGIN, moment)
        if rotated:
            write_device_audit(session, owner, row.id, DEVICE_ROTATE, moment)
        expires_at = datetime.fromtimestamp(row.expires_at, timezone.utc).isoformat(timespec="seconds")
        return {"token": issued["token"], "token_id": row.id, "scope": "receipts", "expires_at": expires_at}

    def exchange(self, actor, name, prior_token=None, *, generation, jti=None, session_expires_at=None,
                 delegated=False, edit=False, presence_opt_in=False, renew=False, retry_renewal=False,
                 extend_hard_ttl=False, presence_without_budget=False, budget_enabled=True):
        """Issue or rotate a device token for a native session.

        ``delegated`` is set only when the exchange request negotiated 0.87.0 (#413). Without it a
        delegate gets the pre-0.87.0 projection (receipts scope; ``budget.view`` and
        ``budget.receipts.match`` stay self-only), because older clients require every issued
        permission to appear in their unversioned capabilities. ``edit`` is set only when the request
        negotiated 0.95.0 (#432): without it no token, the owner's own included, carries
        ``budget.edit``. Rotation never widens either way.

        A session without a ``jti`` cannot be revoked by logout, so it never yields ``budget.edit``.
        ``session_expires_at`` is the native session's expiry, compared with the clock under the lock.

        After an owner's :meth:`revoke`, a member's session from before it can rotate a live token but
        gets no new one: the signed-in phone would otherwise undo the revoke by itself. A new token that reports
        presence is refused after a revoke by any budget owner, because presence belongs to no ledger.

        ``renew`` is set only when the request negotiated 0.115.0 (#606). A ``prior_token`` that has ended or was
        revoked is then not refused. It says which phone is asking, and the phone gets a new token. If its presence was
        withdrawn or the token revoked, the new one doesn't report presence. It never gives more than the session alone.
        Only the first renewal can carry ``presence.report`` over, because the ended token loses it then. Without
        ``presence_opt_in`` the phone ends its reporting, as in a rotation.

        ``retry_renewal`` is set only when the request negotiated 0.126.0 (#643). When an ended, unrevoked
        ``prior_token`` is sent again and its ``renewed_to_id`` successor is still live, unused, and enrolled, the
        successor is rotated in place instead of issuing a second device without ``presence.report``. A direct live
        rotation of the successor clears ``renewed_to_id``. An ended presence-only phone calling without
        ``presence_opt_in`` also drops its enrollment before answering 403 ``budget_forbidden``.

        ``extend_hard_ttl`` is set only when the request negotiated 0.129.0 (#552). Rotating a live credential
        together with a verified native session (that does not predate an owner's revoke) starts its 180-day hard
        limit anew from the renewal time (nothing of the old term is added) and records the old and new end dates
        in the device audit under ``receipt_device_renew`` (leaving the owner's "new device" alert visible).
        """
        result = self._exchange(
            actor, name, prior_token, generation=generation, jti=jti, session_expires_at=session_expires_at,
            delegated=delegated, edit=edit, presence_opt_in=presence_opt_in, renew=renew, retry_renewal=retry_renewal,
            extend_hard_ttl=extend_hard_ttl, presence_without_budget=presence_without_budget,
            budget_enabled=budget_enabled,
        )
        if result is None:
            raise DeviceTokenError(403, "budget_forbidden")
        return result

    def _end_prior_presence(self, session, prior_token, owner, actor, moment, *, allow_presence_owner_change=False):
        """Drop presence from an ended credential (or its unused successor) when opting out with no budget scope."""
        try:
            previous = self._prior_device(
                session, prior_token, owner, actor, allow_presence_owner_change=allow_presence_owner_change,
            )
        except DeviceTokenError:
            return
        if alarm.device_token_live(previous, moment) or previous.revoked_at is not None:
            return
        successor = _unused_renewal_successor(
            session, previous, owner, actor, moment, allow_presence_owner_change=allow_presence_owner_change,
        )
        target = successor if successor is not None else previous
        if alarm.PERMISSION_REPORT in _issued_mask(target) or alarm.is_enrolled(session, target.id):
            _drop_presence(session, target, moment, by_phone=True)
            if successor is not None:
                previous.renewed_to_id = None

    def _classify_prior_exchange(self, session, prior_token, *, owner, actor, moment, issued,
                                 renew, retry_renewal, barred, presence_without_budget, presence_opt_in=True):
        if prior_token is None:
            return None, None, None, issued
        try:
            previous = self._prior_device(
                session, prior_token, owner, actor, allow_presence_owner_change=presence_without_budget,
            )
        except DeviceTokenError:
            if not (renew and retry_renewal and presence_without_budget and not presence_opt_in):
                raise
            # Ended delegated token whose lost renewal created an actor-owned presence-only successor (vesta#205).
            row, digest = self._lookup_prior_row(session, prior_token)
            if (
                not _accepted(None if row is None else row.token_hmac, digest)
                or (row.actor or row.owner) != actor
                or alarm.device_token_live(row, moment)
            ):
                raise
            successor = _unused_renewal_successor(
                session, row, owner, actor, moment, allow_presence_owner_change=True,
            )
            if successor is None or not (successor.owner == actor and presence_only(successor)):
                raise
            return successor, None, row, frozenset()
        if alarm.device_token_live(previous, moment):
            return previous, None, None, issued
        if not renew:
            raise DeviceTokenError(409, _PRIOR_INVALID)
        if previous.revoked_at is None and alarm.PERMISSION_REPORT in _issued_mask(previous):
            return None, previous, None, issued
        if retry_renewal and (not barred or (presence_without_budget and not presence_opt_in)):
            successor = _unused_renewal_successor(
                session, previous, owner, actor, moment, allow_presence_owner_change=presence_without_budget,
            )
            if successor is not None:
                return successor, None, previous, frozenset() if barred else issued
        return None, None, None, issued - {alarm.PERMISSION_REPORT}

    @staticmethod
    def _narrow_prior_issued(issued, previous, *, barred):
        # Migrating a token from before stored scopes can widen it, so it counts as a new one.
        if barred and (previous is None or previous.issued_permissions is None):
            raise DeviceTokenError(401, "native_session_required")
        if previous is None:
            return issued
        if previous.issued_permissions is not None:
            return issued & _issued_mask(previous)
        # A token from before stored scopes never allowed budget.edit (#432) or presence (#476).
        return issued - (authz.DELEGABLE_FROM_0_95 | {alarm.PERMISSION_REPORT})

    @staticmethod
    def _check_exchange_limits(session, *, owner, actor, moment, previous, issued):
        if previous is not None:
            return
        devices = session.scalars(select(DeviceToken).where(
            func.coalesce(DeviceToken.actor, DeviceToken.owner) == actor, DeviceToken.revoked_at.is_(None),
            DeviceToken.expires_at > moment, DeviceToken.hard_expires_at > moment,
        )).all()
        # Budget and presence are limited apart, so a device cut down to presence takes no budget slot. A revoke,
        # which cuts it down, is never refused: a device with both already counts for both. A person may have
        # several reporting phones: any one away makes them away. A rotation never widens presence.
        budget = sum(row.owner == owner and not presence_only(row) for row in devices)
        presence = sum(alarm.PERMISSION_REPORT in _issued_mask(row) for row in devices)
        gains_budget = bool(issued & authz.DEVICE_ELIGIBLE_PERMISSIONS)
        gains_presence = alarm.PERMISSION_REPORT in issued
        if (gains_budget and budget >= MAX_ACTIVE_TOKENS) or (gains_presence and presence >= MAX_ACTIVE_TOKENS):
            raise DeviceTokenError(409, "device_token_limit_reached")

    @staticmethod
    def _rebind_rotated_owner(session, previous, *, target_owner, actor, digest, moment):
        old_owner = previous.owner
        old_hmac = previous.token_hmac
        old_revoked_at = previous.owner_revoked_at
        previous.token_hmac = digest
        if old_owner == target_owner:
            return
        previous.owner = target_owner
        if old_revoked_at is None:
            return
        previous.owner_revoked_at = None
        session.flush()
        _insert_unique(session, lambda: DeviceToken(
            id=str(uuid.uuid4()), owner=old_owner, actor=actor, device_name=previous.device_name,
            token_hmac=old_hmac, issued_permissions="[]",
            created_at=previous.created_at,
            expires_at=min(previous.expires_at, previous.hard_expires_at),
            hard_expires_at=previous.hard_expires_at,
            sliding_written_at=previous.sliding_written_at,
            last_used_at=previous.last_used_at,
            revoked_at=moment, owner_revoked_at=old_revoked_at,
        ))

    def _rotate_existing_token(self, session, previous, *, owner, target_owner, actor, name, digest, issued,
                               moment, ended_retry, presence_opt_in, extend_hard_ttl, barred, session_expires_at):
        if ended_retry is None:
            session.execute(
                update(DeviceToken).where(DeviceToken.renewed_to_id == previous.id).values(renewed_to_id=None)
            )
        elif not presence_opt_in:
            ended_retry.renewed_to_id = None
        old_hard_expires_at = previous.hard_expires_at
        barred_previous = barred or (
            previous.owner != owner
            and self._signed_in_before_revoke(session, previous.owner, actor, session_expires_at)
        ) or (
            # A phone that reports presence can have moved to another ledger, away from the revoke (#721).
            alarm.PERMISSION_REPORT in issued
            and self._signed_in_before_revoke(session, None, actor, session_expires_at)
        )
        previous.actor = actor
        previous.device_name = name
        self._rebind_rotated_owner(
            session, previous, target_owner=target_owner, actor=actor, digest=digest, moment=moment,
        )
        update_issued_permissions(
            session, previous, issued, by_phone=not (ended_retry is not None and presence_opt_in),
        )
        # A retry of a lost answer (``ended_retry``) proves an ended token, not a live one, so it moves no limit (#736).
        renew_hard_ttl = extend_hard_ttl and ended_retry is None and not barred_previous
        if renew_hard_ttl:
            previous.hard_expires_at = moment + HARD_TTL
        previous.expires_at = min(moment + SLIDE_TTL, previous.hard_expires_at)
        previous.sliding_written_at = moment
        previous.last_used_at = None
        if renew_hard_ttl and not presence_only(previous):
            write_device_audit(
                session, previous.owner, previous.id, DEVICE_RENEW, moment,
                actor=actor, device_name=name,
                before={"hard_expires_at": old_hard_expires_at},
                extra={
                    "hard_expires_at": previous.hard_expires_at,
                    "expires_at": previous.expires_at,
                    "renewed": True,
                },
            )
        return previous

    def _require_exchange_session(self, session, actor, *, generation, session_expires_at, jti):
        if store_sql.auth_session_phase(session) != store_sql.SESSION_PHASE_V2:
            raise DeviceTokenError(401, "native_session_required")
        authz.require_supported_policy_phase(session)
        moment = self._moment()
        actor_row = session.get(User, actor)
        # Under the issuance lock: a session expired, logged out (#408) or bumped since ingress issues nothing.
        if (
            (actor_row is not None and actor_row.credential_generation != generation)
            or (session_expires_at is not None and moment >= session_expires_at)
            or store_sql.is_session_revoked(session, jti)
        ):
            raise DeviceTokenError(401, "native_session_required")
        if actor_row is None or actor_row.disabled:
            raise DeviceTokenError(403, "budget_forbidden")
        return moment

    def _exchange(self, actor, name, prior_token=None, *, generation, jti=None, session_expires_at=None,
                  delegated=False, edit=False, presence_opt_in=False, renew=False, retry_renewal=False,
                  extend_hard_ttl=False, presence_without_budget=False, budget_enabled=True):
        retry_renewal = renew and retry_renewal
        edit = edit and jti is not None
        self_only = (frozenset() if delegated else authz.DELEGABLE_FROM_0_87) | (
            frozenset() if edit else authz.DELEGABLE_FROM_0_95
        )
        name = _device_name(name)
        if name is None or not self.session_secret:
            raise DeviceTokenError(400, "budget_invalid_request")
        with self._transaction() as session:
            moment = self._require_exchange_session(
                session, actor, generation=generation, session_expires_at=session_expires_at, jti=jti,
            )
            owner, budget_owner, live = _resolve_exchange_target(
                session, actor, self_only=self_only, budget_enabled=budget_enabled,
                presence_without_budget=presence_without_budget,
            )
            installation = authz.effective_permissions(session, actor)
            issued = (live & authz.DEVICE_ELIGIBLE_PERMISSIONS) - (frozenset() if edit else authz.DELEGABLE_FROM_0_95)
            if presence_opt_in and alarm.PERMISSION_REPORT in installation:
                issued |= frozenset({alarm.PERMISSION_REPORT})
            barred = self._signed_in_before_revoke(session, owner, actor, session_expires_at)
            if not issued:
                if retry_renewal and not presence_opt_in and prior_token is not None and not barred:
                    self._end_prior_presence(
                        session, prior_token, owner, actor, moment,
                        allow_presence_owner_change=presence_without_budget,
                    )
                    return None
                raise DeviceTokenError(403, "budget_forbidden")
            previous, ended, ended_retry, issued = self._classify_prior_exchange(
                session, prior_token, owner=owner, actor=actor, moment=moment, issued=issued,
                renew=renew, retry_renewal=retry_renewal, barred=barred,
                presence_without_budget=presence_without_budget, presence_opt_in=presence_opt_in,
            )
            issued = self._narrow_prior_issued(issued, previous, barred=barred)
            if (
                previous is None and alarm.PERMISSION_REPORT in issued
                and self._signed_in_before_revoke(session, None, actor, session_expires_at)
            ):
                # Presence belongs to no ledger, so a new reporting phone needs a sign-in from after any revoke (#736).
                raise DeviceTokenError(401, "native_session_required")
            if not issued:
                if ended_retry is not None and not presence_opt_in:
                    _drop_presence(session, previous, moment, by_phone=True)
                    ended_retry.renewed_to_id = None
                    return None
                raise DeviceTokenError(403, "budget_forbidden")
            self._check_exchange_limits(
                session, owner=owner, actor=actor, moment=moment, previous=previous, issued=issued,
            )
            token = DEVICE_TOKEN_PREFIX + base64.urlsafe_b64encode(os.urandom(_TOKEN_BYTES)).rstrip(b"=").decode("ascii")
            digest = _session_mac(self.session_secret, _DEVICE_TOKEN_DOMAIN, token)
            target_owner = (
                actor if (presence_without_budget and not (issued & authz.DEVICE_ELIGIBLE_PERMISSIONS)) else owner
            )
            row = (
                self._rotate_existing_token(
                    session, previous, owner=owner, target_owner=target_owner, actor=actor, name=name,
                    digest=digest, issued=issued, moment=moment, ended_retry=ended_retry,
                    presence_opt_in=presence_opt_in, extend_hard_ttl=extend_hard_ttl,
                    barred=barred, session_expires_at=session_expires_at,
                )
                if previous is not None
                else self._insert_exchanged_token(
                    session, owner=owner, budget_owner=budget_owner, actor=actor, name=name,
                    digest=digest, issued=issued, moment=moment,
                )
            )
            self._finalize_exchange_presence(session, row, ended, issued=issued, presence_opt_in=presence_opt_in)
            expires_at = datetime.fromtimestamp(row.expires_at, timezone.utc).isoformat(timespec="seconds")
            return {
                "token": token, "token_id": row.id,
                "scope": "device" if "budget.view" in issued else "receipts",
                "actor": actor, "owner": row.owner, "owner_key": owner_key(self.session_secret, row.owner),
                "issued_permissions": sorted(issued), "expires_at": expires_at,
            }

    @staticmethod
    def _insert_exchanged_token(session, *, owner, budget_owner, actor, name, digest, issued, moment):
        encoded_permissions = json.dumps(sorted(issued))
        row = _insert_unique(session, lambda: DeviceToken(
            id=str(uuid.uuid4()), owner=owner, actor=actor, device_name=name,
            token_hmac=digest, issued_permissions=encoded_permissions,
            created_at=moment, expires_at=moment + SLIDE_TTL, hard_expires_at=moment + HARD_TTL,
            sliding_written_at=moment, last_used_at=None, revoked_at=None,
        ))
        if budget_owner is not None and not presence_only(row):
            write_device_audit(session, owner, row.id, NEW_DEVICE_LOGIN, moment, actor=actor, device_name=name)
        return row

    @staticmethod
    def _finalize_exchange_presence(session, row, ended, *, issued, presence_opt_in):
        if alarm.PERMISSION_REPORT in issued:
            alarm.enroll_device(session, row.actor or row.owner, row.id)
        if ended is not None:
            if alarm.PERMISSION_REPORT in issued:
                ended.renewed_to_id = row.id
            # From now on the ended token must not bring this phone back, because it may be removed any time.
            update_issued_permissions(
                session, ended, _issued_mask(ended) - {alarm.PERMISSION_REPORT}, by_phone=not presence_opt_in,
            )

    def _lookup_prior_row(self, session, prior_token):
        modern = _modern_bearer(prior_token) is not None
        legacy = _bearer_token(prior_token)
        if not modern and legacy is None:
            raise DeviceTokenError(409, _PRIOR_INVALID)
        try:
            digest = (
                _session_mac(self.session_secret, _DEVICE_TOKEN_DOMAIN, prior_token)
                if modern else _mac(_rule_key(), _TOKEN_DOMAIN, legacy)
            )
        except BudgetConfigError:
            raise DeviceTokenError(409, _PRIOR_INVALID) from None
        row = session.scalar(select(DeviceToken).where(DeviceToken.token_hmac == digest))
        return row, digest

    def _prior_device(self, session, prior_token, owner, actor, *, allow_presence_owner_change=False):
        """The device of ``actor`` on this ledger that the token belongs to, whatever its state."""
        row, digest = self._lookup_prior_row(session, prior_token)
        owner_ok = row is not None and (
            row.owner == owner or (allow_presence_owner_change and (owner == actor or presence_only(row)))
        )
        if (
            not _accepted(None if row is None else row.token_hmac, digest)
            or not owner_ok or (row.actor or row.owner) != actor
        ):
            raise DeviceTokenError(409, _PRIOR_INVALID)
        return row

    def identify(self, token, *, slide, require_profile=True, required=frozenset(), receipts=False,
                 opportunistic_write=False):
        """Verify a device token. Only a token that holds every ``required`` permission renews its lease."""
        modern = _modern_bearer(token) is not None
        canonical = token if modern else _bearer_token(token)
        if canonical is None:
            _accepted(None, _BLANK)
            return {"status": "unknown"}
        digest = (
            _session_mac(self.session_secret, _DEVICE_TOKEN_DOMAIN, canonical)
            if modern else _mac(_rule_key(), _TOKEN_DOMAIN, canonical)
        )
        with self.sessions() as session:
            session.execute(text("BEGIN"))
            result, needs_write = self._inspect_token(
                session, digest, slide=slide, write=False, require_profile=require_profile, modern=modern,
                required=required, receipts=receipts,
            )
        if needs_write:
            if opportunistic_write:
                with self.sessions() as session:
                    try:
                        alarm._begin_immediate_or_fail(session)
                        result, _ = self._inspect_token(
                            session, digest, slide=slide, write=True, require_profile=require_profile, modern=modern,
                            required=required, receipts=receipts,
                        )
                        session.commit()
                    except OperationalError as err:
                        session.rollback()
                        if not _is_sqlite_contention(err):
                            raise
                        with self.sessions() as retry_session:
                            retry_session.execute(text("BEGIN"))
                            result, _ = self._inspect_token(
                                retry_session, digest, slide=slide, write=False,
                                require_profile=require_profile, modern=modern,
                                required=required, receipts=receipts,
                            )
            else:
                with self._transaction() as session:
                    result, _ = self._inspect_token(
                        session, digest, slide=slide, write=True, require_profile=require_profile, modern=modern,
                        required=required, receipts=receipts,
                    )
        return result

    def _token_principal_barred(self, session, row, actor_row, *, modern: bool) -> bool:
        owner_barred = not (modern and presence_only(row)) and not self._owner_ok(session, row.owner)
        actor_barred = modern and (actor_row is None or actor_row.disabled)
        return owner_barred or actor_barred

    def _inspect_token(self, session, digest, *, slide, write, require_profile, modern=False,
                       required=frozenset(), receipts=False):
        store_sql.auth_session_phase(session)
        authz.require_supported_policy_phase(session)
        row = session.scalar(select(DeviceToken).where(DeviceToken.token_hmac == digest))
        if not _accepted(None if row is None else row.token_hmac, digest):
            return {"status": "unknown"}, False
        if row.revoked_at is not None:
            return {
                "status": "revoked", "owner": row.owner, "actor": row.actor or row.owner,
                "token_id": row.id, "credential_hmac": digest,
                "presence_replaced": row.presence_replaced_at is not None,
            }, False
        moment = self._moment()
        actor = row.actor or row.owner
        actor_row = session.get(User, actor)
        if self._token_principal_barred(session, row, actor_row, modern=modern):
            if write:
                alarm.unenroll_device(session, row.id)
                row.revoked_at = moment
            return {
                "status": "revoked", "owner": row.owner, "actor": actor, "token_id": row.id,
            }, not write
        if moment >= min(row.expires_at, row.hard_expires_at):
            return {"status": "expired", "token_id": row.id}, False
        permissions = _issued_mask(row)
        needs_narrow = False
        replaced_push = False
        if require_profile and modern:
            live = authz.effective_permissions(session, actor, owner=row.owner)
            installation = authz.effective_permissions(session, actor)
            # A phone replaced under 0.99.0 keeps its alarm push while its person may still report presence (#476).
            replaced_push = row.presence_replaced_at is not None and alarm.PERMISSION_REPORT in installation
            allowed = _live_device_mask(permissions, live, installation)
            if not allowed:
                if write:
                    alarm.unenroll_device(session, row.id)
                    row.revoked_at = moment
                return {
                    "status": "forbidden", "owner": row.owner, "actor": actor, "token_id": row.id,
                }, not write
            if allowed != permissions:
                needs_narrow = True
                permissions = allowed
                if write:
                    update_issued_permissions(session, row, permissions)
        elif (require_profile and authz.policy_phase(session) != authz.POLICY_PHASE_LEGACY
                and not _legacy_bearer_allowed(session, row)):
            return {
                "status": "forbidden", "owner": row.owner, "actor": actor, "token_id": row.id,
            }, False
        # A request about to be refused for a missing permission must not extend the lease.
        due = row.last_used_at is None or moment - row.sliding_written_at >= SLIDE_WRITE_INTERVAL
        needs_slide = slide and _permits(permissions, required, receipts) and due
        if needs_slide and write:
            row.expires_at = min(moment + SLIDE_TTL, row.hard_expires_at)
            row.last_used_at = moment
            row.sliding_written_at = moment
        return {
            "status": "ok", "owner": row.owner, "actor": actor,
            "token_id": row.id, "expires_at": row.expires_at, "permissions": permissions,
            "credential_hmac": digest, "presence_replaced": row.presence_replaced_at is not None,
            "alarm_push": alarm.PERMISSION_REPORT in permissions or replaced_push,
        }, (needs_slide or needs_narrow) and not write

    def list_tokens(self, owner, *, include_actor=False, include_ended=False):
        with self._transaction() as session:
            self._require_owner(session, owner)
            moment = self._moment()
            rows = session.scalars(select(DeviceToken).where(
                DeviceToken.owner == owner, DeviceToken.revoked_at.is_(None),
            ).order_by(DeviceToken.created_at, DeviceToken.id))
            return [{
                "token_id": row.id, "device_name": row.device_name, "created_at": row.created_at,
                "last_used_at": row.last_used_at, "expires_at": row.expires_at,
                # Negotiated (#413): which account holds the device, so a delegate's phone is told apart.
                **({"actor": row.actor or row.owner} if include_actor else {}),
                # Negotiated (#736): the list keeps ended tokens, so they are told apart from their replacements.
                **({"ended": not alarm.device_token_live(row, moment)} if include_ended else {}),
            } for row in rows if not _others_presence_only(row, owner)]

    @staticmethod
    def _keeps_presence(session, caller, row, moment):
        """Whether ``caller``'s revoke leaves this device in the presence quorum (#457).

        Withdrawing another member's presence can turn the alarm's Auto mode on or off, so it needs the
        alarm-manager rights of the unenroll route. They are read here, in the revoke's write transaction.
        """
        return (
            (row.actor or row.owner) != caller
            and alarm.device_token_live(row, moment)
            and alarm.PERMISSION_REPORT in _issued_mask(row)
            and alarm.is_enrolled(session, row.id)
            and not alarm.manager_permitted(session, caller, alarm.PERMISSION_CONTROL)
        )

    def revoke(self, owner, token_id, *, actor_token_id=None, actor_token_proof=None):
        """Cut the device off from the budget, for good; a device revokes itself with ``actor_token_id``.

        The credential and its presence enrollment normally go too. ``presence_kept`` reports the one
        exception (:meth:`_keeps_presence`): the credential then lives on with the presence scope alone,
        which nothing can widen again, since rotation and grant changes only ever narrow a scope.
        """
        if actor_token_id is not None:
            if not ids_match(actor_token_id, token_id):
                raise DeviceTokenError(403, "budget_forbidden")
        elif not isinstance(token_id, str) or _UUID.fullmatch(token_id) is None:
            raise DeviceTokenError(400, "budget_invalid_request")
        with self._transaction() as session:
            store_sql.auth_session_phase(session)
            authz.require_supported_policy_phase(session)
            if actor_token_id is None:
                self._require_owner(session, owner)
            row = session.get(DeviceToken, token_id)
            if row is None or row.owner != owner:
                if actor_token_id is not None:
                    raise DeviceTokenError(403, "budget_forbidden")
                return {"ok": True, "presence_kept": False}
            if (
                actor_token_id is not None and actor_token_proof is not None
                and not ids_match(row.token_hmac, actor_token_proof)
            ):
                raise DeviceTokenError(403, "budget_forbidden")
            kept = False
            if row.revoked_at is None:
                moment = self._moment()
                if actor_token_id is not None:
                    if moment >= min(row.expires_at, row.hard_expires_at):
                        raise DeviceTokenError(401, "device_token_expired")
                    if not presence_only(row):
                        write_device_audit(session, owner, token_id, "receipt_device_revoke", moment)
                kept = actor_token_id is None and self._keeps_presence(session, owner, row, moment)
                if kept:
                    update_issued_permissions(session, row, frozenset({alarm.PERMISSION_REPORT}))
                else:
                    alarm.unenroll_device(session, token_id, by_phone=actor_token_id is not None)
                    row.revoked_at = moment
            if actor_token_id is None:
                # An app that drops its own token may come back; a device its owner removed may not.
                # The first revoke counts: repeating it must not bar a sign-in made since.
                row.owner_revoked_at = row.owner_revoked_at or self._moment()
            return {"ok": True, "presence_kept": kept}

    @staticmethod
    def _signed_in_before_revoke(session, owner, actor, session_expires_at) -> bool:
        """Whether the owner revoked one of the actor's devices on this ledger after this sign-in. With ``owner``
        ``None``, whether any owner did, on any ledger.

        The sign-in time follows from the expiry, as every session lives :data:`auth.SESSION_TTL`. That
        covers any session the phone may hold, and a session without a known expiry counts as older. The expiry
        has whole seconds, so a sign-in in the same second as the revoke counts as older too.
        """
        revoked = session.scalar(select(func.max(DeviceToken.owner_revoked_at)).where(
            func.coalesce(DeviceToken.actor, DeviceToken.owner) == actor,
            *(() if owner is None else (DeviceToken.owner == owner,)),
        ))
        if revoked is None:
            return False
        return session_expires_at is None or session_expires_at - auth.SESSION_TTL <= revoked
