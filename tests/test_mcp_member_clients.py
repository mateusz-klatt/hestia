"""A household member's own MCP connector clients (#557): who registers, sees, approves and ends them."""
from __future__ import annotations

import time
from unittest import mock

from sqlalchemy import delete, select

from hestia import api_contract, authz, db, mcp_admin_api, mcp_oauth, store_sql
from hestia.mcp_oauth import BrowserSession, OAuthError
from tests.mcp_fixture import ALL_SCOPES, CALLBACK, RESOURCE, VERIFIER, McpServiceBase, query_value
from tests.test_mcp_admin_api import JSON, _Base

CONNECT = mcp_oauth.PERMISSION_CONNECT
METHOD = "client_secret_post"
CLAUDE_CALLBACK, = mcp_oauth.PRESETS["claude"]
VERSION = {"X-Hestia-Contract-Version": api_contract.MCP_MEMBERS_VERSION_LABEL}


class _Members:
    """``member`` and ``other`` may connect their own assistants, ``viewer`` may not."""

    def add_members(self):
        with self.sessions.begin() as session:
            for name in ("member", "other"):
                session.add(db.User(username=name, password_hash="unused", role="viewer"))
        store_sql.activate_catalog_compat(path=self.path)
        self.allow("member")
        self.allow("other")

    def allow(self, user, *installation, connect=True, budget=()):
        """What the permission editor does: ``user`` holds exactly these permissions afterwards."""
        grants = [{"permission_id": name, "target_owner": None} for name in (*installation, *[CONNECT] * connect)]
        grants += [{"permission_id": name, "target_owner": "admin"} for name in budget]
        store_sql.replace_user_grants(user, grants, actor="admin", path=self.path)

    def register(self, user, *, preset="claude", **changes):
        """Register over the store as ``user``; an administrator's client is everybody's."""
        options = {"name": "Synthetic assistant", "redirect_uris": [], "auth_method": METHOD, **changes}
        return mcp_oauth.create_client(preset=preset, actor=user, browser=BrowserSession(user), **options)

    def refused(self, status, code, call, *args, **kwargs):
        with self.assertRaises(OAuthError) as raised:
            call(*args, **kwargs)
        self.assertEqual((raised.exception.status, raised.exception.code), (status, code))

    def request(self, client_id):
        return self.pending(client_id, redirect_uri=CLAUDE_CALLBACK)

    def approved_code(self, client_id, user):
        redirect, grant_id, _ = mcp_oauth.decide(self.request(client_id), username=user, approve=True)
        return query_value(redirect, "code"), grant_id

    def exchange(self, client_id, secret, **form):
        return mcp_oauth.token({"resource": RESOURCE, **form}, client_id=client_id, secret=secret, method=METHOD)

    def exchange_code(self, client_id, secret, code):
        return self.exchange(client_id, secret, grant_type="authorization_code", code=code,
                             redirect_uri=CLAUDE_CALLBACK, code_verifier=VERIFIER)

    def connect(self, client_id, secret, user):
        """A finished connection: the token answer and the grant."""
        code, grant_id = self.approved_code(client_id, user)
        return self.exchange_code(client_id, secret, code), grant_id


class MemberClientTests(_Members, McpServiceBase):
    def setUp(self):
        super().setUp()
        self.add_members()

    def audit_rows(self):
        with self.sessions() as session:
            return [(row.actor, row.action, row.target, row.detail, row.result)
                    for row in session.scalars(select(db.Audit).order_by(db.Audit.id))]

    def assert_works(self, access_token, works=True):
        """Both checks of an MCP call: at its start, and again inside the tool's own transaction."""
        access = mcp_oauth.authenticate_access(access_token)
        self.assertIs(access is not None, works)
        with self.sessions() as session:
            token = session.get(db.McpOAuthToken, mcp_oauth.digest(access_token))
            grant = session.get(db.McpOAuthGrant, token.grant_id)
            self.assertIs(mcp_oauth.is_live(session, grant_id=grant.id, token_hash=token.token_hash,
                                            username=grant.username), works)

    def assert_every_path_closed(self, client_id, secret, *, raw, code, tokens):
        self.assert_works(tokens["access_token"], works=False)
        self.refused(400, "invalid_request", self.request, client_id)
        self.refused(404, "mcp_request_not_found", mcp_oauth.consent_view, raw, username="member")
        self.refused(404, "mcp_request_not_found", mcp_oauth.decide, raw, username="member", approve=True)
        self.refused(401, "invalid_client", self.exchange_code, client_id, secret, code)
        self.refused(401, "invalid_client", self.exchange, client_id, secret, grant_type="refresh_token",
                     refresh_token=tokens["refresh_token"])
        self.refused(401, "invalid_client", mcp_oauth.revoke_token, tokens["access_token"], client_id=client_id,
                     secret=secret, method=METHOD)

    def test_a_members_client_is_theirs_and_an_administrators_is_everybodys(self):
        view, secret = self.register("member")
        self.assertEqual((view["owner"], view["created_by"], view["redirect_uris"]),
                         ("member", "member", [CLAUDE_CALLBACK]))
        tokens, grant_id = self.connect(view["client_id"], secret, "member")
        self.assert_works(tokens["access_token"])
        self.assertEqual([(grant["id"], grant["username"]) for grant in mcp_oauth.list_grants()],
                         [(grant_id, "member")])
        self.allow("admin", "system.manage_users")
        view, secret = self.register("admin", preset="custom", redirect_uris=[CALLBACK], allow_automations=True)
        self.assertIsNone(view["owner"])
        for user in ("admin", "member", "viewer"):
            self.assert_works(self.tokens(view["client_id"], secret, user=user)[0]["access_token"])

    def test_only_the_owner_sees_and_decides_a_request(self):
        client_id = self.register("member")[0]["client_id"]
        raw = self.request(client_id)
        for user in ("other", "admin", "viewer", None):
            with self.subTest(user=user):
                self.refused(403, "mcp_client_owner_only", mcp_oauth.consent_view, raw, username=user)
                for approve in (True, False):
                    self.refused(403, "mcp_client_owner_only", mcp_oauth.decide, raw, username=user, approve=approve)
        self.refused(404, "mcp_request_not_found", mcp_oauth.consent_view, raw + "x", username="other")
        self.assertEqual(mcp_oauth.list_grants(), [])
        self.assertEqual(mcp_oauth.consent_view(raw, username="member")["client_name"], "Synthetic assistant")
        self.assertIsNotNone(mcp_oauth.decide(raw, username="member", approve=True)[1])

    def test_a_member_sees_and_revokes_only_their_own_clients(self):
        mine, theirs, shared = (self.register(user)[0]["client_id"] for user in ("member", "other", "admin"))
        member, admin = BrowserSession("member"), BrowserSession("admin")
        self.assertEqual([client["client_id"] for client in mcp_oauth.list_clients(browser=member)], [mine])
        self.assertEqual({client["client_id"]: client["owner"] for client in mcp_oauth.list_clients(browser=admin)},
                         {mine: "member", theirs: "other", shared: None})
        for client_id in (theirs, shared, "unknown"):
            self.assertFalse(mcp_oauth.revoke_client(client_id, browser=member))
        self.assertEqual({client["revoked_at"] for client in mcp_oauth.list_clients()}, {None})
        self.assertTrue(mcp_oauth.revoke_client(mine, browser=member))
        self.assertTrue(mcp_oauth.revoke_client(theirs, browser=admin))

    def test_without_either_permission_everything_is_refused(self):
        client_id = self.register("member")[0]["client_id"]
        viewer = BrowserSession("viewer")
        self.refused(403, "mcp_forbidden", self.register, "viewer")
        self.refused(403, "mcp_forbidden", mcp_oauth.list_clients, browser=viewer)
        self.refused(403, "mcp_forbidden", mcp_oauth.revoke_client, client_id, browser=viewer)
        self.refused(401, "mcp_session_invalid", mcp_oauth.list_clients, browser=BrowserSession("member", 1))

    def test_a_member_chooses_claude_or_chatgpt_and_nothing_else(self):
        for changes in ({"preset": "custom", "redirect_uris": [CALLBACK]}, {"redirect_uris": [CALLBACK]},
                        {"allow_automations": True}, {"allow_automations": True, "allow_receipts": True},
                        {"allow_devices": True}, {"allow_devices_with_budget": True},
                        {"allow_devices": True, "allow_devices_with_budget": True}):
            with self.subTest(changes=changes):
                self.refused(400, "mcp_client_invalid", self.register, "member", **changes)
        self.assertEqual(mcp_oauth.list_clients(), [])
        for preset in ("claude", "chatgpt"):
            view, _ = self.register("member", preset=preset)
            self.assertEqual(view["redirect_uris"], list(mcp_oauth.PRESETS[preset]))
            self.assertEqual([scope for scope in view["scopes"] if scope.endswith(".write")], [])

    def test_receipts_need_the_members_own_permission(self):
        for budget in ((), ("budget.receipts.view",)):
            self.allow("member", budget=budget)
            with self.subTest(budget=budget):
                self.refused(403, "mcp_forbidden", self.register, "member", allow_receipts=True)
        self.allow("member", budget=("budget.receipts.add",))
        self.assertIn(mcp_oauth.SCOPE_RECEIPTS, self.register("member", allow_receipts=True)[0]["scopes"])
        self.assertNotIn(mcp_oauth.SCOPE_RECEIPTS, self.register("member")[0]["scopes"])

    def test_at_most_five_active_clients(self):
        first, *_ = [self.register("member")[0]["client_id"] for _ in range(mcp_oauth.MAX_MEMBER_CLIENTS)]
        self.refused(409, "mcp_client_limit", self.register, "member")
        self.assertEqual(self.register("other")[0]["owner"], "other")
        for _ in range(mcp_oauth.MAX_MEMBER_CLIENTS + 1):
            self.assertIsNone(self.register("admin")[0]["owner"])
        self.assertTrue(mcp_oauth.revoke_client(first, browser=BrowserSession("member")))
        self.assertEqual(self.register("member")[0]["owner"], "member")
        self.refused(409, "mcp_client_limit", self.register, "member")

    def test_at_most_ten_registrations_in_24_hours(self):
        """Revoked clients count too, and the window moves with the clock."""
        member, start = BrowserSession("member"), 2_000_000_000.0
        with mock.patch.object(mcp_oauth, "_clock", return_value=start) as clock:
            for minute in range(mcp_oauth.MAX_MEMBER_REGISTRATIONS):
                clock.return_value = start + 60 * minute
                self.assertTrue(mcp_oauth.revoke_client(self.register("member")[0]["client_id"], browser=member))
            for later in (60 * minute, mcp_oauth.MEMBER_REGISTRATION_WINDOW - 1):
                clock.return_value = start + later
                self.refused(429, "mcp_client_rate", self.register, "member")
            self.assertEqual(self.register("other")[0]["owner"], "other")
            clock.return_value = start + mcp_oauth.MEMBER_REGISTRATION_WINDOW
            self.assertEqual(self.register("member")[0]["owner"], "member")
            self.refused(429, "mcp_client_rate", self.register, "member")

    def test_losing_the_permission_ends_everything_and_giving_it_back_revives_nothing(self):
        view, secret = self.register("member")
        client_id = view["client_id"]
        tokens, grant_id = self.connect(client_id, secret, "member")
        state = {"raw": self.request(client_id), "code": self.approved_code(client_id, "member")[0], "tokens": tokens}
        shared_id, shared_secret = self.new_client()
        shared = self.tokens(shared_id, shared_secret, user="member")[0]["access_token"]
        theirs = self.connect(*self.credentials("other"), "other")[0]["access_token"]
        never_used = self.register("member")[0]["client_id"]
        gone = self.register("member")[0]["client_id"]
        self.assertTrue(mcp_oauth.revoke_client(gone, browser=BrowserSession("member")))
        with self.sessions() as session:
            earlier = session.get(db.McpOAuthClient, gone).revoked_at
        for connect in (False, True):
            self.allow("member", "ioc.view", connect=connect)
            with self.subTest(connect=connect):
                self.assert_every_path_closed(client_id, secret, **state)
                self.assert_works(shared)
                self.assert_works(theirs)
        with self.sessions() as session:
            self.assertEqual(session.get(db.McpOAuthGrant, grant_id).revoked_reason, mcp_oauth.REASON_PERMISSION)
            self.assertIsNotNone(session.get(db.McpOAuthClient, client_id).revoked_at)
            self.assertEqual(session.get(db.McpOAuthClient, gone).revoked_at, earlier)
        self.assertCountEqual(self.audit_rows(), [("admin", "mcp_client_revoke", ended, "permission_removed", "ok")
                                             for ended in (client_id, never_used)])
        self.assertEqual(self.register("member")[0]["owner"], "member")

    def credentials(self, user):
        view, secret = self.register(user)
        return view["client_id"], secret

    def test_the_permission_and_the_clients_go_together_or_not_at_all(self):
        client_id, secret = self.credentials("member")
        access_token = self.connect(client_id, secret, "member")[0]["access_token"]
        for step in ((mcp_oauth, "_revoke_grants"), (store_sql, "append_audit_in_session")):
            with (self.subTest(step=step[1]), mock.patch.object(*step, side_effect=RuntimeError("synthetic failure"))):
                with self.assertRaises(RuntimeError):
                    self.allow("member", connect=False)
                self.assert_works(access_token)
        # With two clients, the record of the first is already written when the second one fails.
        second_id, secret = self.credentials("member")
        second = self.connect(second_id, secret, "member")[0]["access_token"]
        failure = [mock.DEFAULT, RuntimeError("synthetic failure")]
        with (mock.patch.object(store_sql, "append_audit_in_session", wraps=store_sql.append_audit_in_session,
                                side_effect=failure) as append, self.assertRaises(RuntimeError)):
            self.allow("member", connect=False)
        self.assertEqual(append.call_count, 2)
        for token in (access_token, second):
            self.assert_works(token)
        self.allow("member", "ioc.view")
        self.assert_works(access_token)
        self.assertEqual(self.audit_rows(), [])

    def test_the_permission_counts_on_every_path_even_without_the_editor(self):
        client_id, secret = self.credentials("member")
        code = self.approved_code(client_id, "member")[0]
        state = {"raw": self.request(client_id), "code": code, "tokens": self.connect(client_id, secret, "member")[0]}
        with self.sessions.begin() as session:
            session.execute(delete(db.PermissionGrant).where(db.PermissionGrant.username == "member",
                                                             db.PermissionGrant.permission_id == CONNECT))
        self.assert_every_path_closed(client_id, secret, **state)

    def test_a_disabled_owner_keeps_the_client_but_nobody_can_use_it(self):
        client_id, secret = self.credentials("member")
        code = self.approved_code(client_id, "member")[0]
        state = {"raw": self.request(client_id), "code": code, "tokens": self.connect(client_id, secret, "member")[0]}
        self.assertEqual(store_sql.set_user_disabled("member", True, path=self.path), "ok")
        self.assert_every_path_closed(client_id, secret, **state)
        self.assertEqual(store_sql.set_user_disabled("member", False, path=self.path), "ok")
        self.assert_works(state["tokens"]["access_token"], works=False)
        self.refused(400, "invalid_grant", self.exchange_code, client_id, secret, code)
        self.assert_works(self.connect(client_id, secret, "member")[0]["access_token"])

    def test_a_new_password_ends_the_connection_and_keeps_the_client(self):
        client_id, secret = self.credentials("member")
        tokens = self.connect(client_id, secret, "member")[0]
        self.assertTrue(store_sql.set_user_password("member", "synthetic-new-hash", path=self.path))
        self.assert_works(tokens["access_token"], works=False)
        self.assert_works(self.connect(client_id, secret, "member")[0]["access_token"])

    def test_a_former_administrator_keeps_nothing_but_their_own(self):
        """What they registered as an administrator stays everybody's: it works, but they no longer manage it."""
        with self.sessions.begin() as session:
            session.add(db.User(username="spare", password_hash="unused", role="admin"))
            session.flush()
            session.add(db.PermissionGrant(username="spare", permission_id="system.manage_users"))
        shared, secret = self.register("spare", preset="custom", redirect_uris=[CALLBACK])
        access_token = self.tokens(shared["client_id"], secret, user="other")[0]["access_token"]
        self.allow("spare")
        spare = BrowserSession("spare")
        self.assert_works(access_token)
        self.assertEqual(mcp_oauth.list_clients(browser=spare), [])
        self.assertFalse(mcp_oauth.revoke_client(shared["client_id"], browser=spare))
        self.assertEqual(self.register("spare")[0]["owner"], "spare")

    def test_revoked_member_clients_wait_thirty_days_and_keep_the_daily_cap(self):
        start = 1_000_000.0
        with mock.patch.object(mcp_oauth, "_clock", return_value=start) as clock:
            gone, gone_secret = self.credentials("member")
            gone_tokens, gone_grant = self.connect(gone, gone_secret, "member")
            self.assertTrue(mcp_oauth.revoke_client(gone, browser=BrowserSession("member")))
            kept, kept_secret = self.credentials("member")
            kept_tokens, kept_grant = self.connect(kept, kept_secret, "member")
            trigger = self.register("member")[0]["client_id"]

            clock.return_value = start + mcp_oauth.REVOKED_RETENTION - 1
            self.request(kept)
            with self.sessions() as session:
                self.assertIsNotNone(session.get(db.McpOAuthClient, gone))
                self.assertIsNotNone(session.get(db.McpOAuthGrant, gone_grant))

            clock.return_value = start + mcp_oauth.REVOKED_RETENTION
            other_initial = self.register("other")[0]["client_id"]
            self.assertTrue(mcp_oauth.revoke_client(other_initial, browser=BrowserSession("other")))
            with self.sessions() as session:
                self.assertIsNone(session.get(db.McpOAuthClient, gone))
                self.assertIsNone(session.get(db.McpOAuthGrant, gone_grant))
                self.assertIsNotNone(session.get(db.McpOAuthClient, kept))
                self.assertIsNotNone(session.get(db.McpOAuthGrant, kept_grant))
            kept_refreshed = self.exchange(kept, kept_secret, grant_type="refresh_token",
                                           refresh_token=kept_tokens["refresh_token"])
            self.assert_works(kept_refreshed["access_token"])
            self.refused(401, "invalid_client", self.exchange, gone, gone_secret,
                         grant_type="refresh_token", refresh_token=gone_tokens["refresh_token"])

            base = start + mcp_oauth.REVOKED_RETENTION + mcp_oauth.MEMBER_REGISTRATION_WINDOW
            with mock.patch.object(mcp_oauth, "REVOKED_RETENTION", 60):
                clock.return_value = base
                for _ in range(mcp_oauth.MAX_MEMBER_REGISTRATIONS):
                    client_id = self.register("other")[0]["client_id"]
                    self.assertTrue(mcp_oauth.revoke_client(client_id, browser=BrowserSession("other")))
                clock.return_value = base + 120
                self.refused(429, "mcp_client_rate", self.register, "other")

                clock.return_value = base + mcp_oauth.MEMBER_REGISTRATION_WINDOW - 1
                self.request(kept)
                with self.sessions() as session:
                    remaining = session.scalars(select(db.McpOAuthClient.client_id)
                                                .where(db.McpOAuthClient.owner == "other")).all()
                self.assertEqual(len(remaining), mcp_oauth.MAX_MEMBER_REGISTRATIONS)
                self.refused(429, "mcp_client_rate", self.register, "other")

                clock.return_value = base + mcp_oauth.MEMBER_REGISTRATION_WINDOW
                fresh = self.register("other")[0]["client_id"]
                with self.sessions() as session:
                    self.assertEqual(session.scalars(select(db.McpOAuthClient.client_id)
                                                     .where(db.McpOAuthClient.owner == "other")).all(), [fresh])

            t_audit = base + 2 * mcp_oauth.MEMBER_REGISTRATION_WINDOW
            clock.return_value = t_audit
            self.allow("other", connect=False)
            with self.sessions() as session:
                self.assertIsNotNone(session.get(db.McpOAuthClient, fresh).revoked_at)
            audit_before = [row for row in self.audit_rows() if row[1] == "mcp_client_revoke"]
            self.assertEqual(len(audit_before), 1)

            clock.return_value = t_audit + mcp_oauth.REVOKED_RETENTION
            self.assertTrue(mcp_oauth.revoke_client(trigger, browser=BrowserSession("member")))
            with self.sessions() as session:
                self.assertIsNone(session.get(db.McpOAuthClient, fresh))
            self.assertEqual([row for row in self.audit_rows() if row[1] == "mcp_client_revoke"], audit_before)

    def test_child_rows_keep_stale_grant_and_member_client_until_cleared(self):
        start = 1_000_000.0
        far = start + 2 * mcp_oauth.REVOKED_RETENTION
        with mock.patch.object(mcp_oauth, "_clock", return_value=start) as clock:
            client_id, secret = self.credentials("member")
            admin_client, _ = self.new_client()
            _, grant_id = self.connect(client_id, secret, "member")
            self.assertTrue(mcp_oauth.revoke_client(client_id, browser=BrowserSession("member")))
            with self.sessions.begin() as session:
                session.add(db.McpOAuthCode(code_hash="code-hold", grant_id=grant_id, redirect_uri=CLAUDE_CALLBACK,
                                            code_challenge="c", expires_at=far + 10, consumed_at=None))
                session.add(db.McpOAuthToken(token_hash="token-hold", grant_id=grant_id, kind="access",
                                             family_id="fam-hold", scopes=ALL_SCOPES, created_at=start,
                                             expires_at=far + 10, used_at=None, replaced_by=None, revoked_at=None))
                session.add(db.McpOAuthRequest(id_hash="req-hold", client_id=client_id, redirect_uri=CLAUDE_CALLBACK,
                                               state="s", scopes=ALL_SCOPES, code_challenge="c", resource=RESOURCE,
                                               created_at=start, expires_at=far + 10, decided_at=None))
                session.add(db.McpReceiptSubmission(client_id=client_id, actor="member", owner="member",
                                                    key_hash="k-hold", fingerprint="fp", receipt_id="r1",
                                                    created_at=start))

            clock.return_value = far
            self.pending(admin_client)
            with self.sessions() as session:
                self.assertIsNotNone(session.get(db.McpOAuthGrant, grant_id))
                self.assertIsNotNone(session.get(db.McpOAuthClient, client_id))

            with self.sessions.begin() as session:
                session.delete(session.get(db.McpOAuthCode, "code-hold"))
            self.pending(admin_client)
            with self.sessions() as session:
                self.assertIsNotNone(session.get(db.McpOAuthGrant, grant_id))
                self.assertIsNotNone(session.get(db.McpOAuthClient, client_id))

            with self.sessions.begin() as session:
                session.delete(session.get(db.McpOAuthToken, "token-hold"))
            self.pending(admin_client)
            with self.sessions() as session:
                self.assertIsNone(session.get(db.McpOAuthGrant, grant_id))
                self.assertIsNotNone(session.get(db.McpOAuthClient, client_id))

            with self.sessions.begin() as session:
                session.delete(session.get(db.McpOAuthRequest, "req-hold"))
            self.pending(admin_client)
            with self.sessions() as session:
                self.assertIsNotNone(session.get(db.McpOAuthClient, client_id))

            with self.sessions.begin() as session:
                session.add(db.McpOAuthGrant(id="grant-hold", client_id=client_id, username="member",
                                             scopes=ALL_SCOPES, resource=RESOURCE, created_at=start,
                                             last_used_at=None, revoked_at=far - 1,
                                             revoked_reason=mcp_oauth.REASON_USER))
                session.execute(delete(db.McpReceiptSubmission).where(db.McpReceiptSubmission.client_id == client_id))
            self.pending(admin_client)
            with self.sessions() as session:
                self.assertIsNotNone(session.get(db.McpOAuthClient, client_id))

            with self.sessions.begin() as session:
                session.delete(session.get(db.McpOAuthGrant, "grant-hold"))
            self.pending(admin_client)
            with self.sessions() as session:
                self.assertIsNone(session.get(db.McpOAuthClient, client_id))


class PolicyPhaseTests(_Members, McpServiceBase):
    """The permission needs the catalog, and only the permission editor changes it."""

    def setUp(self):
        super().setUp()
        with self.sessions.begin() as session:
            session.add(db.User(username="member", password_hash="unused", role="viewer"))
            session.flush()
            session.add(db.PermissionGrant(username="member", permission_id=CONNECT))

    def test_the_legacy_phase_knows_only_administrators(self):
        self.refused(403, "mcp_forbidden", self.register, "member")
        self.refused(403, "mcp_forbidden", mcp_oauth.list_clients, browser=BrowserSession("member"))
        self.assertIsNone(self.register("admin")[0]["owner"])

    def test_a_role_change_in_the_compat_phase_leaves_the_permission_alone(self):
        store_sql.activate_catalog_compat(path=self.path)
        view, secret = self.register("member")
        self.connect(view["client_id"], secret, "member")
        self.assertEqual(store_sql.set_user_role("member", "operator", path=self.path), "ok")
        with self.sessions() as session:
            self.assertEqual(authz.policy_phase(session), authz.POLICY_PHASE_COMPAT)
            self.assertTrue(mcp_oauth.may_connect(session, "member"))
            self.assertIsNone(session.get(db.McpOAuthClient, view["client_id"]).revoked_at)
        self.connect(view["client_id"], secret, "member")


class MemberHttpTests(_Members, _Base):
    v2 = True

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.add_members()
        self.body = {"name": "Synthetic", "preset": "claude", "auth_method": METHOD}

    async def answer(self, response, status=200):
        self.assertEqual(response.status, status, await response.text())
        return await response.json()

    async def create(self, user, headers=VERSION, **changes):
        return await self.post(mcp_admin_api.PATH_CLIENTS, {**self.body, **changes}, user, headers)

    async def test_a_member_registers_lists_and_revokes_their_own_clients(self):
        with mock.patch("hestia.mcp_api._audit") as audit:
            self.rt.audit_engine = object()
            created = api_contract.McpClientCreated.model_validate(await self.answer(await self.create("member")))
            self.assertEqual((created.client.owner, created.client.created_by), ("member", "member"))
            listed = await self.answer(await self.get(mcp_admin_api.PATH_CLIENTS, "member", VERSION))
            self.assertEqual([client.client_id for client in api_contract.McpClients.model_validate(listed).clients],
                             [created.client.client_id])
            other = await self.answer(await self.get(mcp_admin_api.PATH_CLIENTS, "other", VERSION))
            self.assertEqual(other, {"clients": []})
            for client_id in (created.client.client_id, "unknown"):
                refused = await self.post(mcp_admin_api.PATH_CLIENT_REVOKE, {"client_id": client_id}, "other")
                self.assertEqual(await self.answer(refused, 404), {"ok": False, "error": "mcp_client_not_found"})
            everyone = await self.answer(await self.get(mcp_admin_api.PATH_CLIENTS, headers=VERSION))
            self.assertEqual({client["owner"] for client in everyone["clients"]}, {None, "member"})
            await self.answer(await self.post(mcp_admin_api.PATH_CLIENT_REVOKE,
                                              {"client_id": created.client.client_id}, "member"))
        self.assertEqual([call.args[1:3] for call in audit.call_args_list],
                         [("member", "mcp_client_create"), ("member", "mcp_client_revoke")])

    async def test_only_user_administrators_read_that_a_permission_ended_a_client(self):
        self.rt.audit_engine = self.engine
        lost, by_hand = (self.register("member")[0]["client_id"] for _ in range(2))
        self.assertTrue(mcp_oauth.revoke_client(by_hand))
        store_sql.append_audit(self.engine, actor="admin", action="mcp_client_revoke", target=by_hand, ts=time.time())
        self.allow("other", "system.audit.view")
        self.allow("member", connect=False)
        # Another action with the same detail says nothing about anybody's permissions.
        store_sql.append_audit(self.engine, actor="admin", action="name", target="7", ts=time.time(),
                               detail=mcp_oauth.REASON_PERMISSION)
        for user, targets in (("admin", ["7", lost, by_hand]), ("other", ["7", by_hand])):
            with self.subTest(user=user):
                events = (await self.answer(await self.get("/api/audit", user)))["events"]
                self.assertEqual([event["target"] for event in events], targets)

    async def test_an_older_contract_does_not_see_the_owner(self):
        for headers in ({}, {"X-Hestia-Contract-Version": "0.112.0"}, {"X-Hestia-Contract-Version": "x"}):
            with self.subTest(headers=headers):
                created = await self.answer(await self.create("member", headers))
                self.assertNotIn("owner", created["client"])
                listed = await self.answer(await self.get(mcp_admin_api.PATH_CLIENTS, "member", headers))
                self.assertTrue(listed["clients"])
                for client in listed["clients"]:
                    self.assertNotIn("owner", client)

    async def test_refusals_have_their_own_codes(self):
        for changes, status, code in (({"preset": "custom", "redirect_uris": [CALLBACK]}, 400, "mcp_client_invalid"),
                                      ({"allow_automations": True}, 400, "mcp_client_invalid"),
                                      ({"allow_receipts": True}, 403, "mcp_forbidden")):
            with self.subTest(changes=changes):
                refused = await self.create("member", **changes)
                self.assertEqual(await self.answer(refused, status), {"ok": False, "error": code})
        for limit, status, code in (("MAX_MEMBER_CLIENTS", 409, "mcp_client_limit"),
                                    ("MAX_MEMBER_REGISTRATIONS", 429, "mcp_client_rate")):
            with self.subTest(limit=limit), mock.patch.object(mcp_oauth, limit, 0):
                self.assertEqual(await self.answer(await self.create("member"), status), {"ok": False, "error": code})

    async def test_without_a_permission_the_routes_are_closed(self):
        client_id = (await self.answer(await self.create("member")))["client"]["client_id"]
        for response in (await self.get(mcp_admin_api.PATH_CLIENTS, "viewer"), await self.create("viewer"),
                         await self.post(mcp_admin_api.PATH_CLIENT_REVOKE, {"client_id": client_id}, "viewer")):
            self.assertEqual(response.status, 403)
        self.assertEqual({client["revoked_at"] for client in mcp_oauth.list_clients()}, {None})

    async def test_the_store_decides_again_after_the_route(self):
        original = mcp_oauth.list_clients

        def permission_goes(**kwargs):
            self.allow("member", connect=False)
            return original(**kwargs)

        with mock.patch.object(mcp_oauth, "list_clients", permission_goes):
            refused = await self.get(mcp_admin_api.PATH_CLIENTS, "member")
        self.assertEqual(await self.answer(refused, 403), {"ok": False, "error": "mcp_forbidden"})

    async def test_consent_tells_nobody_else_whose_client_it_is(self):
        created = await self.answer(await self.create("member"))
        raw = self.request(created["client"]["client_id"])
        shown = {mcp_admin_api.REQUEST_HEADER: raw}
        for user in ("other", "admin"):
            responses = [await self.get(mcp_admin_api.PATH_CONSENT, user, shown)]
            for path in (mcp_admin_api.PATH_CONSENT_APPROVE, mcp_admin_api.PATH_CONSENT_DENY):
                responses.append(await self.post(path, {"request": raw}, user))
            for response in responses:
                self.assertEqual(await self.answer(response, 403), {"ok": False, "error": "mcp_client_owner_only"})
        view = await self.answer(await self.get(mcp_admin_api.PATH_CONSENT, "member", shown))
        self.assertEqual(view["client_name"], "Synthetic")
        decision = await self.answer(await self.post(mcp_admin_api.PATH_CONSENT_APPROVE, {"request": raw}, "member"))
        self.assertTrue(decision["redirect_to"].startswith(CLAUDE_CALLBACK + "?code="))

    async def test_an_mcp_call_stops_with_the_permission(self):
        created = await self.answer(await self.create("member"))
        tokens, _ = self.connect(created["client"]["client_id"], created["client_secret"], "member")
        self.assertEqual(tokens["scope"], ALL_SCOPES)
        headers = {**JSON, "Authorization": "Bearer " + tokens["access_token"]}
        for connect, status in ((True, 200), (False, 401), (True, 401)):
            self.allow("member", connect=connect)
            response = await self.client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                                              headers=headers)
            self.assertEqual(response.status, status)
