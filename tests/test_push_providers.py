"""Synthetic signing keys and mock HTTP for both alarm push providers."""
from __future__ import annotations

import asyncio
import base64
import json
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils

from hestia import push_providers as push


def _pem(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def _claims(token):
    header, claims, signature = token.split(".")
    decoded = [base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)) for part in (header, claims, signature)]
    return json.loads(decoded[0]), json.loads(decoded[1]), decoded[2], f"{header}.{claims}".encode()


class FCMHTTP:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    @asynccontextmanager
    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        status, content, headers = next(self.responses)

        async def read_json(*, content_type):
            return json.loads(content)

        yield SimpleNamespace(status=status, headers=headers, json=read_json)


class PushProviderTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.ec_key = ec.generate_private_key(ec.SECP256R1())
        cls.rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def test_config_uses_only_synthetic_files(self):
        with self.assertLogs(push.log, "INFO") as logs:
            self.assertEqual(push.load_config({}), (None, None))
        self.assertEqual(len(logs.records), 2)
        for env in ({"HESTIA_APNS_KEY_ID": "test-key"}, {"HESTIA_APNS_TOPIC": "example.test"}):
            with self.subTest(env=env), self.assertRaisesRegex(ValueError, "together"):
                push.load_config(env)

        with TemporaryDirectory() as directory:
            apns = Path(directory) / "test.p8"
            fcm = Path(directory) / "test.json"
            env = {"HESTIA_APNS_KEY_ID": "test-key", "HESTIA_APNS_TEAM_ID": "test-team",
                   "HESTIA_APNS_KEY_PATH": str(apns), "HESTIA_FCM_SERVICE_ACCOUNT_PATH": str(fcm)}
            with self.assertRaisesRegex(ValueError, "readable APNs"):
                push.load_config(env)
            for key in (self.rsa_key, ec.generate_private_key(ec.SECP384R1())):
                apns.write_bytes(_pem(key))
                with self.assertRaisesRegex(ValueError, "P-256"):
                    push.load_config(env)
            apns.write_bytes(_pem(self.ec_key))
            with self.assertRaisesRegex(ValueError, "valid service account"):
                push.load_config(env)
            account = {"project_id": "test-project", "client_email": "robot@example.test",
                       "private_key": _pem(self.rsa_key).decode(), "token_uri": "https://ignored.example.test/"}
            for invalid in ({}, {**account, "project_id": "bad/path"}, {**account, "client_email": ""},
                            {**account, "client_email": 5}, {**account, "private_key": _pem(self.ec_key).decode()}):
                fcm.write_text(json.dumps(invalid))
                with self.assertRaisesRegex(ValueError, "valid service account"):
                    push.load_config(env)
            fcm.write_text(json.dumps(account))
            apple, firebase = push.load_config(env)
            self.assertEqual((apple.topic, firebase.project), ("ie.klatt.vesta", "test-project"))
            self.assertEqual(push.load_config({**env, "HESTIA_APNS_TOPIC": "example.test"})[0].topic,
                             "example.test")

    async def test_apns_alert_routing_jwt_and_rejection(self):
        calls = []
        replies = iter((httpx.Response(200), httpx.Response(410),
                        httpx.Response(400, json={"reason": "BadDeviceToken"}),
                        httpx.Response(400, json={"reason": "BadTopic"}),
                        httpx.Response(400, content=b"invalid"), httpx.Response(400, json=[]),
                        httpx.Response(429, headers={"Retry-After": "120"}), httpx.Response(200),
                        httpx.Response(200), httpx.Response(200)))

        async def handle(request):
            calls.append(request)
            return next(replies)

        clock = mock.Mock(return_value=10000)
        config = push.APNsConfig("test-key", "test-team", "example.test", self.ec_key)
        async with httpx.MockTransport(handle) as transport:
            provider = push.APNs(config, transport, clock=clock)
            token = "a" * 64
            sandbox = SimpleNamespace(env="sandbox", token=token, registration_id=None)
            named = SimpleNamespace(env="sandbox", token=token, registration_id="Synthetic-ID")
            production = SimpleNamespace(env="production", token=token, registration_id=None)
            self.assertEqual((await provider.send(sandbox)).status, 200)
            self.assertTrue((await provider.send(sandbox)).revoke)
            clock.return_value += 3000
            self.assertTrue((await provider.send(production)).revoke)
            for _ in range(3):
                self.assertFalse((await provider.send(sandbox)).revoke)
            self.assertEqual(await provider.send(sandbox), push.ProviderResponse(429, retry_after=60))
            for destination, alert in ((sandbox, push.AUTO_IDLE), (named, push.ACTIVITY), (named, push.AUTO_IDLE)):
                self.assertEqual((await provider.send(destination, alert)).status, 200)

        request = calls[0]
        for unnamed, with_id in ((calls[0], calls[-2]), (calls[-3], calls[-1])):
            self.assertNotIn("registration_id", json.loads(unnamed.content))
            self.assertEqual(json.loads(with_id.content),
                             json.loads(unnamed.content) | {"registration_id": "Synthetic-ID"})
        self.assertEqual(str(request.url), f"https://api.sandbox.push.apple.com/3/device/{token}")
        self.assertEqual(request.headers["Host"], "api.sandbox.push.apple.com")
        self.assertEqual(calls[2].url.host, "api.push.apple.com")
        self.assertEqual(request.headers["apns-topic"], "example.test")
        self.assertEqual(request.headers["apns-push-type"], "alert")
        self.assertEqual(request.headers["apns-priority"], "10")
        self.assertEqual(request.headers["apns-collapse-id"], "hestia-alarm")
        self.assertEqual(json.loads(request.content), {
            "aps": {"alert": {"title": "Hestia", "body": "Alarm: activity at home"}, "sound": "default"},
        })
        # The idle notice never replaces an activity alert on the phone (or the other way round).
        self.assertEqual(calls[-1].headers["apns-collapse-id"], "hestia-alarm-auto-idle")
        self.assertEqual(json.loads(calls[-1].content), {
            "aps": {"alert": {"title": "Hestia", "body": "Alarm: Auto mode cannot arm. There is no active presence device."},
                    "sound": "default"},
            "registration_id": "Synthetic-ID",
        })
        authorization = request.headers["authorization"]
        self.assertEqual(authorization, calls[1].headers["authorization"])
        self.assertNotEqual(authorization, calls[2].headers["authorization"])
        header, claims, signature, message = _claims(authorization.removeprefix("bearer "))
        self.assertEqual(header, {"alg": "ES256", "kid": "test-key"})
        self.assertEqual(claims, {"iss": "test-team", "iat": 10000})
        der = utils.encode_dss_signature(int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big"))
        self.ec_key.public_key().verify(der, message, ec.ECDSA(hashes.SHA256()))
        async with push.apns_transport():
            pass

    async def test_fcm_exchange_jwt_payload_cache_and_rejection(self):
        oauth = (200, '{"access_token":"synthetic-access","expires_in":3600}', {})
        http = FCMHTTP(oauth, (200, '{}', {}), (404, '', {}), (401, '', {}), oauth,
                       (400, '{"error":{"details":[1,{"errorCode":"UNREGISTERED"}]}}', {}),
                       *[(200, '{}', {})] * 3)
        clock = mock.Mock(return_value=10000)
        provider = push.FCM(push.FCMConfig("test-project", "robot@example.test", self.rsa_key), http,
                            clock=clock, monotonic=lambda: 1)
        token = SimpleNamespace(token="synthetic-fcm-token", registration_id=None)
        named = SimpleNamespace(token=token.token, registration_id="Synthetic-ID")
        self.assertEqual((await provider.send(token)).status, 200)
        self.assertTrue((await provider.send(token)).revoke)
        self.assertFalse((await provider.send(token)).revoke)
        self.assertTrue((await provider.send(token)).revoke)
        for destination, alert in ((token, push.AUTO_IDLE), (named, push.ACTIVITY), (named, push.AUTO_IDLE)):
            self.assertEqual((await provider.send(destination, alert)).status, 200)
        self.assertEqual(len(http.calls), 9)
        for unnamed, with_id in ((http.calls[1], http.calls[-2]), (http.calls[-3], http.calls[-1])):
            message = unnamed[1]["json"]["message"]
            self.assertNotIn("registration_id", message["data"])
            data = message["data"] | {"registration_id": "Synthetic-ID"}
            self.assertEqual(with_id[1]["json"]["message"], message | {"data": data})
        url, exchange = http.calls[0]
        self.assertEqual(url, "https://oauth2.googleapis.com/token")
        self.assertFalse(exchange["allow_redirects"])
        self.assertEqual(exchange["data"]["grant_type"], "urn:ietf:params:oauth:grant-type:jwt-bearer")
        header, claims, signature, message = _claims(exchange["data"]["assertion"])
        self.assertEqual(header, {"alg": "RS256", "typ": "JWT"})
        self.assertEqual(claims, {"iss": "robot@example.test", "aud": url, "iat": 10000, "exp": 13600,
                                  "scope": "https://www.googleapis.com/auth/firebase.messaging"})
        self.rsa_key.public_key().verify(signature, message, padding.PKCS1v15(), hashes.SHA256())
        url, send = http.calls[1]
        self.assertEqual(url, "https://fcm.googleapis.com/v1/projects/test-project/messages:send")
        self.assertFalse(send["allow_redirects"])
        self.assertEqual(send["headers"], {"Authorization": "Bearer synthetic-access"})
        self.assertEqual(send["json"], {"message": {
            "token": token.token, "data": {"title": "Hestia", "body": "Alarm: activity at home", "kind": "fired"},
            "android": {"priority": "HIGH", "collapse_key": "hestia-alarm", "ttl": "86400s"}}})
        _url, idle = http.calls[-1]
        self.assertEqual(idle["json"], {"message": {"token": token.token, "data": {
            "title": "Hestia", "body": "Alarm: Auto mode cannot arm. There is no active presence device.",
            "kind": "auto_idle", "registration_id": "Synthetic-ID"}, "android": {"priority": "HIGH", "collapse_key": "hestia-alarm-auto-idle", "ttl": "86400s"}}})

    async def test_fcm_keeps_every_missing_member_notice_apart_from_the_four_collapse_keys(self):
        alerts = (push.ACTIVITY, *push.FOR_MANAGERS, *push.CREDENTIAL_ENDING.values())
        http = FCMHTTP((200, '{"access_token":"synthetic-access","expires_in":3600}', {}),
                       *[(200, '{}', {})] * len(alerts))
        provider = push.FCM(push.FCMConfig("test-project", "robot@example.test", self.rsa_key), http,
                            clock=lambda: 10000, monotonic=lambda: 1)
        destination = SimpleNamespace(token="synthetic-fcm-token", registration_id=None)
        for alert in alerts:
            self.assertEqual((await provider.send(destination, alert)).status, 200)
        android = {call[1]["json"]["message"]["data"]["kind"]: call[1]["json"]["message"]["android"]
                   for call in http.calls[1:]}
        for kind in ("member_missing", "credential_ending"):
            self.assertEqual(android.pop(kind), {"priority": "HIGH", "ttl": "86400s"})
        self.assertEqual(len({options["collapse_key"] for options in android.values()}), 4)

    async def test_fcm_malformed_responses_and_transient_oauth_status(self):
        oauth = (200, '{"access_token":"synthetic-access","expires_in":60}', {})
        http = FCMHTTP(
            (429, '', {"Retry-After": "14"}), (404, '', {}), (203, '', {}), (200, 'invalid', {}), (200, '[]', {}),
            (200, '{"access_token":"in valid"}', {}), (200, '{"access_token":"ok","expires_in":true}', {}),
            (200, '{"access_token":"ok","expires_in":0}', {}), oauth,
            (400, '{}', {}), (400, '{"error":{}}', {}), (400, '{"error":{"details":[{}]}}', {}),
            oauth, (401, '', {}),
        )
        now = mock.Mock(return_value=1)
        provider = push.FCM(push.FCMConfig("test-project", "robot@example.test", self.rsa_key), http, monotonic=now)
        token = SimpleNamespace(token="synthetic-fcm-token", registration_id=None)
        self.assertEqual(await provider.send(token), push.ProviderResponse(429, retry_after=14))
        self.assertEqual(await provider.send(token), push.ProviderResponse(404))
        for _ in range(6):
            self.assertEqual(await provider.send(token), push.ProviderResponse(401))
        self.assertEqual(await asyncio.gather(*(provider.send(token) for _ in range(3))),
                         [push.ProviderResponse(400)] * 3)
        now.return_value = 31
        self.assertEqual(await provider.send(token), push.ProviderResponse(401))
        self.assertEqual(sum(url == push._OAUTH_URL for url, _ in http.calls), 10)
