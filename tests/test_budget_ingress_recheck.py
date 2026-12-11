"""In-transaction re-check of the ingress browser-session credential (#410).

A session valid at ingress whose credential generation is bumped (or whose user is
disabled) before the budget transaction must get the ingress 401 and change nothing.
Synthetic data and temporary SQLite only.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import FrozenInstanceError, replace
import json
import os
import sqlite3
from pathlib import Path
import tempfile
import uuid
from types import SimpleNamespace
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

from hestia import api_contract, auth, db, store_sql, web
from hestia.budget import (analytics_api, consent_api, gmail_api, household_api, ingress_credential,
                           payslip_api, receipt_api)
from hestia.budget import api
from hestia.budget.client import BudgetAPIError
from hestia.budget.consent_control import BudgetConsentControlStore
from hestia.budget import consent_service
from hestia.budget.consent_store import BudgetConsentStore
from hestia.budget.gmail_worker import ParsedText
from hestia.budget.ingress_credential import (IngressCredential, bound, bound_credential, from_session_context,
                                              verify_bound_credential, verify_ingress_credential)
from hestia.budget.store import BudgetStore
from hestia.budget.views import BudgetAccessDenied
from tests import test_budget_consent_api as consent_fixture
from tests import test_budget_household as household_fixture
from tests.app_startup import quiet_startup
from tests.test_budget_api import ORIGIN, PRIVATE_A, SECRET
from tests.test_budget_consent_service import SESSION_ID, ServiceCase
from tests.test_budget_consent_store import AUTH
from tests.test_budget_payslip_api import _payslip_text
from tests.test_budget_receipts import receipt_text
from tests.test_budget_store import configuration, prepare_selected

_NOT_SIGNED_IN = {"ok": False, "error": "budget_not_signed_in"}
_SIGNED_OUT = "budget_not_signed_in"


def _failure(call):
    """Return everything a caller could observe about the refusal."""
    try:
        call()
    except BudgetAccessDenied as exc:
        return type(exc), exc.status, exc.args, str(exc)
    raise AssertionError("expected BudgetAccessDenied")


class IngressCredentialHelperTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        _, self.sessions = db.init_db(Path(directory.name) / "ingress.db")
        with self.sessions.begin() as session:
            session.add_all([
                db.User(username="alice", password_hash="unused", role="admin", credential_generation=3),
                db.User(username="off", password_hash="unused", role="admin", disabled=True, credential_generation=3),
                db.AuthSessionRevocation(jti=_REVOKED_JTI, username="alice", expires_at=2_000_000_000,
                                         revoked_at=1_700_000_000.0),
            ])

    def check(self, credential):
        with self.sessions() as session:
            verify_ingress_credential(session, credential)

    def test_legacy_phase_checks_only_an_enabled_user(self):
        self.check(IngressCredential("alice", None))

    def test_v2_generation_match_passes(self):
        self.check(IngressCredential("alice", 3))

    def test_unexpired_session_in_the_current_phase_passes(self):
        self.check(IngressCredential("alice", 3, expires_at=ingress_credential._now() + 60,
                                     session_phase=store_sql.SESSION_PHASE_LEGACY))

    def test_a_live_jti_passes_and_is_frozen(self):
        credential = IngressCredential("alice", 3, jti=_LIVE_JTI)
        self.assertEqual(credential.jti, _LIVE_JTI)
        self.assertIsNone(IngressCredential("alice", 3).jti)
        self.check(credential)
        with self.assertRaises(FrozenInstanceError):
            credential.jti = None  # type: ignore[misc]

    def test_every_refusal_is_the_same_401(self):
        cases = {
            "v2 mismatch": IngressCredential("alice", 4),
            "disabled": IngressCredential("off", 3),
            "disabled legacy": IngressCredential("off", None),
            "missing": IngressCredential("nobody", None),
            "missing v2": IngressCredential("nobody", 0),
            "revoked jti": IngressCredential("alice", 3, jti=_REVOKED_JTI),
            "expired": IngressCredential("alice", 3, expires_at=ingress_credential._now()),
            "session phase moved": IngressCredential("alice", 3, session_phase=store_sql.SESSION_PHASE_V2),
        }
        seen = set()
        for label, credential in cases.items():
            with self.subTest(label):
                observed = _failure(lambda: self.check(credential))
                self.assertEqual(observed[:2], (BudgetAccessDenied, 401))
                seen.add(observed)
        self.assertEqual(len(seen), 1)

    def test_unbound_is_a_no_op_and_bound_is_restored(self):
        session = mock.Mock()
        verify_bound_credential(session)
        session.get.assert_not_called()
        outer = IngressCredential("alice", 3)
        inner = IngressCredential("alice", 4)
        with bound(outer) as value:
            self.assertIs(value, outer)
            with bound(inner):
                self.assertIs(bound_credential(), inner)
                with self.sessions() as real, self.assertRaises(BudgetAccessDenied):
                    verify_bound_credential(real)
            self.assertIs(bound_credential(), outer)
            with self.sessions() as real:
                verify_bound_credential(real)
        self.assertIsNone(bound_credential())

    def test_from_session_context_keeps_the_generation_and_jti_only_in_v2(self):
        ctx = SimpleNamespace(username="alice", generation=7, jti=_LIVE_JTI, expiry=2_000_000_000,
                              session_phase=store_sql.SESSION_PHASE_V2)
        self.assertEqual(from_session_context(ctx), IngressCredential(
            "alice", 7, jti=_LIVE_JTI, expires_at=2_000_000_000, session_phase=store_sql.SESSION_PHASE_V2))
        legacy = replace_ns(ctx, session_phase=store_sql.SESSION_PHASE_LEGACY)
        self.assertEqual(from_session_context(legacy), IngressCredential(
            "alice", None, expires_at=2_000_000_000, session_phase=store_sql.SESSION_PHASE_LEGACY))
        self.assertIsNone(from_session_context(replace_ns(ctx, jti=None)).jti)


_LIVE_JTI = "LiveSessionId-AAAAAAAA"
_REVOKED_JTI = "RevokedSessionId-AAAAA"


def replace_ns(namespace, **changes):
    return SimpleNamespace(**{**vars(namespace), **changes})


@contextmanager
def _revoked_after_ingress(sessions, *, disable=False):
    """Revoke the session between the middleware's ingress check and the handler's transaction."""
    real = ingress_credential.bound
    calls = []

    @contextmanager
    def racing(credential):
        calls.append(credential)
        with sessions.begin() as session:
            row = session.get(db.User, credential.username)
            if disable:
                row.disabled = True
            else:
                row.credential_generation += 1
        with real(credential) as value:
            yield value

    with mock.patch.object(ingress_credential, "bound", racing):
        yield calls


def _dump(sessions):
    """Every table except ``users`` (the revocation itself writes there)."""
    with sessions() as session:
        return json.dumps([[list(map(str, row)) for row in session.execute(select(table))]
                           for table in db.Base.metadata.sorted_tables if table.name != "users"],
                          ensure_ascii=False)


class RouteFamilyRecheckTests(unittest.IsolatedAsyncioTestCase):
    """Active v2 sessions: one race per budget browser route family."""

    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "recheck.db"
        env = {
            "HESTIA_DB": str(self.path), "HESTIA_PERSIST": "sqlite", "HESTIA_BUDGET_HTTP_ENABLED": "1",
            analytics_api.FLAG: "1", receipt_api.FLAG: "1", payslip_api.FLAG: "1", gmail_api.FLAG: "1",
            consent_api.FLAG: "1", "HESTIA_BUDGET_PUBLIC_ORIGIN": ORIGIN,
            "HESTIA_BUDGET_JOBS_ENABLED": "0", "HESTIA_BUDGET_POLLER_ENABLED": "0",
        }
        self.consent = mock.Mock()
        self.gmail_client = mock.Mock()
        for patch in (
            mock.patch.dict(os.environ, env),
            mock.patch.object(web, "_AUTH_ENABLED", True),
            mock.patch.object(web, "_SESSION_SECRET", SECRET),
            mock.patch.object(web, "_COOKIE_SECURE", True),
            mock.patch.object(consent_api, "create_service", return_value=self.consent),
            mock.patch.object(gmail_api, "GmailClient", return_value=self.gmail_client),
            mock.patch.object(gmail_api, "ReceiptParserWorker", return_value=mock.Mock()),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(db.reset_engine_cache)
        engine, self.sessions = db.init_db(self.path)
        store_sql.cutover_users(engine, {"alice": "unused"})
        store_sql.provision_budget_owner("alice", path=self.path)
        store_sql.activate_sessions_v2(path=self.path)
        self.store = BudgetConsentControlStore(self.sessions)
        prepare_selected(self.store, configuration(accounts=(PRIVATE_A,), owner="alice"))
        self.account = self.store.accounts("alice")[0]
        self.client = TestClient(TestServer(web.make_app(SimpleNamespace(audit_engine=None))))
        with quiet_startup():
            await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def headers(self):
        with self.sessions() as session:
            generation = session.get(db.User, "alice").credential_generation
        token = auth.make_session("alice", now=web._now(), secret=SECRET, generation=generation, purpose="browser")
        return {"Cookie": "hestia_session=" + token, "Origin": ORIGIN}

    async def send(self, method, path, body=None):
        return await self.client.request(method, path, headers=self.headers(),
                                         **({} if body is None else {"json": body}))

    async def assert_refused(self, method, path, body=None, *, disable=False):
        before = _dump(self.sessions)
        headers = self.headers()
        with _revoked_after_ingress(self.sessions, disable=disable) as calls:
            response = await self.client.request(method, path, headers=headers,
                                                  **({} if body is None else {"json": body}))
        self.assertEqual(len(calls), 1)
        self.assertEqual(response.status, 401, await response.text())
        self.assertEqual(await response.json(), _NOT_SIGNED_IN)
        self.assertEqual(_dump(self.sessions), before)
        return response

    async def test_core_budget_routes(self):
        selection = {"account_id": self.account["id"], "selected": False,
                     "expected_version": self.account["control_version"]}
        await self.assert_refused("POST", api.PREFIX + "/account-selection", selection)
        await self.assert_refused("GET", api.PREFIX + "/accounts", disable=True)
        with self.sessions.begin() as session:
            session.get(db.User, "alice").disabled = False
        ok = await self.send("POST", api.PREFIX + "/account-selection", selection)
        self.assertEqual(ok.status, 200, await ok.text())

    async def test_analytics_routes(self):
        await self.assert_refused("POST", analytics_api.PREFIX + "/category-create", {"name": "Synthetic"})
        await self.assert_refused("GET", analytics_api.PREFIX + "/categories")
        ok = await self.send("POST", analytics_api.PREFIX + "/category-create", {"name": "Synthetic"})
        self.assertEqual(ok.status, 200, await ok.text())

    async def test_receipt_routes(self):
        await self.assert_refused("POST", receipt_api.PREFIX + "/parse-text", {"text": receipt_text()})
        await self.assert_refused("POST", receipt_api.PREFIX + "/list", {})
        ok = await self.send("POST", receipt_api.PREFIX + "/parse-text", {"text": receipt_text()})
        self.assertEqual(ok.status, 200, await ok.text())

    async def test_receipt_device_browser_routes(self):
        await self.assert_refused("POST", receipt_api.PREFIX + "/device-token/list", {})
        ok = await self.send("POST", receipt_api.PREFIX + "/device-token/list", {})
        self.assertEqual(ok.status, 200, await ok.text())

    async def test_payslip_routes(self):
        await self.assert_refused("POST", payslip_api.PREFIX + "/parse-text", {"text": _payslip_text()})
        await self.assert_refused("POST", payslip_api.PREFIX + "/list", {})
        ok = await self.send("POST", payslip_api.PREFIX + "/parse-text", {"text": _payslip_text()})
        self.assertEqual(ok.status, 200, await ok.text())

    async def test_payslip_pdf_session_revoked_during_the_upload_never_reaches_the_sidecar(self):
        model = api_contract.BudgetPayslipParsePdfRequest
        real_validate = model.model_validate

        def revoke_then_validate(body):
            # Runs after the first owner check and the body read, before the decode and the sidecar call.
            with self.sessions.begin() as session:
                session.get(db.User, "alice").credential_generation += 1
            return real_validate(body)

        body = {"pdf_base64": base64.b64encode(b"%PDF-1.7\n% synthetic\n%%EOF\n").decode("ascii")}
        sidecar = mock.Mock(return_value=ParsedText(_payslip_text(), truncated=False))
        before = _dump(self.sessions)
        with mock.patch.object(payslip_api._WORKER, "parse", sidecar), \
                mock.patch.object(model, "model_validate", side_effect=revoke_then_validate) as validate:
            response = await self.send("POST", payslip_api.PREFIX + "/parse-pdf", body)
        self.assertEqual(response.status, 401, await response.text())
        self.assertEqual(await response.json(), _NOT_SIGNED_IN)
        validate.assert_called_once()
        sidecar.assert_not_called()
        self.assertEqual(_dump(self.sessions), before)
        with mock.patch.object(payslip_api._WORKER, "parse", sidecar):
            ok = await self.send("POST", payslip_api.PREFIX + "/parse-pdf", body)
        self.assertEqual(ok.status, 200, await ok.text())
        self.assertEqual((await ok.json())["draft"]["source_kind"], "pdf")
        sidecar.assert_called_once()

    async def test_gmail_routes(self):
        await self.assert_refused("GET", gmail_api.PREFIX + "/gmail-status")
        await self.assert_refused("POST", gmail_api.PREFIX + "/gmail-revoke", {"expected_version": 1})

    async def test_gmail_revoke_races_between_its_version_check_and_the_write(self):
        def revoke(_owner):
            with self.sessions.begin() as session:
                session.get(db.User, "alice").credential_generation += 1

        self.gmail_client.forget.side_effect = revoke
        before = _dump(self.sessions)
        response = await self.send("POST", gmail_api.PREFIX + "/gmail-revoke", {"expected_version": 1})
        self.assertEqual(response.status, 401, await response.text())
        self.assertEqual(await response.json(), _NOT_SIGNED_IN)
        self.gmail_client.forget.assert_called_once_with("alice")
        self.assertEqual(_dump(self.sessions), before)

    async def test_disabled_after_ingress_is_401_before_the_owner_gates(self):
        await self.assert_refused("POST", receipt_api.PREFIX + "/device-token/list", {}, disable=True)
        self._enable()
        await self.assert_refused("POST", receipt_api.PREFIX + "/list", {}, disable=True)
        self._enable()
        await self.assert_refused("POST", payslip_api.PREFIX + "/list", {}, disable=True)
        self._enable()
        await self.assert_refused("GET", api.PREFIX + "/jobs", disable=True)
        self._enable()
        self.consent.status.side_effect = self.store.managed
        await self.assert_refused("GET", consent_api.PREFIX + "/status", disable=True)

    async def test_catalog_phase_denial_for_a_revoked_session_is_401(self):
        with self.sessions.begin() as session:
            session.add(db.AppMeta(key="authz_policy_phase", value="catalog_compat"))
        ok = await self.send("GET", api.PREFIX + "/accounts")
        self.assertEqual(ok.status, 200, await ok.text())
        real = store_sql.authorization_snapshot

        @contextmanager
        def disabled_first(**kwargs):
            # The middleware validated the session; the user is disabled before its catalog snapshot.
            with self.sessions.begin() as session:
                session.get(db.User, "alice").disabled = True
            with real(**kwargs) as session:
                yield session

        headers = self.headers()
        with mock.patch.object(store_sql, "authorization_snapshot", disabled_first):
            response = await self.client.get(api.PREFIX + "/accounts", headers=headers)
        self.assertEqual(response.status, 401, await response.text())
        self.assertEqual(await response.json(), _NOT_SIGNED_IN)

    def _enable(self):
        with self.sessions.begin() as session:
            session.get(db.User, "alice").disabled = False

    async def test_bulk_preview_labels_are_read_under_the_check(self):
        real = receipt_api._with_account_labels

        def revoke_then_label(store, result, candidates):
            with self.sessions.begin() as session:
                session.get(db.User, "alice").credential_generation += 1
            return real(store, result, candidates)

        with mock.patch.object(receipt_api, "_with_account_labels", revoke_then_label), \
                mock.patch.object(receipt_api.ReceiptBulkPreview, "bulk_preview",
                                  return_value={"rows": [{"candidate": {"account_id": self.account["id"]}}]}):
            response = await self.client.post(
                receipt_api.PREFIX + "/bulk-preview", json={}, headers={**self.headers(),
                                                                        "X-Hestia-Contract-Version": "0.83.0"})
        self.assertEqual(response.status, 401, await response.text())
        self.assertEqual(await response.json(), _NOT_SIGNED_IN)

    async def test_the_check_runs_under_the_writer_lock(self):
        real = ingress_credential.verify_ingress_credential
        seen = []

        def locked(session, credential):
            other = sqlite3.connect(self.path, timeout=0)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    other.execute("BEGIN IMMEDIATE")
            finally:
                other.close()
            seen.append(session.in_transaction())
            return real(session, credential)

        with mock.patch.object(ingress_credential, "verify_ingress_credential", locked):
            ok = await self.send("POST", payslip_api.PREFIX + "/parse-text", {"text": _payslip_text()})
            self.assertEqual(ok.status, 200, await ok.text())
            selection = {"account_id": self.account["id"], "selected": False,
                         "expected_version": self.account["control_version"]}
            ok = await self.send("POST", api.PREFIX + "/account-selection", selection)
            self.assertEqual(ok.status, 200, await ok.text())
        self.assertTrue(seen)
        self.assertTrue(all(seen))

    async def test_consent_routes(self):
        def start(owner, *, auth_fingerprint, psu, connection_id, expected_version, intent):
            del psu
            return self.store.create_flow(owner, connection_id, intent=intent, expected_version=expected_version,
                                          state_hash="a" * 64, nonce_hash="b" * 64,
                                          auth_fingerprint=auth_fingerprint)

        self.consent.start.side_effect = start
        body = {"connection_id": "bank", "expected_version": 1, "intent": "renew"}
        await self.assert_refused("POST", consent_api.PREFIX + "/start", body)
        self.consent.start.assert_called_once()
        self.consent.status.side_effect = self.store.managed
        await self.assert_refused("GET", consent_api.PREFIX + "/status")

    async def test_background_work_is_not_checked(self):
        # Nothing is bound outside a request, so the scheduler and jobs keep running.
        with self.sessions.begin() as session:
            session.get(db.User, "alice").credential_generation += 5
        with BudgetStore(self.sessions).transaction("alice"):
            pass

    async def test_device_token_requests_keep_their_own_check(self):
        # A device token never reaches the session branch of the middleware, so nothing is bound.
        with mock.patch.object(ingress_credential, "bound", side_effect=AssertionError("bound")):
            response = await self.client.post(receipt_api.PREFIX + "/list", json={},
                                              headers={"Authorization": "Bearer hrt_synthetic-unknown"})
        self.assertEqual(response.status, 401)


class HouseholdRecheckTests(unittest.IsolatedAsyncioTestCase):
    """Active v2: a member session revoked after ingress, before either household transaction."""

    rows = household_fixture.HouseholdAPITests.rows
    token = household_fixture.HouseholdAPITests.token
    headers = household_fixture.HouseholdAPITests.headers
    assert_private_headers = household_fixture.HouseholdAPITests.assert_private_headers
    grant_headers = household_fixture.HouseholdAPITests.grant_headers
    fetch = household_fixture.HouseholdAPITests.fetch

    async def asyncSetUp(self):
        await household_fixture.HouseholdAPITests.asyncSetUp(self)
        store_sql.activate_sessions_v2(path=self.path)

    def audits(self):
        return len(self.rows(db.BudgetAnalyticsAudit))

    async def assert_refused(self, response, audits):
        self.assertEqual(response.status, 401, await response.text())
        self.assertEqual(await response.json(), _NOT_SIGNED_IN)
        self.assert_private_headers(response)
        self.assertEqual(self.audits(), audits)

    async def test_member_revoked_before_the_read_snapshot(self):
        audits = self.audits()
        with _revoked_after_ingress(self.sessions) as calls:
            response = await self.fetch("report-accounts")
        self.assertEqual([credential.username for credential in calls], ["viewer"])
        await self.assert_refused(response, audits)

    async def test_member_revoked_between_the_read_and_the_audit_commit(self):
        audits = self.audits()

        def revoke():
            with self.sessions.begin() as session:
                session.get(db.User, "viewer").credential_generation += 1

        with mock.patch.object(household_api, "before_grant_recheck", side_effect=revoke):
            response = await self.fetch("report-accounts")
        await self.assert_refused(response, audits)

    async def test_a_valid_member_session_still_reads(self):
        response = await self.fetch("report-accounts")
        self.assertEqual(response.status, 200, await response.text())


if __name__ == "__main__":
    unittest.main()


class ConsentCompletionRecheckTests(ServiceCase):
    """The real consent service and store, with the browser credential bound as the middleware does."""

    def bound_complete(self, result):
        with bound(IngressCredential("owner", self.generation())):
            return self.complete(result)

    def revoke(self):
        with self.sessions.begin() as session:
            session.get(db.User, "owner").credential_generation += 1

    def flow_row(self, result):
        return next(row for row in self.rows(db.BudgetConsentFlow) if row.id == result["flow_id"])

    def candidates(self):
        return self.rows(db.BudgetConsent)

    def test_a_valid_session_still_adopts(self):
        result, _ = self.stage()
        self.assertEqual(self.bound_complete(result)["status"], "adopted")

    def test_revoked_during_the_exchange_keeps_the_candidate_and_answers_401(self):
        result, _ = self.stage()
        self.provider.hooks[("POST", "/sessions")] = self.revoke
        with self.assertRaises(BudgetAccessDenied) as caught:
            self.bound_complete(result)
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual([row.status for row in self.candidates()], ["UNADOPTED"])
        self.assertEqual(self.method_calls("GET", "/sessions/" + SESSION_ID), [])
        self.assertIsNone(self.connection().active_consent_id)

    def test_revoked_before_adoption_keeps_the_candidate_and_answers_401(self):
        result, _ = self.stage()
        self.provider.hooks[("GET", "/sessions/" + SESSION_ID)] = self.revoke
        with self.assertRaises(BudgetAccessDenied):
            self.bound_complete(result)
        (candidate,) = self.candidates()
        # The guard after the provider read refuses before the unverified expiry is recorded.
        self.assertEqual((candidate.status, candidate.valid_until), ("UNADOPTED", None))
        self.assertIsNone(self.connection().active_consent_id)

    def test_revoked_with_a_provider_failure_never_returns_the_candidate(self):
        result, _ = self.stage()
        path = ("GET", "/sessions/" + SESSION_ID)
        self.provider.hooks[path] = self.revoke
        self.provider.failures[path] = BudgetAPIError(code="unavailable")
        with self.assertRaises(BudgetAccessDenied):
            self.bound_complete(result)
        self.assertEqual(len(self.candidates()), 1)

    def test_revoked_with_a_failed_exchange_keeps_the_uncertain_fence(self):
        result, _ = self.stage()
        self.provider.hooks[("POST", "/sessions")] = self.revoke
        self.provider.failures[("POST", "/sessions")] = BudgetAPIError(code="unavailable")
        with self.assertRaises(BudgetAccessDenied):
            self.bound_complete(result)
        self.assertEqual(self.flow_row(result).status, "exchange_uncertain")
        self.assertEqual(self.candidates(), [])

    def test_revoked_rate_limit_is_still_recorded(self):
        result, _ = self.stage()
        path = ("GET", "/sessions/" + SESSION_ID)
        self.provider.hooks[path] = self.revoke
        self.provider.failures[path] = BudgetAPIError(429, code="rate_limit")
        before = self.connection().next_attempt
        with self.assertRaises(BudgetAccessDenied):
            self.bound_complete(result)
        self.assertGreater(self.connection().next_attempt, before)

    def bound_start(self, generation=0):
        with bound(IngressCredential("owner", generation)):
            return self.service.start("owner", "bank", intent="renew", expected_version=self.version(),
                                      auth_fingerprint=AUTH)

    def test_revoked_during_start_retires_its_flow_so_a_fresh_session_can_start(self):
        self.provider.hooks[("GET", "/aspsps")] = self.revoke
        with self.assertRaises(BudgetAccessDenied):
            self.bound_start()
        self.assertEqual(self.method_calls("POST", "/auth"), [])
        (retired,) = self.rows(db.BudgetConsentFlow)
        self.assertEqual((retired.status, retired.error), ("canceled", "canceled"))
        del self.provider.hooks[("GET", "/aspsps")]
        self.now += 61  # past the existing one-start-per-minute pacing; no 409 in_progress
        started = self.bound_start(generation=1)
        self.assertNotEqual(started["flow_id"], retired.id)

    def test_revoked_during_a_failed_provider_call_also_retires_the_flow(self):
        self.provider.hooks[("GET", "/aspsps")] = self.revoke
        self.provider.failures[("GET", "/aspsps")] = BudgetAPIError(code="unavailable")
        with self.assertRaises(BudgetAccessDenied):
            self.bound_start()
        (retired,) = self.rows(db.BudgetConsentFlow)
        self.assertEqual((retired.status, retired.error), ("canceled", "canceled"))
        self.provider.hooks.clear()
        self.provider.failures.clear()
        self.now += 61
        started = self.bound_start(generation=1)
        self.assertNotEqual(started["flow_id"], retired.id)

    def test_revoked_just_before_adopt_is_refused_by_the_locked_adopt_guard(self):
        result, _ = self.stage()
        real_adopt = self.store.adopt

        def revoke_then_adopt(*args, **kwargs):
            self.revoke()
            return real_adopt(*args, **kwargs)

        with mock.patch.object(self.store, "adopt", side_effect=revoke_then_adopt) as adopt, \
                self.assertRaises(BudgetAccessDenied) as caught:
            self.bound_complete(result)
        adopt.assert_called_once()
        self.assertEqual(caught.exception.status, 401)
        (candidate,) = self.candidates()
        self.assertEqual(candidate.status, "UNADOPTED")
        self.assertIsNone(self.connection().active_consent_id)

    def test_a_failed_retirement_still_answers_401(self):
        self.provider.hooks[("GET", "/aspsps")] = self.revoke
        with mock.patch.object(self.store, "retire_unstarted_flow", side_effect=RuntimeError("locked")), \
                self.assertRaises(BudgetAccessDenied):
            self.bound_start()

    def test_retirement_touches_only_an_active_unexchanged_flow_of_that_owner(self):
        result, _ = self.stage()
        for owner, flow_id in (("owner", str(uuid.uuid4())), ("other", result["flow_id"]),
                               ("owner", result["flow_id"])):  # a staged flow is never cancelled
            self.store.retire_unstarted_flow(owner, flow_id)
        self.assertEqual(self.flow_row(result).status, "staged")

    def failed_fence_write(self, *, revoked):
        result, _ = self.stage()
        if revoked:
            self.provider.hooks[("POST", "/sessions")] = self.revoke
        self.provider.failures[("POST", "/sessions")] = BudgetAPIError(code="unavailable")
        with mock.patch.object(self.store, "fail_flow", side_effect=RuntimeError("database is locked")):
            self.bound_complete(result)

    def test_a_failed_fence_write_is_401_for_a_revoked_session(self):
        with self.assertRaises(BudgetAccessDenied):
            self.failed_fence_write(revoked=True)

    def test_a_failed_fence_write_keeps_its_error_for_a_current_session(self):
        with self.assertRaisesRegex(RuntimeError, "database is locked"):
            self.failed_fence_write(revoked=False)

    def generation(self):
        with self.sessions() as session:
            return session.get(db.User, "owner").credential_generation


class ConsentLateAdoptionRaceTests(unittest.IsolatedAsyncioTestCase):
    """Real consent store and service through the HTTP handler (legacy session phase)."""

    asyncSetUp = consent_fixture.ConsentAPITests.asyncSetUp
    new_client = consent_fixture.ConsentAPITests.new_client
    headers = consent_fixture.ConsentAPITests.headers
    post = consent_fixture.ConsentAPITests.post
    real_service = consent_fixture.ConsentAPITests.real_service

    async def test_revoked_after_the_verified_expiry_write_is_401_and_not_adopted(self):
        provider, _calls = self.real_service()
        real_record = BudgetConsentStore.record_candidate

        def record_then_disable(store, owner, flow_id, **kwargs):
            result = real_record(store, owner, flow_id, **kwargs)
            if kwargs["valid_until"] is not None:
                with self.sessions.begin() as session:
                    session.get(db.User, "alice").disabled = True
            return result

        with mock.patch.object(consent_service, "_read_secret", return_value=b"synthetic-key-no-real-secret"):
            started = await self.post("start", {"connection_id": "bank", "expected_version": 1, "intent": "connect"})
            self.assertEqual(started.status, 200, await started.text())
            flow = (await started.json())["flow_id"]
            nonce = started.cookies[consent_api.cookie_name(flow)].value
            callback = await self.client.get(consent_api.CALLBACK, params={"state": provider.state, "code": "c"},
                                             headers={"Cookie": consent_api.cookie_name(flow) + "=" + nonce},
                                             allow_redirects=False)
            self.assertEqual(callback.status, 303, await callback.text())
            with mock.patch.object(BudgetConsentStore, "record_candidate", record_then_disable):
                response = await self.post("complete", {"flow_id": flow},
                                           headers=self.headers(nonce=nonce, flow=flow))
        self.assertEqual(response.status, 401, await response.text())
        self.assertEqual(await response.json(), _NOT_SIGNED_IN)
        with self.sessions() as session:
            (candidate,) = session.scalars(select(db.BudgetConsent)).all()
            self.assertEqual(candidate.status, "UNADOPTED")
            self.assertIsNotNone(candidate.valid_until)
            self.assertIsNone(session.get(db.BudgetConnection, "bank").active_consent_id)
