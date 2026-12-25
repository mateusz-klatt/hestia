"""Consent and administration endpoints of the remote MCP connector (browser session only)."""
from __future__ import annotations

import json
from unittest import mock

from hestia import api_contract, auth, db, mcp_admin_api, mcp_oauth, store_sql, web
from tests.mcp_fixture import CALLBACK, ORIGIN, SECRET, McpHttpBase, query_value

JSON = {"Content-Type": "application/json"}


class _Base(McpHttpBase):
    v2 = False

    async def asyncSetUp(self):
        await super().asyncSetUp()
        with self.sessions.begin() as session:  # disabling the last admin is refused: keep a spare one
            session.add(db.User(username="spare", password_hash="unused", role="admin"))
        if self.v2:
            store_sql.activate_catalog_compat(path=self.path)
            store_sql.activate_sessions_v2(path=self.path)
        self.client_id, self.secret = self.new_client()

    def cookie(self, user):
        extra = {}
        if self.v2:
            with self.sessions() as session:
                extra = {"generation": session.get(db.User, user).credential_generation, "purpose": "browser"}
        token = auth.make_session(user, now=web._now(), secret=SECRET, **extra)
        return {"Cookie": "hestia_session=" + token, "Origin": ORIGIN}

    async def get(self, path, user="admin", headers=None):
        return await self.client.get(path, headers={**self.cookie(user), **(headers or {})})

    async def post(self, path, body, user="admin", headers=None):
        return await self.client.post(path, data=json.dumps(body),
                                      headers={**self.cookie(user), **JSON, **(headers or {})})


class LegacyConsentHttpTests(_Base):
    async def test_legacy_sessions_cannot_consent_before_or_after_a_reset(self):
        """Review r2 (P1): a legacy cookie carries nothing a reset could invalidate, so it never consents."""
        raw = self.pending(self.client_id)
        headers = {**self.cookie("viewer"), **JSON, mcp_admin_api.REQUEST_HEADER: raw}
        refusal = (403, {"ok": False, "error": "mcp_sign_in_again"})
        for reset in (False, True):
            if reset:
                self.assertTrue(store_sql.set_user_password("viewer", "synthetic-new-hash", path=self.path))
            with self.subTest(reset=reset):
                shown = await self.client.get(mcp_admin_api.PATH_CONSENT, headers=headers)
                self.assertEqual((shown.status, await shown.json()), refusal)
                for path in (mcp_admin_api.PATH_CONSENT_APPROVE, mcp_admin_api.PATH_CONSENT_DENY):
                    response = await self.client.post(path, data=json.dumps({"request": raw}), headers=headers)
                    self.assertEqual((response.status, await response.json()), refusal)
        self.assertEqual(mcp_oauth.list_grants(), [])
        self.assertEqual(mcp_oauth.consent_view(raw)["client_name"], "Synthetic assistant")
        bearer = {"Authorization": "Bearer " + auth.make_session("viewer", now=web._now(), secret=SECRET)}
        refused = await self.client.get(mcp_admin_api.PATH_CONSENT, headers={**bearer, **headers})
        self.assertEqual((refused.status, await refused.json()), (403, {"ok": False, "error": "browser_session_required"}))


class ConsentHttpTests(_Base):
    v2 = True

    async def test_the_same_v2_cookie_stops_at_a_real_reset(self):
        raw = self.pending(self.client_id)
        headers = {**self.cookie("viewer"), **JSON, mcp_admin_api.REQUEST_HEADER: raw}
        self.assertEqual((await self.client.get(mcp_admin_api.PATH_CONSENT, headers=headers)).status, 200)
        self.assertTrue(store_sql.set_user_password("viewer", "synthetic-new-hash", path=self.path))
        self.assertEqual((await self.client.get(mcp_admin_api.PATH_CONSENT, headers=headers)).status, 401)
        approved = await self.client.post(mcp_admin_api.PATH_CONSENT_APPROVE, data=json.dumps({"request": raw}),
                                          headers=headers)
        self.assertEqual(approved.status, 401)
        self.assertEqual(mcp_oauth.list_grants(), [])

    async def test_consent_view_and_decisions(self):
        raw = self.pending(self.client_id)
        header = {mcp_admin_api.REQUEST_HEADER: raw}
        bearer = {"Authorization": "Bearer " + auth.make_session("viewer", now=web._now(), secret=SECRET)}
        refused = await self.client.get(mcp_admin_api.PATH_CONSENT, headers={**bearer, **header})
        self.assertEqual((refused.status, await refused.json()), (403, {"ok": False, "error": "browser_session_required"}))
        self.assertEqual((await self.get(mcp_admin_api.PATH_CONSENT, "viewer")).status, 400)
        unknown = await self.get(mcp_admin_api.PATH_CONSENT, "viewer", {mcp_admin_api.REQUEST_HEADER: "hmcq1.x"})
        self.assertEqual((unknown.status, await unknown.json()),
                         (404, {"ok": False, "error": "mcp_request_not_found"}))
        shown = await self.get(mcp_admin_api.PATH_CONSENT, "viewer", header)
        self.assertEqual(shown.status, 200)
        self.assertEqual(shown.headers["Cache-Control"], "no-store")
        api_contract.McpConsentRequestView.model_validate(await shown.json())
        bad = await self.post(mcp_admin_api.PATH_CONSENT_APPROVE, {"request": 1}, "viewer")
        self.assertEqual((bad.status, await bad.json()), (400, {"ok": False, "error": "mcp_invalid_request"}))
        unframed = await self.client.post(mcp_admin_api.PATH_CONSENT_APPROVE, data="{}",
                                          headers={**self.cookie("viewer"), "Content-Type": "text/plain"})
        self.assertEqual(unframed.status, 415)
        self.rt.audit_engine = object()
        with mock.patch("hestia.mcp_api._audit") as audit:
            approved = await self.post(mcp_admin_api.PATH_CONSENT_APPROVE, {"request": raw}, "viewer")
            self.assertEqual(approved.status, 200)
            decision = api_contract.McpConsentDecision.model_validate(await approved.json())
            self.assertTrue(decision.redirect_to.startswith(CALLBACK + "?code=hmcc1."))
            again = await self.post(mcp_admin_api.PATH_CONSENT_DENY, {"request": raw}, "viewer")
            self.assertEqual(again.status, 404)
            denied = await self.post(mcp_admin_api.PATH_CONSENT_DENY, {"request": self.pending(self.client_id)},
                                     "viewer")
        self.assertEqual(query_value((await denied.json())["redirect_to"], "error"), "access_denied")
        self.assertEqual([call.args[2] for call in audit.call_args_list], ["mcp_grant_approve", "mcp_grant_deny"])
        self.assertEqual(audit.call_args_list[0].kwargs["detail"], self.client_id)


class AdminHttpTests(_Base):
    async def test_clients(self):
        self.assertEqual((await self.get(mcp_admin_api.PATH_CLIENTS, "viewer")).status, 403)
        listed = await self.get(mcp_admin_api.PATH_CLIENTS)
        self.assertEqual(listed.status, 200)
        self.assertEqual(len(api_contract.McpClients.model_validate(await listed.json()).clients), 1)
        created = await self.post(mcp_admin_api.PATH_CLIENTS, {
            "name": "Synthetic ChatGPT", "preset": "chatgpt", "auth_method": "client_secret_basic",
            "redirect_uris": ["https://chatgpt.com/connector/oauth/callback"]})
        self.assertEqual(created.status, 200, await created.text())
        result = api_contract.McpClientCreated.model_validate(await created.json())
        self.assertTrue(result.client_secret.startswith("hmcs1."))
        self.assertNotIn(mcp_oauth.SCOPE_RECEIPTS, result.client.scopes)
        self.assertNotIn(mcp_oauth.SCOPE_AUTOMATIONS_WRITE, result.client.scopes)
        for option, scope, since, before in (
                ("allow_receipts", mcp_oauth.SCOPE_RECEIPTS, "0.97.0", "0.95.0"),
                ("allow_automations", mcp_oauth.SCOPE_AUTOMATIONS_WRITE, "0.112.0", "0.110.0"),
                ("allow_devices", mcp_oauth.SCOPE_DEVICES_WRITE, "0.125.0", "0.123.0"),
                ("allow_devices_with_budget", mcp_oauth.SCOPE_DEVICES_WRITE, "0.134.0", "0.132.0")):
            for allow in (False, True):
                body = {"name": "Synthetic", "preset": "claude", "auth_method": "client_secret_post", option: allow}
                if option == "allow_devices_with_budget":
                    body["allow_devices"] = True
                response = await self.post(mcp_admin_api.PATH_CLIENTS, body,
                                           headers={"X-Hestia-Contract-Version": since})
                scopes = (await response.json())["client"]["scopes"]
                expected_writes = [scope] if (allow or option == "allow_devices_with_budget") else []
                self.assertEqual([name for name in scopes if name.endswith(".write")], expected_writes)
                if option == "allow_devices_with_budget":
                    self.assertEqual(mcp_oauth.SCOPE_BUDGET in scopes, allow)
                    self.assertEqual(mcp_oauth.SCOPE_RECEIPTS_READ in scopes, allow)
                for version in ({}, {"X-Hestia-Contract-Version": before}, {"X-Hestia-Contract-Version": "x"}):
                    old = await self.post(mcp_admin_api.PATH_CLIENTS, body, headers=version)
                    self.assertEqual((old.status, (await old.json())["error"]), (400, "mcp_invalid_request"))
        alone = await self.post(mcp_admin_api.PATH_CLIENTS, {
            "name": "Synthetic", "preset": "claude", "auth_method": "client_secret_post",
            "allow_devices_with_budget": True}, headers={"X-Hestia-Contract-Version": "0.134.0"})
        self.assertEqual((alone.status, (await alone.json())["error"]), (400, "mcp_client_invalid"))
        combined = await self.post(mcp_admin_api.PATH_CLIENTS, {
            "name": "Synthetic All", "preset": "chatgpt", "auth_method": "client_secret_basic",
            "allow_receipts": True, "allow_automations": True, "allow_devices": True,
            "allow_devices_with_budget": True}, headers={"X-Hestia-Contract-Version": "0.134.0"})
        self.assertEqual(combined.status, 200, await combined.text())
        self.assertEqual(set((await combined.json())["client"]["scopes"]), set(mcp_oauth.SCOPES_SUPPORTED))
        invalid = await self.post(mcp_admin_api.PATH_CLIENTS, {"name": "x", "preset": "custom",
                                                               "auth_method": "client_secret_post"})
        self.assertEqual((invalid.status, await invalid.json()), (400, {"ok": False, "error": "mcp_client_invalid"}))
        revoked = await self.post(mcp_admin_api.PATH_CLIENT_REVOKE, {"client_id": result.client.client_id})
        self.assertEqual((revoked.status, await revoked.json()), (200, {"ok": True}))
        missing = await self.post(mcp_admin_api.PATH_CLIENT_REVOKE, {"client_id": result.client.client_id})
        self.assertEqual((missing.status, await missing.json()), (404, {"ok": False, "error": "mcp_client_not_found"}))
        bearer = {"Authorization": "Bearer " + auth.make_session("admin", now=web._now(), secret=SECRET)}
        self.assertEqual((await self.client.get(mcp_admin_api.PATH_CLIENTS, headers=bearer)).status, 403)
        self.assertEqual((await self.client.get(mcp_admin_api.PATH_GRANTS, headers=bearer)).status, 403)
        for path in (mcp_admin_api.PATH_CLIENTS, mcp_admin_api.PATH_CLIENT_REVOKE, mcp_admin_api.PATH_GRANT_REVOKE):
            response = await self.client.post(path, data="{}", headers={**bearer, **JSON})
            self.assertEqual(response.status, 403, path)

    async def test_grants(self):
        _, mine = self.tokens(self.client_id, self.secret, user="viewer")
        _, theirs = self.tokens(self.client_id, self.secret, user="admin")
        own = await self.get(mcp_admin_api.PATH_GRANTS, "viewer")
        self.assertEqual([grant.id for grant in api_contract.McpGrants.model_validate(await own.json()).grants],
                         [mine])
        everyone = await (await self.get(mcp_admin_api.PATH_GRANTS)).json()
        self.assertEqual({grant["id"] for grant in everyone["grants"]}, {mine, theirs})
        refused = await self.post(mcp_admin_api.PATH_GRANT_REVOKE, {"grant_id": theirs}, "viewer")
        self.assertEqual((refused.status, await refused.json()), (404, {"ok": False, "error": "mcp_grant_not_found"}))
        self.assertEqual((await self.post(mcp_admin_api.PATH_GRANT_REVOKE, {"grant_id": mine}, "viewer")).status, 200)
        self.assertEqual((await self.post(mcp_admin_api.PATH_GRANT_REVOKE, {"grant_id": theirs})).status, 200)
        self.assertEqual(mcp_oauth.list_grants(), [])


    async def test_mutations_need_the_public_origin(self):
        """Review r1 #7: in both session phases, a foreign or missing Origin is refused before the handler."""
        routes = (mcp_admin_api.PATH_CONSENT_APPROVE, mcp_admin_api.PATH_CONSENT_DENY,
                  mcp_admin_api.PATH_GRANT_REVOKE, mcp_admin_api.PATH_CLIENTS, mcp_admin_api.PATH_CLIENT_REVOKE)
        raw = self.pending(self.client_id)
        for path in routes:
            for origin in ("https://other.example.test", None):
                headers = {**self.cookie("admin"), **JSON}
                if origin is None:
                    del headers["Origin"]
                else:
                    headers["Origin"] = origin
                with self.subTest(path=path, origin=origin), mock.patch.object(mcp_oauth, "decide") as decide:
                    response = await self.client.post(path, data=json.dumps({"request": raw}), headers=headers)
                    self.assertEqual((response.status, await response.json()),
                                     (403, {"ok": False, "error": "origin_required"}))
                    decide.assert_not_called()
        self.assertEqual(mcp_oauth.consent_view(raw)["client_name"], "Synthetic assistant")

    async def test_session_revoked_while_the_body_is_read_changes_nothing(self):
        """Review r1 #2: a disable/reset that commits after ingress refuses the write with 401."""
        raw = self.pending(self.client_id)
        originals = {name: getattr(mcp_oauth, name) for name in ("decide", "create_client", "revoke_client")}

        def racing(name, user):
            def call(*args, **kwargs):
                self.assertIsInstance(kwargs["browser"], mcp_oauth.BrowserSession)
                self.assertEqual(store_sql.set_user_disabled(user, True, path=self.path), "ok")
                try:
                    return originals[name](*args, **kwargs)
                finally:
                    self.assertEqual(store_sql.set_user_disabled(user, False, path=self.path), "ok")
            return call

        cases = (
            ("decide", "viewer", mcp_admin_api.PATH_CONSENT_APPROVE, {"request": raw}),
            ("create_client", "admin", mcp_admin_api.PATH_CLIENTS,
             {"name": "Synthetic", "preset": "claude", "auth_method": "client_secret_post"}),
            ("revoke_client", "admin", mcp_admin_api.PATH_CLIENT_REVOKE, {"client_id": self.client_id}),
        )
        for name, user, path, body in cases:
            expected = (401, {"ok": False, "error": "mcp_session_invalid"})
            if name == "decide" and not self.v2:
                expected = (403, {"ok": False, "error": "mcp_sign_in_again"})  # never reaches the store
            with self.subTest(name=name), mock.patch.object(mcp_oauth, name, racing(name, user)):
                response = await self.post(path, body, user)
                self.assertEqual((response.status, await response.json()), expected)
        self.assertEqual(mcp_oauth.list_grants(), [])
        self.assertEqual([client["revoked_at"] for client in mcp_oauth.list_clients()], [None])
        self.assertEqual(mcp_oauth.consent_view(raw)["client_name"], "Synthetic assistant")


    async def test_grant_admin_is_decided_in_the_store_transaction(self):
        """Review r2: an administrator demoted between ingress and the store call is a plain user there."""
        _, mine = self.tokens(self.client_id, self.secret, user="admin")
        _, theirs = self.tokens(self.client_id, self.secret, user="viewer")
        originals = {name: getattr(mcp_oauth, name) for name in ("list_grants", "revoke_grant")}

        def demoting(name):
            def call(*args, **kwargs):
                self.assertEqual(store_sql.set_user_role("admin", "viewer", path=self.path), "ok")
                try:
                    return originals[name](*args, **kwargs)
                finally:
                    self.assertEqual(store_sql.set_user_role("admin", "admin", path=self.path), "ok")
            return call

        with mock.patch.object(mcp_oauth, "list_grants", demoting("list_grants")):
            listed = await (await self.get(mcp_admin_api.PATH_GRANTS)).json()
        self.assertEqual([grant["id"] for grant in listed["grants"]], [mine])
        with mock.patch.object(mcp_oauth, "revoke_grant", demoting("revoke_grant")):
            refused = await self.post(mcp_admin_api.PATH_GRANT_REVOKE, {"grant_id": theirs})
        self.assertEqual((refused.status, await refused.json()), (404, {"ok": False, "error": "mcp_grant_not_found"}))
        self.assertEqual({grant["id"] for grant in mcp_oauth.list_grants()}, {mine, theirs})
        with mock.patch.object(mcp_oauth, "user_admin", side_effect=mcp_oauth.OAuthError("mcp_session_invalid", 401)):
            for response in (await self.get(mcp_admin_api.PATH_GRANTS),
                             await self.post(mcp_admin_api.PATH_GRANT_REVOKE, {"grant_id": theirs})):
                self.assertEqual((response.status, await response.json()),
                                 (401, {"ok": False, "error": "mcp_session_invalid"}))


class CatalogAdminHttpTests(AdminHttpTests):
    v2 = True
