"""Shared synthetic fixture for the remote MCP connector tests: a temporary SQLite database, users,
the real aiohttp app, and helpers that register a client and walk the OAuth flow."""
from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from hestia import db, mcp_oauth, store_sql, web
from tests.app_startup import quiet_startup

ORIGIN = "https://hestia.example.test"
RESOURCE = ORIGIN + "/api/mcp"
SECRET = b"mcp-synthetic-session-secret"
CALLBACK = "https://assistant.example.test/oauth/callback"
VERIFIER = "v" * 43
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
ALL_SCOPES = "hestia.budget.read hestia.home.read offline_access"


def env(**extra):
    return {"HESTIA_PERSIST": "sqlite", "HESTIA_SESSION_SECRET": SECRET.decode(), "HESTIA_PUBLIC_ORIGIN": ORIGIN,
            mcp_oauth.FLAG: "1", **extra}


def authorize_params(client_id, **changes):
    params = {"response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "scope": ALL_SCOPES,
              "code_challenge": CHALLENGE, "code_challenge_method": "S256", "resource": RESOURCE,
              "state": "synthetic-state"}
    params.update(changes)
    return {key: value for key, value in params.items() if value is not None}


def query_value(location, key):
    from urllib.parse import parse_qs, urlsplit

    return parse_qs(urlsplit(location).query).get(key, [None])[0]


def fragment_request(location):
    return location.partition("#request=")[2]


class McpServiceBase(unittest.TestCase):
    """A database with an admin, a viewer and a disabled user, the connector enabled."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "mcp.db"
        patch = mock.patch.dict(os.environ, env(HESTIA_DB=str(self.path)))
        patch.start()
        self.addCleanup(patch.stop)
        self.engine, self.sessions = db.init_db(self.path)
        store_sql.cutover_users(self.engine, {"admin": "unused"})
        with self.sessions.begin() as session:
            session.add(db.User(username="viewer", password_hash="unused", role="viewer"))
            session.add(db.User(username="gone", password_hash="unused", role="admin", disabled=True))

    def new_client(self, *, method="client_secret_post", preset="custom", uris=(CALLBACK,), allow_receipts=False,
                   allow_automations=False, allow_devices=False, allow_devices_with_budget=False):
        view, secret = mcp_oauth.create_client(name="Synthetic assistant", preset=preset, redirect_uris=list(uris),
                                               auth_method=method, actor="admin", allow_receipts=allow_receipts,
                                               allow_automations=allow_automations, allow_devices=allow_devices,
                                               allow_devices_with_budget=allow_devices_with_budget)
        return view["client_id"], secret

    def pending(self, client_id, **changes):
        location = mcp_oauth.authorize(list(authorize_params(client_id, **changes).items()))
        return fragment_request(location)

    def code(self, client_id, *, user="admin", **changes):
        redirect, grant_id, _ = mcp_oauth.decide(self.pending(client_id, **changes), username=user, approve=True)
        return query_value(redirect, "code"), grant_id

    def tokens(self, client_id, secret, *, user="admin", method="client_secret_post", **changes):
        code, grant_id = self.code(client_id, user=user, **changes)
        body = mcp_oauth.token({"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK,
                                "code_verifier": VERIFIER, "resource": RESOURCE},
                               client_id=client_id, secret=secret, method=method)
        return body, grant_id


class McpHttpBase(unittest.IsolatedAsyncioTestCase):
    """The real app over a temporary database; ``rt.audit_engine`` is unset."""

    def runtime(self):
        return SimpleNamespace(audit_engine=None)

    async def asyncSetUp(self):
        McpServiceBase.setUp(self)
        for patch in (mock.patch.object(web, "_AUTH_ENABLED", True), mock.patch.object(web, "_SESSION_SECRET", SECRET)):
            patch.start()
            self.addCleanup(patch.stop)
        self.rt = self.runtime()
        self.client = TestClient(TestServer(web.make_app(self.rt)))
        with quiet_startup():
            await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    new_client = McpServiceBase.new_client
    pending = McpServiceBase.pending
    code = McpServiceBase.code
    tokens = McpServiceBase.tokens
