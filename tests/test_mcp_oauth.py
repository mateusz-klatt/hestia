"""OAuth store and service of the remote MCP connector, with synthetic clients and users only."""
from __future__ import annotations

import json
import os
import sqlite3
from unittest import mock

from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from hestia import db, mcp_oauth, store_sql
from hestia.mcp_oauth import OAuthError
from tests.mcp_fixture import (ALL_SCOPES, CALLBACK, ORIGIN, RESOURCE, VERIFIER, McpServiceBase,
                               authorize_params, query_value)


class FlagAndHelperTests(McpServiceBase):
    def test_enabled_needs_flag_and_canonical_https_origin(self):
        self.assertTrue(mcp_oauth.enabled())
        self.assertEqual(mcp_oauth.resource(), RESOURCE)
        for changes in ({mcp_oauth.FLAG: "true"}, {"HESTIA_PUBLIC_ORIGIN": "http://hestia.example.test"},
                        {"HESTIA_PUBLIC_ORIGIN": ""}):
            with self.subTest(changes=changes), mock.patch.dict(os.environ, changes):
                self.assertFalse(mcp_oauth.enabled())
        with mock.patch.dict(os.environ, {"HESTIA_PUBLIC_ORIGIN": ORIGIN + "/"}):
            self.assertEqual(mcp_oauth.resource(), RESOURCE)

    def test_scope_ceiling_and_redirect_uri_rules(self):
        self.assertEqual(mcp_oauth.scope_ceiling(ALL_SCOPES.split()), {"budget.view", "alarm.view"})
        self.assertEqual(mcp_oauth.scope_ceiling([mcp_oauth.SCOPE_RECEIPTS_READ]), {"budget.receipts.view"})
        self.assertEqual(mcp_oauth.scope_ceiling(["offline_access", "unknown"]), frozenset())
        self.assertTrue(mcp_oauth.valid_redirect_uri("https://assistant.example.test/callback?x=1"))
        for uri in (None, "", "https://a.example.test/" + "x" * 2048, "https://a.example.test/\x01",
                    "https://a.example.test/a b", "https://a.example.test:99999/", "http://a.example.test/",
                    "https:///path", "https://user@a.example.test/", "https://a.example.test/#frag",
                    "https://a.example.test/#"):
            with self.subTest(uri=uri):
                self.assertFalse(mcp_oauth.valid_redirect_uri(uri))
        self.assertEqual(mcp_oauth._with_query("https://a.example.test/cb?keep=1", {"code": "c", "state": None}),
                         "https://a.example.test/cb?keep=1&code=c")

    def test_registered_query_is_kept_byte_exact_and_may_not_carry_response_keys(self):
        signed = "https://a.example.test/cb?sig=a%2Bb%3D&x=%7e&flag&empty="
        self.assertEqual(mcp_oauth._with_query(signed, {"code": "c d", "iss": RESOURCE}),
                         signed + "&code=c+d&iss=https%3A%2F%2Fhestia.example.test%2Fapi%2Fmcp")
        self.assertTrue(mcp_oauth.valid_redirect_uri(signed))
        for key in sorted(mcp_oauth.RESPONSE_KEYS):
            with self.subTest(key=key):
                uri = f"https://a.example.test/cb?keep=1&{key}=x"
                self.assertFalse(mcp_oauth.valid_redirect_uri(uri))
                with self.assertRaises(OAuthError) as raised:
                    mcp_oauth.create_client(name="Ok", preset="custom", redirect_uris=[uri],
                                            auth_method="client_secret_post", actor="admin")
                self.assertEqual(raised.exception.code, "mcp_client_invalid")


class ClientTests(McpServiceBase):
    def test_the_list_names_read_scopes_added_after_a_client_was_registered(self):
        client_id, _ = self.new_client()
        with self.sessions.begin() as session:
            session.get(db.McpOAuthClient, client_id).scopes = f"{mcp_oauth.SCOPE_OFFLINE} {mcp_oauth.SCOPE_BUDGET}"
        self.assertEqual([client["scopes"] for client in mcp_oauth.list_clients()],
                         [[mcp_oauth.SCOPE_BUDGET, mcp_oauth.SCOPE_RECEIPTS_READ, mcp_oauth.SCOPE_DEVICES_READ,
                           mcp_oauth.SCOPE_AUTOMATIONS_READ, mcp_oauth.SCOPE_OFFLINE]])

    def test_create_list_and_revoke_clients(self):
        view, secret = mcp_oauth.create_client(
            name="  Synthetic  ", preset="chatgpt", redirect_uris=["https://assistant.example.test/second"],
            auth_method="client_secret_basic", actor="admin")
        self.assertTrue(secret.startswith("hmcs1."))
        self.assertEqual(view["name"], "Synthetic")
        self.assertEqual(view["redirect_uris"], [*mcp_oauth.PRESETS["chatgpt"], "https://assistant.example.test/second"])
        self.assertEqual(view["scopes"], [mcp_oauth.SCOPE_BUDGET, mcp_oauth.SCOPE_HOME, mcp_oauth.SCOPE_RECEIPTS_READ,
                                          mcp_oauth.SCOPE_DEVICES_READ, mcp_oauth.SCOPE_AUTOMATIONS_READ,
                                          mcp_oauth.SCOPE_OFFLINE])
        with self.sessions() as session:
            row = session.get(db.McpOAuthClient, view["client_id"])
            self.assertEqual(row.secret_hash, mcp_oauth.digest(secret))
            self.assertNotIn(secret, json.dumps(view))
        self.assertEqual([client["client_id"] for client in mcp_oauth.list_clients()], [view["client_id"]])
        for name, preset, uris in (("bad\x00", "claude", []), (" ", "claude", []), ("Ok", "custom", []),
                                   ("Ok", "custom", [f"https://a{i}.example.test/" for i in range(6)]),
                                   ("Ok", "custom", ["http://a.example.test/"])):
            with self.subTest(name=name, uris=uris), self.assertRaises(OAuthError) as raised:
                mcp_oauth.create_client(name=name, preset=preset, redirect_uris=uris,
                                        auth_method="client_secret_post", actor="admin")
            self.assertEqual(raised.exception.code, "mcp_client_invalid")
        client_id, client_secret = self.new_client()
        body, grant_id = self.tokens(client_id, client_secret)
        self.assertTrue(mcp_oauth.revoke_client(client_id))
        self.assertFalse(mcp_oauth.revoke_client(client_id))
        self.assertFalse(mcp_oauth.revoke_client("unknown"))
        self.assertIsNone(mcp_oauth.authenticate_access(body["access_token"]))
        with self.sessions() as session:
            grant = session.get(db.McpOAuthGrant, grant_id)
            self.assertEqual(grant.revoked_reason, mcp_oauth.REASON_CLIENT)


class AuthorizeTests(McpServiceBase):
    def setUp(self):
        super().setUp()
        self.client_id, self.secret = self.new_client()

    def authorize(self, **changes):
        from tests.mcp_fixture import authorize_params

        return mcp_oauth.authorize(list(authorize_params(self.client_id, **changes).items()))

    def test_untrusted_client_or_callback_never_redirects(self):
        from tests.mcp_fixture import authorize_params

        pairs = list(authorize_params(self.client_id).items())
        for case in (pairs + [("state", "again")], [("client_id", "unknown"), ("redirect_uri", CALLBACK)],
                     [("client_id", self.client_id), ("redirect_uri", "https://assistant.example.test/other")],
                     [("redirect_uri", CALLBACK)]):
            with self.subTest(case=case), self.assertRaises(OAuthError) as raised:
                mcp_oauth.authorize(case)
            self.assertEqual(raised.exception.code, "invalid_request")
        mcp_oauth.revoke_client(self.client_id)
        with self.assertRaises(OAuthError):
            self.authorize()

    def test_refusals_redirect_with_error_state_and_issuer(self):
        cases = {
            "unsupported_response_type": [{"response_type": "token"}],
            "invalid_scope": [{"scope": None}, {"scope": ""}, {"scope": "hestia.admin hestia.admin"},
                              {"scope": "hestia.admin"}],
            "invalid_request": [{"code_challenge_method": "plain"}, {"code_challenge": "short"},
                                {"state": "s" * 4097}],
            "invalid_target": [{"resource": RESOURCE + "/"}, {"resource": None}],
        }
        for error, variants in cases.items():
            for changes in variants:
                with self.subTest(changes=changes):
                    location = self.authorize(**changes)
                    self.assertTrue(location.startswith(CALLBACK + "?"))
                    self.assertEqual(query_value(location, "error"), error)
                    self.assertEqual(query_value(location, "iss"), RESOURCE)
        self.assertIsNone(query_value(self.authorize(response_type="token", state=None), "state"))

    def test_state_limit_counts_url_encoded_characters(self):
        for state in ("s" * 4096, "&" * 1365):
            with self.subTest(state=state[0]):
                raw = self.authorize(state=state).partition("#request=")[2]
                target, _grant, _client = mcp_oauth.decide(raw, username="admin", approve=False)
                self.assertEqual(query_value(target, "state"), state)
        for state in ("s" * 4097, "&" * 1366):
            with self.subTest(state=state[0], refused=True):
                for changes in ({}, {"scope": "hestia.admin"}):
                    location = self.authorize(state=state, **changes)
                    self.assertIsNotNone(query_value(location, "error"))
                    self.assertIsNone(query_value(location, "state"))

    def test_pending_requests_are_capped_per_client_and_pruned(self):
        with mock.patch.object(mcp_oauth, "MAX_PENDING_PER_CLIENT", 2):
            first = self.authorize()
            self.assertTrue(first.startswith(ORIGIN + "/oauth/authorize#request=hmcq1."))
            self.authorize()
            with self.assertRaises(OAuthError) as raised:
                self.authorize()
            self.assertEqual((raised.exception.code, raised.exception.status), ("temporarily_unavailable", 429))
            existing = query_value(first.replace("#", "?"), "request")
            self.assertEqual(mcp_oauth.consent_view(existing)["client_name"], "Synthetic assistant")
            redirect, grant_id, _ = mcp_oauth.decide(existing, username="admin", approve=True)
            self.assertIsNotNone(grant_id)
            self.assertIsNotNone(query_value(redirect, "code"))
            later = mcp_oauth._clock() + mcp_oauth.REQUEST_TTL + 1
            with mock.patch.object(mcp_oauth, "_clock", return_value=later):
                self.authorize()
        with self.sessions() as session:
            self.assertEqual(len(session.scalars(select(db.McpOAuthRequest)).all()), 1)


class ConsentTests(McpServiceBase):
    def setUp(self):
        super().setUp()
        self.client_id, self.secret = self.new_client()

    def test_view_and_decisions(self):
        raw = self.pending(self.client_id)
        view = mcp_oauth.consent_view(raw)
        self.assertEqual(view["client_name"], "Synthetic assistant")
        self.assertEqual(view["redirect_host"], "assistant.example.test")
        self.assertEqual([scope["scope"] for scope in view["scopes"]], ALL_SCOPES.split())
        with self.assertRaises(OAuthError) as raised:
            mcp_oauth.decide(raw, username="gone", approve=True)
        self.assertEqual(raised.exception.status, 403)
        redirect, grant_id, client_id = mcp_oauth.decide(raw, username="viewer", approve=False)
        self.assertEqual((grant_id, client_id), (None, self.client_id))
        self.assertEqual(query_value(redirect, "error"), "access_denied")
        self.assertEqual(query_value(redirect, "state"), "synthetic-state")
        for raw_value in (raw, None, "hmcq1.unknown", "other"):
            with self.subTest(raw=raw_value), self.assertRaises(OAuthError) as raised:
                mcp_oauth.consent_view(raw_value)
            self.assertEqual(raised.exception.status, 404)
        expired = self.pending(self.client_id)
        with mock.patch.object(mcp_oauth, "_clock", return_value=mcp_oauth._clock() + mcp_oauth.REQUEST_TTL):
            with self.assertRaises(OAuthError):
                mcp_oauth.consent_view(expired)
        revoked = self.pending(self.client_id)
        mcp_oauth.revoke_client(self.client_id)
        with self.assertRaises(OAuthError):
            mcp_oauth.decide(revoked, username="admin", approve=True)


class BrowserSessionRecheckTests(McpServiceBase):
    """Review r1 #2: the deciding browser session is re-checked inside the write transaction."""

    def setUp(self):
        super().setUp()
        self.client_id, _ = self.new_client()

    def bump_generation(self, username):
        with self.sessions.begin() as session:
            row = session.get(db.User, username)
            row.credential_generation = int(row.credential_generation) + 1

    def refused(self, call, status):
        with self.assertRaises(OAuthError) as raised:
            call()
        self.assertEqual(raised.exception.status, status)

    def grants(self):
        with self.sessions() as session:
            return list(session.scalars(select(db.McpOAuthGrant.id)))

    def test_browser_session_from_the_middleware_context(self):
        from types import SimpleNamespace

        v2 = SimpleNamespace(username="viewer", session_phase=store_sql.SESSION_PHASE_V2, generation=3, jti="j")
        self.assertEqual(mcp_oauth.browser_session(v2), mcp_oauth.BrowserSession("viewer", 3, "j"))
        legacy = SimpleNamespace(username="viewer", session_phase="legacy", generation=0, jti=None)
        self.assertEqual(mcp_oauth.browser_session(legacy), mcp_oauth.BrowserSession("viewer"))

    def test_a_reset_committed_before_the_decision_mints_no_grant(self):
        browser = mcp_oauth.BrowserSession("viewer", 0, "synthetic-session-jti0")
        raw = self.pending(self.client_id)
        self.bump_generation("viewer")
        self.refused(lambda: mcp_oauth.decide(raw, username="viewer", approve=True, browser=browser), 401)
        self.assertEqual(self.grants(), [])
        current = mcp_oauth.BrowserSession("viewer", 1, "synthetic-session-jti0")
        store_sql.revoke_sessions([("synthetic-session-jti0", "viewer", mcp_oauth._clock() + 60)], now=mcp_oauth._clock(),
                                  path=self.path)
        self.refused(lambda: mcp_oauth.decide(raw, username="viewer", approve=False, browser=current), 401)
        self.refused(lambda: mcp_oauth.decide(raw, username="gone", approve=True,
                                              browser=mcp_oauth.BrowserSession("gone", 0)), 401)
        self.refused(lambda: mcp_oauth.decide(raw, username="nobody", approve=True,
                                              browser=mcp_oauth.BrowserSession("nobody", 0)), 401)
        self.refused(lambda: mcp_oauth.decide(raw, username="viewer", approve=True,
                                              browser=mcp_oauth.BrowserSession("viewer")), 403)  # legacy phase
        self.assertEqual(self.grants(), [])
        # the request was never decided: a current session still can
        _, grant_id, _ = mcp_oauth.decide(raw, username="viewer", approve=True,
                                          browser=mcp_oauth.BrowserSession("viewer", 1, "synthetic-session-jti1"))
        self.assertEqual(self.grants(), [grant_id])

    def test_grant_administration_decides_admin_inside_the_transaction(self):
        """Review r2: the administrator decision for grant list and revoke is taken in the store's snapshot."""
        client_id, secret = self.new_client()
        viewer_grant = self.tokens(client_id, secret, user="viewer")[1]
        admin_grant = self.tokens(client_id, secret, user="admin")[1]
        admin, viewer = mcp_oauth.BrowserSession("admin", 0), mcp_oauth.BrowserSession("viewer", 0)
        self.assertEqual({g["id"] for g in mcp_oauth.list_grants(browser=admin)}, {viewer_grant, admin_grant})
        self.assertEqual([g["id"] for g in mcp_oauth.list_grants(browser=viewer)], [viewer_grant])
        self.assertFalse(mcp_oauth.revoke_grant(admin_grant, browser=viewer))
        self.bump_generation("viewer")
        self.refused(lambda: mcp_oauth.list_grants(browser=viewer), 401)
        self.refused(lambda: mcp_oauth.revoke_grant(viewer_grant, browser=viewer), 401)
        self.assertTrue(mcp_oauth.revoke_grant(viewer_grant, browser=admin))

    def test_client_administration_rechecks_session_and_permission(self):
        create = dict(name="Synthetic", preset="custom", redirect_uris=[CALLBACK], auth_method="client_secret_post",
                      actor="admin")
        self.refused(lambda: mcp_oauth.create_client(**create, browser=mcp_oauth.BrowserSession("viewer")), 403)
        self.refused(lambda: mcp_oauth.revoke_client(self.client_id, browser=mcp_oauth.BrowserSession("viewer")), 403)
        self.bump_generation("admin")
        stale = mcp_oauth.BrowserSession("admin", 0)
        self.refused(lambda: mcp_oauth.create_client(**create, browser=stale), 401)
        self.refused(lambda: mcp_oauth.revoke_client(self.client_id, browser=stale), 401)
        self.assertEqual(len(mcp_oauth.list_clients()), 1)
        current = mcp_oauth.BrowserSession("admin", 1)
        view, _ = mcp_oauth.create_client(**create, browser=current)
        self.assertTrue(mcp_oauth.revoke_client(view["client_id"], browser=current))
        store_sql.activate_catalog_compat(path=self.path)
        self.refused(lambda: mcp_oauth.revoke_client(self.client_id, browser=mcp_oauth.BrowserSession("viewer")), 403)
        self.assertTrue(mcp_oauth.revoke_client(self.client_id, browser=current))


class TokenTests(McpServiceBase):
    def setUp(self):
        super().setUp()
        self.client_id, self.secret = self.new_client()

    def exchange(self, form, *, secret=None, method="client_secret_post", client_id=None):
        return mcp_oauth.token({"resource": RESOURCE, **form}, client_id=client_id or self.client_id,
                               secret=self.secret if secret is None else secret, method=method)

    def code_form(self, raw_code, **changes):
        return {"grant_type": "authorization_code", "code": raw_code, "redirect_uri": CALLBACK,
                "code_verifier": VERIFIER, **changes}

    def assert_refused(self, code, form, **kwargs):
        with self.assertRaises(OAuthError) as raised:
            self.exchange(form, **kwargs)
        self.assertEqual(raised.exception.code, code)
        return raised.exception

    def test_client_authentication(self):
        code, _ = self.code(self.client_id)
        refused = self.assert_refused("invalid_client", self.code_form(code), secret="wrong")
        self.assertEqual(refused.status, 401)
        self.assert_refused("invalid_client", self.code_form(code), client_id="unknown")
        self.assert_refused("invalid_client", self.code_form(code), method="client_secret_basic")
        self.assert_refused("unsupported_grant_type", {"grant_type": "password"})
        self.assert_refused("invalid_target", {**self.code_form(code), "resource": ORIGIN})
        mcp_oauth.revoke_client(self.client_id)
        self.assert_refused("invalid_client", self.code_form(code))

    def test_code_exchange_rules(self):
        code, grant_id = self.code(self.client_id)
        for changes in ({"code": "unknown"}, {"redirect_uri": "https://assistant.example.test/other"},
                        {"code_verifier": "w" * 43}, {"code_verifier": "bad"}, {"code_verifier": None}):
            with self.subTest(changes=changes):
                form = {key: value for key, value in self.code_form(code, **changes).items() if value is not None}
                self.assert_refused("invalid_grant", form)
        other_id, other_secret = self.new_client()
        self.assert_refused("invalid_grant", self.code_form(code), client_id=other_id, secret=other_secret)
        body = self.exchange(self.code_form(code))
        self.assertEqual(body["token_type"], "Bearer")
        self.assertEqual(body["expires_in"], 900)
        self.assertEqual(body["scope"], ALL_SCOPES)
        self.assertTrue(body["access_token"].startswith("hmcp1."))
        self.assertTrue(body["refresh_token"].startswith("hmcr1."))
        reused = self.assert_refused("invalid_grant", self.code_form(code))
        self.assertEqual((reused.audit, reused.grant_id, reused.commit), ("mcp_code_reuse", grant_id, True))
        self.assertIsNone(mcp_oauth.authenticate_access(body["access_token"]))
        again = self.assert_refused("invalid_grant", self.code_form(code))
        self.assertEqual((again.audit, again.commit), (None, False))
        with self.sessions() as session:
            self.assertEqual(session.get(db.McpOAuthGrant, grant_id).revoked_reason, mcp_oauth.REASON_CODE_REUSE)

    def test_expired_code_revoked_grant_and_disabled_user(self):
        code, _ = self.code(self.client_id)
        with mock.patch.object(mcp_oauth, "_clock", return_value=mcp_oauth._clock() + mcp_oauth.CODE_TTL):
            self.assert_refused("invalid_grant", self.code_form(code))
        code, grant_id = self.code(self.client_id)
        mcp_oauth.revoke_grant(grant_id, actor="admin", admin=False)
        self.assert_refused("invalid_grant", self.code_form(code))
        code, _ = self.code(self.client_id, user="viewer")
        with self.sessions.begin() as session:
            session.get(db.User, "viewer").disabled = True
        self.assert_refused("invalid_grant", self.code_form(code))

    def test_a_repeated_scope_counts_once_in_the_order_given(self):
        raw = self.pending(self.client_id, scope="offline_access hestia.budget.read offline_access hestia.budget.read")
        distinct = ["offline_access", "hestia.budget.read"]
        self.assertEqual([scope["scope"] for scope in mcp_oauth.consent_view(raw)["scopes"]], distinct)
        with self.sessions() as session:
            self.assertEqual(session.get(db.McpOAuthRequest, mcp_oauth.digest(raw)).scopes, " ".join(distinct))
        redirect, grant_id, _ = mcp_oauth.decide(raw, username="admin", approve=True)
        body = self.exchange(self.code_form(query_value(redirect, "code")))
        self.assertEqual(body["scope"], " ".join(distinct))
        with self.sessions() as session:
            self.assertEqual(session.get(db.McpOAuthGrant, grant_id).scopes, " ".join(distinct))
            stored = session.scalars(select(db.McpOAuthToken.scopes).where(db.McpOAuthToken.grant_id == grant_id))
            self.assertEqual(set(stored), {" ".join(distinct)})
        refreshed = self.exchange({"grant_type": "refresh_token", "refresh_token": body["refresh_token"],
                                   "scope": "hestia.budget.read offline_access hestia.budget.read"})
        self.assertEqual(refreshed["scope"], "hestia.budget.read offline_access")

    def test_without_offline_access_no_refresh_token(self):
        code, _ = self.code(self.client_id, scope="hestia.budget.read")
        body = self.exchange(self.code_form(code))
        self.assertNotIn("refresh_token", body)
        self.assertEqual(body["scope"], "hestia.budget.read")

    def test_refresh_rotation_and_reuse_detection(self):
        first, grant_id = self.tokens(self.client_id, self.secret)
        refresh = {"grant_type": "refresh_token", "refresh_token": first["refresh_token"]}
        self.assert_refused("invalid_scope", {**refresh, "scope": "hestia.admin"})
        second = self.exchange(refresh)
        self.assertNotEqual(second["refresh_token"], first["refresh_token"])
        with self.sessions() as session:
            old = session.get(db.McpOAuthToken, mcp_oauth.digest(first["refresh_token"]))
            self.assertEqual(old.replaced_by, mcp_oauth.digest(second["refresh_token"]))
        third = self.exchange({"grant_type": "refresh_token", "refresh_token": second["refresh_token"]})
        reused = self.assert_refused("invalid_grant", refresh)
        self.assertEqual((reused.audit, reused.grant_id), ("mcp_refresh_reuse", grant_id))
        self.assertIsNone(mcp_oauth.authenticate_access(third["access_token"]))
        again = self.assert_refused("invalid_grant", refresh)
        self.assertIsNone(again.audit)
        self.assert_refused("invalid_grant", {"grant_type": "refresh_token", "refresh_token": third["refresh_token"]})

    def test_refresh_refusals(self):
        body, grant_id = self.tokens(self.client_id, self.secret)
        refresh = {"grant_type": "refresh_token", "refresh_token": body["refresh_token"]}
        self.assert_refused("invalid_grant", {"grant_type": "refresh_token", "refresh_token": "unknown"})
        self.assert_refused("invalid_grant", {"grant_type": "refresh_token", "refresh_token": body["access_token"]})
        other_id, other_secret = self.new_client()
        self.assert_refused("invalid_grant", refresh, client_id=other_id, secret=other_secret)
        with mock.patch.object(mcp_oauth, "_clock", return_value=mcp_oauth._clock() + mcp_oauth.REFRESH_TTL):
            with mock.patch.object(mcp_oauth, "_prune"):
                self.assert_refused("invalid_grant", refresh)
        with self.sessions.begin() as session:
            session.get(db.McpOAuthGrant, grant_id).scopes = "hestia.budget.read"
        self.assert_refused("invalid_grant", refresh)
        with self.sessions.begin() as session:
            session.get(db.McpOAuthGrant, grant_id).scopes = ALL_SCOPES
            session.get(db.User, "admin").disabled = True
        self.assert_refused("invalid_grant", refresh)
        with self.sessions.begin() as session:
            session.get(db.User, "admin").disabled = False
            session.get(db.McpOAuthToken, mcp_oauth.digest(body["refresh_token"])).revoked_at = 1.0
        self.assert_refused("invalid_grant", refresh)
        with self.sessions.begin() as session:
            session.get(db.McpOAuthToken, mcp_oauth.digest(body["refresh_token"])).revoked_at = None
            session.get(db.McpOAuthGrant, grant_id).revoked_at = 1.0
        self.assert_refused("invalid_grant", refresh)

    def test_refresh_scope_subset_narrows_only_the_access_token(self):
        first, _ = self.tokens(self.client_id, self.secret)
        refresh = {"grant_type": "refresh_token", "refresh_token": first["refresh_token"]}
        for scope in (" ", "hestia.admin", "hestia.budget.read hestia.admin"):
            with self.subTest(scope=scope):
                self.assert_refused("invalid_scope", {**refresh, "scope": scope})
        empty = self.exchange({**refresh, "scope": ""})  # an empty value counts as omitted
        self.assertEqual(empty["scope"], ALL_SCOPES)
        refresh = {"grant_type": "refresh_token", "refresh_token": empty["refresh_token"]}
        narrowed = self.exchange({**refresh, "scope": "hestia.budget.read hestia.budget.read"})
        self.assertEqual(narrowed["scope"], "hestia.budget.read")
        self.assertEqual(mcp_oauth.authenticate_access(narrowed["access_token"]).scopes,
                         frozenset({"hestia.budget.read"}))
        with self.sessions() as session:
            successor = session.get(db.McpOAuthToken, mcp_oauth.digest(narrowed["refresh_token"]))
            self.assertEqual(successor.scopes, ALL_SCOPES)
        full = self.exchange({"grant_type": "refresh_token", "refresh_token": narrowed["refresh_token"]})
        self.assertEqual(full["scope"], ALL_SCOPES)
        self.assertEqual(mcp_oauth.authenticate_access(full["access_token"]).scopes, frozenset(ALL_SCOPES.split()))

    def test_replay_after_predecessor_expiry_with_live_successor_is_reuse(self):
        first, grant_id = self.tokens(self.client_id, self.secret)
        start = mcp_oauth._clock()
        refresh = {"grant_type": "refresh_token", "refresh_token": first["refresh_token"]}
        with mock.patch.object(mcp_oauth, "_clock", return_value=start + mcp_oauth.REFRESH_TTL - 10):
            successor = self.exchange(refresh)
        with mock.patch.object(mcp_oauth, "_clock", return_value=start + mcp_oauth.REFRESH_TTL + 10):
            mcp_oauth.authorize(list(authorize_params(self.client_id).items()))  # prunes expired rows
            with self.sessions() as session:
                self.assertIsNotNone(session.get(db.McpOAuthToken, mcp_oauth.digest(first["refresh_token"])))
                self.assertIsNone(session.get(db.McpOAuthToken, mcp_oauth.digest(first["access_token"])))
            reused = self.assert_refused("invalid_grant", refresh)
            self.assertEqual((reused.audit, reused.grant_id, reused.commit), ("mcp_refresh_reuse", grant_id, True))
            self.assert_refused("invalid_grant", {"grant_type": "refresh_token",
                                                  "refresh_token": successor["refresh_token"]})
        with mock.patch.object(mcp_oauth, "_clock", return_value=start + 2 * mcp_oauth.REFRESH_TTL + 10):
            mcp_oauth.authorize(list(authorize_params(self.client_id).items()))
        with self.sessions() as session:
            self.assertEqual(session.scalars(select(db.McpOAuthToken)).all(), [])

    def test_origin_change_invalidates_codes_tokens_and_pending_requests(self):
        body, _ = self.tokens(self.client_id, self.secret)
        code, _ = self.code(self.client_id)
        pending = self.pending(self.client_id)
        consumed, _ = self.code(self.client_id)
        spent = self.exchange(self.code_form(consumed))
        successor = self.exchange({"grant_type": "refresh_token", "refresh_token": spent["refresh_token"]})
        moved = "https://moved.example.test"
        with mock.patch.dict(os.environ, {"HESTIA_PUBLIC_ORIGIN": moved}):
            # Replays against the new origin are refused without revoking the old-origin grant.
            for form in (self.code_form(consumed),
                         {"grant_type": "refresh_token", "refresh_token": spent["refresh_token"]}):
                with self.subTest(replay=form["grant_type"]):
                    refused = self.assert_refused("invalid_grant", {**form, "resource": moved + "/api/mcp"})
                    self.assertEqual((refused.audit, refused.commit), (None, False))
            self.assertIsNone(mcp_oauth.authenticate_access(body["access_token"]))
            for form in (self.code_form(code), {"grant_type": "refresh_token", "refresh_token": body["refresh_token"]}):
                with self.subTest(grant_type=form["grant_type"]):
                    self.assert_refused("invalid_grant", {**form, "resource": moved + "/api/mcp"})
            for action in (lambda: mcp_oauth.consent_view(pending),
                           lambda: mcp_oauth.decide(pending, username="admin", approve=True)):
                with self.assertRaises(OAuthError) as raised:
                    action()
                self.assertEqual(raised.exception.status, 404)
        self.assertIsNotNone(mcp_oauth.authenticate_access(body["access_token"]))
        self.assertIsNotNone(mcp_oauth.authenticate_access(successor["access_token"]))
        self.assertIn("access_token", self.exchange({"grant_type": "refresh_token",
                                                     "refresh_token": successor["refresh_token"]}))
        self.assertEqual(len(mcp_oauth.list_grants()), 3)  # no grant was revoked by the replays
        self.assertEqual(mcp_oauth.consent_view(pending)["client_name"], "Synthetic assistant")
        self.assertIn("access_token", self.exchange(self.code_form(code)))
        with self.sessions() as session:
            self.assertEqual({row.resource for row in session.scalars(select(db.McpOAuthGrant))}, {RESOURCE})

    def test_revoking_an_expired_access_token_keeps_the_grant(self):
        body, grant_id = self.tokens(self.client_id, self.secret)
        kwargs = {"client_id": self.client_id, "secret": self.secret, "method": "client_secret_post"}
        later = mcp_oauth._clock() + mcp_oauth.ACCESS_TTL + 1
        with mock.patch.object(mcp_oauth, "_clock", return_value=later):
            self.assertIsNone(mcp_oauth.revoke_token(body["access_token"], **kwargs))  # row not yet pruned
            with self.sessions() as session:
                self.assertIsNotNone(session.get(db.McpOAuthToken, mcp_oauth.digest(body["access_token"])))
            refreshed = self.exchange({"grant_type": "refresh_token", "refresh_token": body["refresh_token"]})
            with self.sessions() as session:
                self.assertIsNone(session.get(db.McpOAuthToken, mcp_oauth.digest(body["access_token"])))
            self.assertIsNone(mcp_oauth.revoke_token(body["access_token"], **kwargs))  # after pruning
            self.assertIsNotNone(mcp_oauth.authenticate_access(refreshed["access_token"]))
        with self.sessions() as session:
            self.assertIsNone(session.get(db.McpOAuthGrant, grant_id).revoked_at)

    def test_revocation_endpoint_service(self):
        body, grant_id = self.tokens(self.client_id, self.secret)
        kwargs = {"client_id": self.client_id, "secret": self.secret, "method": "client_secret_post"}
        self.assertIsNone(mcp_oauth.revoke_token("unknown", **kwargs))
        other_id, other_secret = self.new_client()
        self.assertIsNone(mcp_oauth.revoke_token(body["access_token"], client_id=other_id, secret=other_secret,
                                                 method="client_secret_post"))
        self.assertEqual(mcp_oauth.revoke_token(body["refresh_token"], **kwargs), grant_id)
        self.assertIsNone(mcp_oauth.revoke_token(body["access_token"], **kwargs))
        with self.assertRaises(OAuthError):
            mcp_oauth.revoke_token(body["access_token"], client_id=self.client_id, secret="x",
                                   method="client_secret_post")


class AccessTests(McpServiceBase):
    def setUp(self):
        super().setUp()
        self.client_id, self.secret = self.new_client()
        self.body, self.grant_id = self.tokens(self.client_id, self.secret, user="viewer")
        self.raw = self.body["access_token"]

    def test_another_writer_only_postpones_last_used(self):
        def last_used():
            with self.sessions() as session:
                return session.get(db.McpOAuthGrant, self.grant_id).last_used_at

        writer = sqlite3.connect(str(self.path), timeout=0.1, isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        self.assertEqual(mcp_oauth.authenticate_access(self.raw).username, "viewer")
        self.assertIsNone(last_used())
        writer.execute("ROLLBACK")
        self.assertEqual(mcp_oauth.authenticate_access(self.raw).username, "viewer")
        self.assertIsNotNone(last_used())

        broken = OperationalError("", None, sqlite3.OperationalError("synthetic disk error"))
        with (mock.patch.object(mcp_oauth, "_LAST_USED_RESOLUTION", 0.0),
              mock.patch.object(mcp_oauth, "_begin_immediate_or_fail", side_effect=broken),
              self.assertRaises(OperationalError)):
            mcp_oauth.authenticate_access(self.raw)

    def test_authenticate_and_last_used(self):
        for raw in (None, "Bearer x", "hmcp1." + "x" * 300, "hmcp1.unknown", self.body["refresh_token"]):
            with self.subTest(raw=raw):
                self.assertIsNone(mcp_oauth.authenticate_access(raw))
        access = mcp_oauth.authenticate_access(self.raw)
        self.assertEqual((access.username, access.grant_id, access.client_id),
                         ("viewer", self.grant_id, self.client_id))
        self.assertEqual(access.scopes, frozenset(ALL_SCOPES.split()))
        with self.sessions() as session:
            first = session.get(db.McpOAuthGrant, self.grant_id).last_used_at
        self.assertIsNotNone(first)
        with mock.patch.object(mcp_oauth, "_clock", return_value=first + 1):
            mcp_oauth.authenticate_access(self.raw)
        with mock.patch.object(mcp_oauth, "_clock", return_value=first + 61):
            mcp_oauth.authenticate_access(self.raw)
        with self.sessions() as session:
            self.assertEqual(session.get(db.McpOAuthGrant, self.grant_id).last_used_at, first + 61)
            token_hash = mcp_oauth.digest(self.raw)
            self.assertTrue(mcp_oauth.is_live(session, grant_id=self.grant_id, token_hash=token_hash,
                                              username="viewer"))
            self.assertFalse(mcp_oauth.is_live(session, grant_id="other", token_hash=token_hash, username="viewer"))
            self.assertFalse(mcp_oauth.is_live(session, grant_id=self.grant_id, token_hash=token_hash,
                                               username="admin"))
            self.assertFalse(mcp_oauth.is_live(session, grant_id=self.grant_id, token_hash="x", username="viewer"))
        with mock.patch.object(mcp_oauth, "_clock", return_value=first + mcp_oauth.ACCESS_TTL):
            self.assertIsNone(mcp_oauth.authenticate_access(self.raw))

    def test_is_live_rechecks_effective_scopes_and_revoked_legacy_device_grant(self):
        from hestia.budget import ingress_credential
        from hestia.budget.views import BudgetAccessDenied

        combined, combined_secret = self.new_client(allow_devices=True, allow_devices_with_budget=True)
        budget_body, budget_grant_id = self.tokens(
            combined, combined_secret, user="viewer", scope=mcp_oauth.SCOPE_BUDGET)
        both_body, both_grant_id = self.tokens(
            combined, combined_secret, user="viewer", scope=f"{mcp_oauth.SCOPE_DEVICES_WRITE} {mcp_oauth.SCOPE_BUDGET}")
        budget_hash = mcp_oauth.digest(budget_body["access_token"])
        both_hash = mcp_oauth.digest(both_body["access_token"])
        budget_ceiling = mcp_oauth.scope_ceiling({mcp_oauth.SCOPE_BUDGET})

        with self.sessions() as session:
            self.assertTrue(mcp_oauth.is_live(
                session, grant_id=budget_grant_id, token_hash=budget_hash, username="viewer",
                ceiling=budget_ceiling))
            self.assertTrue(mcp_oauth.is_live(
                session, grant_id=both_grant_id, token_hash=both_hash, username="viewer",
                ceiling=budget_ceiling))

        # Removing mcp_client_combined:<id> invalidates in-flight budget calls even before token expiry.
        with self.sessions.begin() as session:
            session.delete(session.get(db.AppMeta, mcp_oauth._combined_key(combined)))
        with self.sessions() as session:
            # Budget-only grant now has empty effective scopes.
            self.assertFalse(mcp_oauth.is_live(
                session, grant_id=budget_grant_id, token_hash=budget_hash, username="viewer",
                ceiling=budget_ceiling))
            # Combined grant retains devices.write (non-empty) but no longer satisfies the budget ceiling.
            self.assertFalse(mcp_oauth.is_live(
                session, grant_id=both_grant_id, token_hash=both_hash, username="viewer",
                ceiling=budget_ceiling))
            self.assertTrue(mcp_oauth.is_live(
                session, grant_id=both_grant_id, token_hash=both_hash, username="viewer",
                ceiling=mcp_oauth.scope_ceiling({mcp_oauth.SCOPE_DEVICES_WRITE})))
            credential = ingress_credential.IngressCredential(
                username="viewer", generation=None, owner="viewer",
                mcp_grant_id=both_grant_id, mcp_token_hash=both_hash, mcp_ceiling=budget_ceiling,
            )
            with ingress_credential.bound(credential), self.assertRaises(BudgetAccessDenied) as denied:
                ingress_credential.verify_request_binding(session, "viewer", "budget.view")
            self.assertEqual(denied.exception.status, 401)

        # A legacy pre-#719 client whose devices.write grant was revoked (and lacks the marker) stays isolated.
        legacy, legacy_secret = self.new_client(allow_devices=True)
        _, legacy_grant = self.tokens(legacy, legacy_secret, scope=mcp_oauth.SCOPE_DEVICES_WRITE)
        with self.sessions.begin() as session:
            session.delete(session.get(db.AppMeta, mcp_oauth._devices_key(legacy)))
            session.get(db.McpOAuthClient, legacy).scopes = mcp_oauth.SCOPE_BUDGET
            session.get(db.McpOAuthGrant, legacy_grant).revoked_at = 1.0
        with self.sessions() as session:
            self.assertNotIn(mcp_oauth.SCOPE_BUDGET,
                             mcp_oauth._client_scopes(session, session.get(db.McpOAuthClient, legacy)))

    def test_is_live_distinguishes_required_scope_when_permissions_alias(self):
        client_id, secret = self.new_client(allow_automations=True)
        body, grant_id = self.tokens(
            client_id, secret, user="viewer",
            scope=f"{mcp_oauth.SCOPE_AUTOMATIONS_READ} {mcp_oauth.SCOPE_AUTOMATIONS_WRITE}")
        token_hash = mcp_oauth.digest(body["access_token"])
        ceiling = mcp_oauth.scope_ceiling({mcp_oauth.SCOPE_AUTOMATIONS_WRITE})
        with self.sessions.begin() as session:
            session.get(db.McpOAuthGrant, grant_id).scopes = mcp_oauth.SCOPE_AUTOMATIONS_READ
        with self.sessions() as session:
            # Both automation scopes share ioc.configure, so ceiling alone still passes.
            self.assertTrue(mcp_oauth.is_live(
                session, grant_id=grant_id, token_hash=token_hash, username="viewer", ceiling=ceiling))
            self.assertTrue(mcp_oauth.is_live(
                session, grant_id=grant_id, token_hash=token_hash, username="viewer",
                ceiling=ceiling, required_scope=mcp_oauth.SCOPE_AUTOMATIONS_READ))
            self.assertFalse(mcp_oauth.is_live(
                session, grant_id=grant_id, token_hash=token_hash, username="viewer",
                ceiling=ceiling, required_scope=mcp_oauth.SCOPE_AUTOMATIONS_WRITE))

    def test_liveness_follows_token_grant_client_and_user(self):
        def mutate(change):
            with self.sessions.begin() as session:
                change(session)

        for change, undo in (
            (lambda s: setattr(s.get(db.McpOAuthToken, mcp_oauth.digest(self.raw)), "revoked_at", 1.0),
             lambda s: setattr(s.get(db.McpOAuthToken, mcp_oauth.digest(self.raw)), "revoked_at", None)),
            (lambda s: setattr(s.get(db.User, "viewer"), "disabled", True),
             lambda s: setattr(s.get(db.User, "viewer"), "disabled", False)),
            (lambda s: setattr(s.get(db.McpOAuthClient, self.client_id), "revoked_at", 1.0),
             lambda s: setattr(s.get(db.McpOAuthClient, self.client_id), "revoked_at", None)),
            (lambda s: setattr(s.get(db.McpOAuthGrant, self.grant_id), "revoked_at", 1.0),
             lambda s: setattr(s.get(db.McpOAuthGrant, self.grant_id), "revoked_at", None)),
        ):
            mutate(change)
            self.assertIsNone(mcp_oauth.authenticate_access(self.raw))
            mutate(undo)
            self.assertIsNotNone(mcp_oauth.authenticate_access(self.raw))


class GrantTests(McpServiceBase):
    def test_list_and_revoke_grants(self):
        client_id, secret = self.new_client()
        _, mine = self.tokens(client_id, secret, user="viewer")
        _, theirs = self.tokens(client_id, secret, user="admin")
        self.assertEqual([grant["id"] for grant in mcp_oauth.list_grants("viewer")], [mine])
        listed = mcp_oauth.list_grants()
        self.assertEqual({grant["id"] for grant in listed}, {mine, theirs})
        self.assertEqual(listed[0]["client_name"], "Synthetic assistant")
        self.assertFalse(mcp_oauth.revoke_grant(theirs, actor="viewer", admin=False))
        self.assertFalse(mcp_oauth.revoke_grant("unknown", actor="viewer", admin=True))
        self.assertTrue(mcp_oauth.revoke_grant(mine, actor="viewer", admin=False))
        self.assertFalse(mcp_oauth.revoke_grant(mine, actor="viewer", admin=False))
        self.assertTrue(mcp_oauth.revoke_grant(theirs, actor="viewer", admin=True))
        with self.sessions() as session:
            reasons = {row.id: row.revoked_reason for row in session.scalars(select(db.McpOAuthGrant))}
        self.assertEqual(reasons, {mine: mcp_oauth.REASON_USER, theirs: mcp_oauth.REASON_ADMIN})
        self.assertEqual(mcp_oauth.list_grants(), [])

    def test_account_credential_invalidation_revokes_grants(self):
        client_id, secret = self.new_client()
        body, grant_id = self.tokens(client_id, secret, user="viewer")
        self.assertEqual(store_sql.set_user_disabled("viewer", True, path=self.path), "ok")
        self.assertIsNone(mcp_oauth.authenticate_access(body["access_token"]))
        with self.sessions() as session:
            self.assertEqual(session.get(db.McpOAuthGrant, grant_id).revoked_reason, mcp_oauth.REASON_CREDENTIALS)
            self.assertTrue(all(row.revoked_at is not None for row in session.scalars(select(db.McpOAuthToken))))


class RetentionTests(McpServiceBase):
    def test_revoked_grants_prune_at_thirty_days_while_active_dead_and_shared_stay(self):
        start = 1_000_000.0
        with mock.patch.object(mcp_oauth, "_clock", return_value=start) as clock:
            active_id, active_secret = self.new_client()
            revoked_shared_id, _ = self.new_client()
            revoked_body, grant_revoked = self.tokens(active_id, active_secret, user="viewer")
            rotated_revoked = mcp_oauth.token(
                {"grant_type": "refresh_token", "refresh_token": revoked_body["refresh_token"],
                 "resource": RESOURCE},
                client_id=active_id, secret=active_secret, method="client_secret_post",
            )
            self.assertTrue(mcp_oauth.revoke_grant(grant_revoked, actor="viewer"))
            active_body, grant_active = self.tokens(active_id, active_secret, user="viewer")
            _, grant_dead = self.tokens(active_id, active_secret, user="admin")
            _, trigger_grant = self.tokens(active_id, active_secret, user="admin")
            self.assertTrue(mcp_oauth.revoke_client(revoked_shared_id))
            with self.sessions.begin() as session:
                for row in session.scalars(select(db.McpOAuthToken).where(db.McpOAuthToken.grant_id == grant_dead)):
                    row.expires_at = start + 1
                store_sql.append_audit_in_session(session, actor="viewer", action="mcp_grant_revoke",
                                                  target=grant_revoked, detail=mcp_oauth.REASON_USER, result="ok",
                                                  ts=start)

            clock.return_value = start + mcp_oauth.REVOKED_RETENTION - 1
            mcp_oauth.authorize(list(authorize_params(active_id).items()))
            with self.sessions() as session:
                self.assertIsNotNone(session.get(db.McpOAuthGrant, grant_revoked))
                self.assertTrue(session.scalars(select(db.McpOAuthToken).where(
                    db.McpOAuthToken.grant_id == grant_revoked)).all())

            clock.return_value = start + mcp_oauth.REVOKED_RETENTION
            self.assertTrue(mcp_oauth.revoke_grant(trigger_grant, actor="admin"))
            with self.sessions() as session:
                self.assertIsNone(session.get(db.McpOAuthGrant, grant_revoked))
                self.assertEqual(session.scalars(select(db.McpOAuthToken).where(
                    db.McpOAuthToken.grant_id == grant_revoked)).all(), [])
                self.assertIsNotNone(session.get(db.McpOAuthClient, active_id))
                self.assertIsNotNone(session.get(db.McpOAuthGrant, grant_active))
                self.assertIsNotNone(session.get(db.McpOAuthGrant, grant_dead))
                self.assertEqual(session.scalars(select(db.McpOAuthToken).where(
                    db.McpOAuthToken.grant_id == grant_dead)).all(), [])
                self.assertIsNotNone(session.get(db.McpOAuthClient, revoked_shared_id))
                self.assertEqual([row.target for row in session.scalars(select(db.Audit))], [grant_revoked])

            self.assertEqual({client["client_id"] for client in mcp_oauth.list_clients()},
                             {active_id, revoked_shared_id})
            for stale_token in (revoked_body["refresh_token"], rotated_revoked["refresh_token"]):
                with self.assertRaises(OAuthError) as raised:
                    mcp_oauth.token({"grant_type": "refresh_token", "refresh_token": stale_token,
                                     "resource": RESOURCE},
                                    client_id=active_id, secret=active_secret, method="client_secret_post")
                self.assertEqual(raised.exception.code, "invalid_grant")

            refreshed = mcp_oauth.token({"grant_type": "refresh_token", "refresh_token": active_body["refresh_token"],
                                         "resource": RESOURCE},
                                        client_id=active_id, secret=active_secret, method="client_secret_post")
            self.assertIsNotNone(mcp_oauth.authenticate_access(refreshed["access_token"]))
            clock.return_value = start + mcp_oauth.REVOKED_RETENTION + mcp_oauth.MEMBER_REGISTRATION_WINDOW
            mcp_oauth.authorize(list(authorize_params(active_id).items()))
            self.assertIn(revoked_shared_id, {client["client_id"] for client in mcp_oauth.list_clients()})

    def test_pruning_revoked_legacy_device_grant_persists_device_isolation(self):
        start = 2_000_000.0
        with mock.patch.object(mcp_oauth, "_clock", return_value=start) as clock:
            legacy_id, legacy_secret = self.new_client(allow_devices=True)
            other_id, other_secret = self.new_client()
            _, legacy_grant_1 = self.tokens(legacy_id, legacy_secret, scope=mcp_oauth.SCOPE_DEVICES_WRITE)
            _, legacy_grant_2 = self.tokens(legacy_id, legacy_secret, scope=mcp_oauth.SCOPE_DEVICES_WRITE)
            _, trigger_grant = self.tokens(other_id, other_secret, user="admin")
            with self.sessions.begin() as session:
                session.delete(session.get(db.AppMeta, mcp_oauth._devices_key(legacy_id)))
                session.get(db.McpOAuthClient, legacy_id).scopes = (
                    f"{mcp_oauth.SCOPE_BUDGET} {mcp_oauth.SCOPE_OFFLINE}"
                )
            self.assertTrue(mcp_oauth.revoke_grant(legacy_grant_1, actor="admin"))
            self.assertTrue(mcp_oauth.revoke_grant(legacy_grant_2, actor="admin"))

            clock.return_value = start + mcp_oauth.REVOKED_RETENTION
            self.assertTrue(mcp_oauth.revoke_grant(trigger_grant, actor="admin"))
            with self.sessions() as session:
                self.assertIsNone(session.get(db.McpOAuthGrant, legacy_grant_1))
                self.assertIsNone(session.get(db.McpOAuthGrant, legacy_grant_2))
                marker = session.get(db.AppMeta, mcp_oauth._devices_key(legacy_id))
                self.assertIsNotNone(marker)
                self.assertEqual(marker.value, "1")
                scopes = mcp_oauth._client_scopes(session, session.get(db.McpOAuthClient, legacy_id))
                for forbidden in mcp_oauth.NOT_WITH_DEVICES:
                    self.assertNotIn(forbidden, scopes)

    def test_revoked_refresh_successor_does_not_keep_expired_predecessor_live(self):
        start = 2_000_000.0
        with mock.patch.object(mcp_oauth, "_clock", return_value=start) as clock:
            client_id, secret = self.new_client()
            first, grant_id = self.tokens(client_id, secret, user="viewer")
            clock.return_value = start + 86400
            second = mcp_oauth.token({"grant_type": "refresh_token", "refresh_token": first["refresh_token"],
                                      "resource": RESOURCE},
                                     client_id=client_id, secret=secret, method="client_secret_post")
            clock.return_value = start + 80 * 86400
            self.assertTrue(mcp_oauth.revoke_grant(grant_id, actor="viewer"))

            # Past first token's 90d expiry while second token is still within 90d+1d and grant is <30d revoked.
            clock.return_value = start + mcp_oauth.REFRESH_TTL + 1
            mcp_oauth.authorize(list(authorize_params(client_id).items()))
            with self.sessions() as session:
                self.assertIsNotNone(session.get(db.McpOAuthGrant, grant_id))
                self.assertIsNone(session.get(db.McpOAuthToken, mcp_oauth.digest(first["refresh_token"])))
                self.assertIsNotNone(session.get(db.McpOAuthToken, mcp_oauth.digest(second["refresh_token"])))


class DeviceIsolationAuditTests(McpServiceBase):
    """Regressions for Codex audit of #717: mutable SQLite scope rows never bypass device isolation."""

    def test_widened_pending_request_is_narrowed_or_refused_at_consent_and_decision(self):
        client_id, _ = self.new_client(allow_devices=True)
        allowed_scope = f"{mcp_oauth.SCOPE_DEVICES_WRITE} {mcp_oauth.SCOPE_OFFLINE}"
        raw = self.pending(client_id, scope=allowed_scope)
        with self.sessions.begin() as session:
            session.get(db.McpOAuthRequest, mcp_oauth.digest(raw)).scopes = (
                f"{allowed_scope} {mcp_oauth.SCOPE_BUDGET} {mcp_oauth.SCOPE_RECEIPTS_READ}"
            )
        view = mcp_oauth.consent_view(raw, username="admin")
        self.assertEqual([item["scope"] for item in view["scopes"]],
                         [mcp_oauth.SCOPE_DEVICES_WRITE, mcp_oauth.SCOPE_OFFLINE])
        redirect, grant_id, _ = mcp_oauth.decide(raw, username="admin", approve=True)
        self.assertIsNotNone(query_value(redirect, "code"))
        with self.sessions() as session:
            self.assertEqual(session.get(db.McpOAuthGrant, grant_id).scopes, allowed_scope)

        # If every scope on a mutated pending request is forbidden, viewing and approving fail closed (denying works).
        only_budget = self.pending(client_id, scope=allowed_scope)
        with self.sessions.begin() as session:
            session.get(db.McpOAuthRequest, mcp_oauth.digest(only_budget)).scopes = mcp_oauth.SCOPE_BUDGET
        with self.assertRaises(OAuthError) as raised:
            mcp_oauth.consent_view(only_budget, username="admin")
        self.assertEqual(raised.exception.code, "invalid_scope")
        with self.assertRaises(OAuthError) as raised:
            mcp_oauth.decide(only_budget, username="admin", approve=True)
        self.assertEqual(raised.exception.code, "invalid_scope")
        denied, no_grant, _ = mcp_oauth.decide(only_budget, username="admin", approve=False)
        self.assertEqual(query_value(denied, "error"), "access_denied")
        self.assertIsNone(no_grant)

    def test_widened_grant_and_tokens_are_rechecked_on_code_refresh_and_access(self):
        client_id, secret = self.new_client(allow_devices=True)
        allowed_scope = f"{mcp_oauth.SCOPE_DEVICES_WRITE} {mcp_oauth.SCOPE_OFFLINE}"
        code, grant_id = self.code(client_id, scope=allowed_scope)
        with self.sessions.begin() as session:
            session.get(db.McpOAuthGrant, grant_id).scopes = (
                f"{allowed_scope} {mcp_oauth.SCOPE_BUDGET} {mcp_oauth.SCOPE_RECEIPTS}"
            )
        body = mcp_oauth.token({"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK,
                                "code_verifier": VERIFIER, "resource": RESOURCE},
                               client_id=client_id, secret=secret, method="client_secret_post")
        self.assertEqual(body["scope"], allowed_scope)
        self.assertEqual(mcp_oauth.authenticate_access(body["access_token"]).scopes,
                         frozenset({mcp_oauth.SCOPE_DEVICES_WRITE, mcp_oauth.SCOPE_OFFLINE}))

        # Widening both the refresh token row and grant row still cannot refresh into budget/receipt scopes.
        with self.sessions.begin() as session:
            session.get(db.McpOAuthToken, mcp_oauth.digest(body["refresh_token"])).scopes = (
                f"{allowed_scope} {mcp_oauth.SCOPE_BUDGET}"
            )
        with self.assertRaises(OAuthError) as raised:
            mcp_oauth.token({"grant_type": "refresh_token", "refresh_token": body["refresh_token"],
                             "scope": mcp_oauth.SCOPE_BUDGET, "resource": RESOURCE},
                            client_id=client_id, secret=secret, method="client_secret_post")
        self.assertEqual(raised.exception.code, "invalid_scope")
        refreshed = mcp_oauth.token({"grant_type": "refresh_token", "refresh_token": body["refresh_token"],
                                     "resource": RESOURCE},
                                    client_id=client_id, secret=secret, method="client_secret_post")
        self.assertEqual(refreshed["scope"], allowed_scope)

        # Widening the live access token row alongside the grant row is still stripped on authenticate_access.
        with self.sessions.begin() as session:
            session.get(db.McpOAuthToken, mcp_oauth.digest(refreshed["access_token"])).scopes = (
                f"{allowed_scope} {mcp_oauth.SCOPE_BUDGET} {mcp_oauth.SCOPE_RECEIPTS_READ}"
            )
        self.assertEqual(mcp_oauth.authenticate_access(refreshed["access_token"]).scopes,
                         frozenset({mcp_oauth.SCOPE_DEVICES_WRITE, mcp_oauth.SCOPE_OFFLINE}))

        # Empty intersection refuses code exchange, refresh, and bearer authentication.
        empty_code, empty_grant = self.code(client_id, scope=allowed_scope)
        with self.sessions.begin() as session:
            session.get(db.McpOAuthGrant, empty_grant).scopes = mcp_oauth.SCOPE_BUDGET
        with self.assertRaises(OAuthError) as raised:
            mcp_oauth.token({"grant_type": "authorization_code", "code": empty_code, "redirect_uri": CALLBACK,
                             "code_verifier": VERIFIER, "resource": RESOURCE},
                            client_id=client_id, secret=secret, method="client_secret_post")
        self.assertEqual(raised.exception.code, "invalid_grant")
        with self.sessions.begin() as session:
            session.get(db.McpOAuthGrant, grant_id).scopes = mcp_oauth.SCOPE_BUDGET
        self.assertIsNone(mcp_oauth.authenticate_access(refreshed["access_token"]))
        with self.assertRaises(OAuthError) as raised:
            mcp_oauth.token({"grant_type": "refresh_token", "refresh_token": refreshed["refresh_token"],
                             "resource": RESOURCE},
                            client_id=client_id, secret=secret, method="client_secret_post")
        self.assertEqual(raised.exception.code, "invalid_grant")

    def test_device_isolation_survives_client_scope_removal_and_combined_opt_in_deletion(self):
        client_id, _ = self.new_client(allow_devices=True)
        with self.sessions.begin() as session:
            session.get(db.McpOAuthClient, client_id).scopes = (
                f"{mcp_oauth.SCOPE_BUDGET} {mcp_oauth.SCOPE_OFFLINE}"
            )
        listed = {item["client_id"]: item for item in mcp_oauth.list_clients()}[client_id]
        for forbidden in mcp_oauth.NOT_WITH_DEVICES:
            self.assertNotIn(forbidden, listed["scopes"])

        # Legacy client without AppMeta device marker stays isolated while an active device-write grant exists.
        legacy_id, _ = self.new_client(allow_devices=True)
        self.code(legacy_id, scope=f"{mcp_oauth.SCOPE_DEVICES_WRITE} {mcp_oauth.SCOPE_OFFLINE}")
        with self.sessions.begin() as session:
            session.delete(session.get(db.AppMeta, mcp_oauth._devices_key(legacy_id)))
            session.get(db.McpOAuthClient, legacy_id).scopes = (
                f"{mcp_oauth.SCOPE_BUDGET} {mcp_oauth.SCOPE_OFFLINE}"
            )
        legacy = {item["client_id"]: item for item in mcp_oauth.list_clients()}[legacy_id]
        for forbidden in mcp_oauth.NOT_WITH_DEVICES:
            self.assertNotIn(forbidden, legacy["scopes"])

        # Deleting mcp_client_combined:<id> snaps a combined client back to isolated mode even if scopes omit devices.
        combined_id, _ = self.new_client(allow_devices=True, allow_receipts=True, allow_devices_with_budget=True)
        with self.sessions.begin() as session:
            session.delete(session.get(db.AppMeta, mcp_oauth._combined_key(combined_id)))
            session.get(db.McpOAuthClient, combined_id).scopes = (
                f"{mcp_oauth.SCOPE_BUDGET} {mcp_oauth.SCOPE_OFFLINE}"
            )
        combined = {item["client_id"]: item for item in mcp_oauth.list_clients()}[combined_id]
        for forbidden in mcp_oauth.NOT_WITH_DEVICES:
            self.assertNotIn(forbidden, combined["scopes"])
