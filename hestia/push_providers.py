"""APNs and FCM transports for the generic alarm alerts."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp
import httpx
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Alert:
    """Generic text only: no member, device or sensor name. ``collapse_id`` keeps the kinds apart."""

    body: str
    collapse_id: str
    kind: str  # how the Android app tells them apart
    # FCM keeps messages with at most four collapse keys for an offline phone. A fifth could displace a fired alarm.
    fcm_collapses: bool = True

    def text(self) -> dict:
        return {"title": "Hestia", "body": self.body}


ACTIVITY = Alert("Alarm: activity at home", "hestia-alarm", "fired")
AUTO_IDLE = Alert("Alarm: Auto mode cannot arm. There is no active presence device.", "hestia-alarm-auto-idle",
                  "auto_idle")
MEMBER_MISSING = Alert("Alarm: Auto mode will not arm. A household member's phone no longer reports. Reconnect it, or "
                       "leave the member out on Hestia's alarm page.", "hestia-alarm-member-missing", "member_missing",
                       fcm_collapses=False)
AUTO_BLOCKED = Alert("Alarm: Auto mode is not armed. Everyone who is counted has left, but a household member is not "
                     "counted. Arm the alarm by hand if nobody is home.", "hestia-alarm-auto-blocked", "auto_blocked")
AUTO_STALE = Alert("Alarm: Auto mode is not armed. A household member's phone is not reporting, or its sign-in "
                   "has expired. Arm the alarm by hand if nobody is home.", "hestia-alarm-auto-stale", "auto_stale")
# For the alarm managers only, most urgent first. Each ``kind`` is the notice's name in the engine.
NOTICES = (AUTO_BLOCKED, AUTO_STALE, MEMBER_MISSING, AUTO_IDLE)

# Both warnings before a pairing ends use one text, which names no period: it must be true and useful with weeks or with
# hours left. Signing in comes first: with a sign-in from before a budget owner's revoke, an unpaired phone could not pair
# again. Unpairing comes before pairing, because with an older app pairing alone keeps the old end. The first one is for the member whose
# phone it is, the second one for the alarm managers if that member gets no alerts.
CREDENTIAL_ENDING = Alert("Alarm: The pairing of one of your phones ends soon. Sign in again in the app on that "
                          "phone now, then unpair it and pair it again. Otherwise it will stop reporting, and Auto mode may not arm. Hestia's alarm "
                          "page shows which phone it is.",
                          "hestia-alarm-credential", "credential_ending", fcm_collapses=False)
MEMBER_CREDENTIAL_ENDING = Alert("Alarm: The pairing of a household member's phone ends soon. That member must sign in "
                                 "again in the app now, then unpair the phone and pair it again. Otherwise it will stop reporting, and Auto mode may not "
                                 "arm. Hestia's alarm page shows which phone it is.",
                                 "hestia-alarm-member-credential", "credential_ending", fcm_collapses=False)
FOR_MANAGERS = (*NOTICES, MEMBER_CREDENTIAL_ENDING)
_APNS_HOST = {"production": "api.push.apple.com", "sandbox": "api.sandbox.push.apple.com"}
_DEFAULT_TOPIC = "ie.klatt.vesta"
_OAUTH_URL = "https://oauth2.googleapis.com/token"
_FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"


@dataclass(frozen=True)
class APNsConfig:
    key_id: str
    team_id: str
    topic: str
    key: ec.EllipticCurvePrivateKey = field(repr=False)


@dataclass(frozen=True)
class FCMConfig:
    project: str
    email: str
    key: rsa.RSAPrivateKey = field(repr=False)


def _apns_config(env) -> APNsConfig | None:
    key_id, team_id, path = (env.get(f"HESTIA_APNS_{name}") for name in ("KEY_ID", "TEAM_ID", "KEY_PATH"))
    topic = env.get("HESTIA_APNS_TOPIC")
    if not any((key_id, team_id, path, topic)):
        log.info("Alarm APNs push disabled")
        return None
    if not all((key_id, team_id, path)):
        raise ValueError("Set HESTIA_APNS_KEY_ID, HESTIA_APNS_TEAM_ID and HESTIA_APNS_KEY_PATH together")
    try:
        key = serialization.load_pem_private_key(Path(path).read_bytes(), password=None)
    except (OSError, ValueError, TypeError, UnsupportedAlgorithm):
        raise ValueError("HESTIA_APNS_KEY_PATH must point to a readable APNs private key") from None
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("HESTIA_APNS_KEY_PATH must contain a P-256 private key")
    return APNsConfig(key_id, team_id, topic or _DEFAULT_TOPIC, key)


def _fcm_config(env) -> FCMConfig | None:
    path = env.get("HESTIA_FCM_SERVICE_ACCOUNT_PATH")
    if not path:
        log.info("Alarm FCM push disabled")
        return None
    try:
        account = json.loads(Path(path).read_bytes())
        project, email, pem = account["project_id"], account["client_email"], account["private_key"]
        key = serialization.load_pem_private_key(pem.encode(), password=None)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", project) or not email:
            raise ValueError
        if not isinstance(email, str) or not isinstance(key, rsa.RSAPrivateKey):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, AttributeError, UnsupportedAlgorithm):
        raise ValueError("HESTIA_FCM_SERVICE_ACCOUNT_PATH must contain a valid service account and RSA key") from None
    return FCMConfig(project, email, key)


def load_config(env) -> tuple[APNsConfig | None, FCMConfig | None]:
    return _apns_config(env), _fcm_config(env)


def _base64(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def _jwt(header, claims, sign) -> str:
    message = b".".join(_base64(json.dumps(part, separators=(",", ":")).encode()) for part in (header, claims))
    return (message + b"." + _base64(sign(message))).decode("ascii")


def _registration(destination) -> dict:
    """Which registration the alert is for (#485), when the app gave it an id."""
    return {} if destination.registration_id is None else {"registration_id": destination.registration_id}


def _retry_after(headers) -> int:
    value = headers.get("Retry-After", "")
    return min(int(value), 60) if re.fullmatch(r"[0-9]{1,9}", value) else 0


@dataclass(frozen=True)
class ProviderResponse:
    status: int
    revoke: bool = False
    retry_after: int = 0


class APNs:
    def __init__(self, config: APNsConfig, transport, *, clock=time.time):
        self.config = config
        self.transport = transport
        self.clock = clock
        self._issued_at = 0
        self._token = ""

    def _sign(self, message: bytes) -> bytes:
        der = self.config.key.sign(message, ec.ECDSA(hashes.SHA256()))
        r, s = utils.decode_dss_signature(der)
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")

    def _authorization(self) -> str:
        now = int(self.clock())
        if not self._token or not 0 <= now - self._issued_at < 50 * 60:
            self._token = _jwt({"alg": "ES256", "kid": self.config.key_id},
                               {"iss": self.config.team_id, "iat": now}, self._sign)
            self._issued_at = now
        return "bearer " + self._token

    async def send(self, destination, alert: Alert = ACTIVITY) -> ProviderResponse:
        # Use the transport directly: HTTPX's client-level request log includes the device token in the URL.
        request = httpx.Request(
            "POST", f"https://{_APNS_HOST[destination.env]}/3/device/{destination.token}",
            headers={"authorization": self._authorization(), "apns-topic": self.config.topic,
                     "apns-push-type": "alert", "apns-priority": "10", "apns-collapse-id": alert.collapse_id},
            json={"aps": {"alert": alert.text(), "sound": "default"}, **_registration(destination)},
        )
        response = await self.transport.handle_async_request(request)
        try:
            status = response.status_code
            if status == 400:
                await response.aread()
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
                if isinstance(payload, dict) and payload.get("reason") == "BadDeviceToken":
                    return ProviderResponse(status, revoke=True)
            return ProviderResponse(status, revoke=status == 410, retry_after=_retry_after(response.headers))
        finally:
            await response.aclose()


async def _json_dict(response) -> dict:
    try:
        body = await response.json(content_type=None)
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _unregistered(body: dict) -> bool:
    error = body.get("error")
    if not isinstance(error, dict):
        return False
    details = error.get("details")
    if not isinstance(details, list):
        return False
    return any(isinstance(item, dict) and item.get("errorCode") == "UNREGISTERED" for item in details)


class FCM:
    def __init__(self, config: FCMConfig, session, *, clock=time.time, monotonic=time.monotonic):
        self.config = config
        self.session = session
        self.clock = clock
        self.monotonic = monotonic
        self._lock = asyncio.Lock()
        self._expiry = 0.0
        self._token = ""

    def _sign(self, message: bytes) -> bytes:
        return self.config.key.sign(message, padding.PKCS1v15(), hashes.SHA256())

    async def _authorization(self) -> str | ProviderResponse:
        async with self._lock:
            now = self.monotonic()
            if now < self._expiry:
                return self._token
            moment = int(self.clock())
            assertion = _jwt({"alg": "RS256", "typ": "JWT"}, {
                "iss": self.config.email, "scope": _FCM_SCOPE, "aud": _OAUTH_URL,
                "iat": moment, "exp": moment + 3600,
            }, self._sign)
            async with self.session.post(_OAUTH_URL, allow_redirects=False, data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion,
            }) as response:
                if response.status != 200:
                    status = response.status if response.status >= 400 else 401
                    return ProviderResponse(status, retry_after=_retry_after(response.headers))
                body = await _json_dict(response)
            token, expires = body.get("access_token"), body.get("expires_in")
            if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
                return ProviderResponse(401)
            if type(expires) is not int or expires <= 0:
                return ProviderResponse(401)
            self._token = token
            self._expiry = now + min(expires, 3600) - 30
            return token

    async def send(self, destination, alert: Alert = ACTIVITY) -> ProviderResponse:
        authorization = await self._authorization()
        if isinstance(authorization, ProviderResponse):
            return authorization
        url = f"https://fcm.googleapis.com/v1/projects/{self.config.project}/messages:send"
        # A phone that was offline gets the latest alert of each kind, if it is less than a day old. A kind that
        # doesn't collapse arrives each time.
        collapse = {"collapse_key": alert.collapse_id} if alert.fcm_collapses else {}
        # No "notification": Android would show that itself, even to an account that has since left the phone.
        message = {"token": destination.token, "data": {**alert.text(), "kind": alert.kind, **_registration(destination)},
                   "android": {"priority": "HIGH", **collapse, "ttl": "86400s"}}
        async with self.session.post(url, allow_redirects=False, headers={"Authorization": "Bearer " + authorization},
                                     json={"message": message}) as response:
            status = response.status
            if status == 401 and self._token == authorization:
                self._expiry = 0
            revoke = status == 404 or (status == 400 and _unregistered(await _json_dict(response)))
            return ProviderResponse(status, revoke=revoke, retry_after=_retry_after(response.headers))


def apns_transport() -> httpx.AsyncHTTPTransport:
    # HPACK's debug messages include raw header values, including the APNs URL and JWT.
    for name in ("hpack.hpack", "hpack.table"):
        logging.getLogger(name).setLevel(logging.WARNING)
    return httpx.AsyncHTTPTransport(http1=False, http2=True, retries=0, trust_env=False)
