"""Owner-only payslip routes over real HTTP and temporary SQLite. Synthetic data only."""
from __future__ import annotations

import base64
import json
import logging
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from sqlalchemy import delete, select, text, update

from hestia import api_contract, authz, db, store_sql
from hestia.budget import api, device_token, payslip_api, payslip_store as store, receipt_api
from hestia.budget.gmail_worker import MAX_PDF_BYTES, ParsedText, PDFUnsupported, WorkerRejected, WorkerUnavailable
from hestia.budget.payslip_parser import PayslipParseError
from tests import test_budget_api as fixture

_EMPLOYER = "Example Employer sp. z o.o."
_EMPLOYEE = "Jan Przykladowy"
_FIELDS = api_contract.PAYSLIP_HEADLINE_FIELDS
_UNKNOWN_ID = "00000000-0000-4000-8000-000000000000"


def _synthetic_nip(body="123456321"):
    checksum = sum(int(digit) * weight for digit, weight in zip(body, (6, 5, 7, 2, 3, 4, 5, 6, 7))) % 11
    return body + str(checksum)


def _synthetic_pesel():
    """A checksum-valid national-ID shape for a 1900 placeholder date, built at runtime."""
    body = "000101" + "1234"
    weights = (1, 3, 7, 9, 1, 3, 7, 9, 1, 3)
    return body + str((10 - sum(int(digit) * weight for digit, weight in zip(body, weights)) % 10) % 10)


def _synthetic_iban():
    bban = "10901014" + "0000071219812874"
    check = 98 - int(bban + "252100") % 97  # PL = 25 21
    return f"PL{check:02d} {bban[:4]} {bban[4:8]} {bban[8:12]} {bban[12:16]} {bban[16:20]} {bban[20:]}"


_NIP = _synthetic_nip()
_PESEL = _synthetic_pesel()
_IBAN = _synthetic_iban()


def _payslip_text():
    return f"""Lista płac nr 11/2026
Pracodawca: {_EMPLOYER}
Pracownik: {_EMPLOYEE}
PESEL: {_PESEL}
Nr konta: {_IBAN}
Okres rozliczeniowy: 11/2026
Data wypłaty: 28.11.2026
Wynagrodzenie brutto: 5 000,00 zł
Składki ZUS pracownika: 685,50 zł
Składka zdrowotna 9% 388,31
Zaliczka na podatek: 202,07 zł
PPK pracownik 50,00
Karta sportowa 50,00
Do wypłaty: 3 624,12 zł
"""


def _confirm_body(parsed, **overrides):
    draft = parsed["draft"]
    body = {"payslip_id": parsed["payslip_id"], "expected_version": parsed["version"],
            **{name: draft[name] for name in _FIELDS}, "employer_name": _EMPLOYER, "employer_nip": _NIP,
            "components": draft["components"]}
    return body | overrides


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))


class PayslipHTTPTests(unittest.IsolatedAsyncioTestCase):
    rows = fixture.BudgetAPITests.rows
    token = fixture.BudgetAPITests.token
    headers = fixture.BudgetAPITests.headers
    assert_private_headers = fixture.BudgetAPITests.assert_private_headers

    async def asyncSetUp(self):
        patch = mock.patch.dict(os.environ, {payslip_api.FLAG: "1", "HESTIA_BUDGET_JOBS_ENABLED": "0",
                                             "HESTIA_BUDGET_POLLER_ENABLED": "0",
                                             "HESTIA_BUDGET_CONSENT_ENABLED": "0"})
        patch.start()
        self.addCleanup(patch.stop)
        await fixture.BudgetAPITests.asyncSetUp(self)
        with self.sessions.begin() as session:
            session.add(db.User(username="nonowner", password_hash="unused", role="admin", budget_owner=False))
            for owner in ("alice", "bob"):  # payslips need a provisioned budget owner
                session.get(db.User, owner).budget_owner = True

    async def post(self, operation, body, *, user="alice", headers=None, raw=None):
        headers = self.headers(user, origin=True) if headers is None else headers
        data = json.dumps(body) if raw is None else raw
        return await self.client.post(payslip_api.PREFIX + "/" + operation, data=data,
                                      headers={**headers, "Content-Type": "application/json"})

    async def detail(self, payslip_id, *, user="alice", headers=None):
        return await self.client.get(payslip_api.PREFIX + "/detail", params={"id": payslip_id},
                                     headers=self.headers(user) if headers is None else headers)

    async def ok(self, response, model):
        self.assertEqual(response.status, 200, await response.text())
        self.assert_private_headers(response)
        body = await response.json()
        model.model_validate(body)
        return body

    async def parse(self, user="alice"):
        return await self.ok(await self.post("parse-text", {"text": _payslip_text()}, user=user),
                             api_contract.BudgetPayslipParseResult)

    async def assert_error(self, response, status, code):
        self.assertEqual(response.status, status, await response.text())
        self.assertEqual((await response.json())["error"], code)

    def _expire_drafts(self):
        with self.sessions.begin() as session:
            session.execute(update(db.BudgetPayslip).where(db.BudgetPayslip.status == "draft")
                            .values(draft_expires_at=1.0))

    def _dump(self):
        with self.sessions() as session:
            return json.dumps([[list(map(str, row)) for row in session.execute(select(table))]
                               for table in db.Base.metadata.sorted_tables], ensure_ascii=False)

    async def every_route(self, headers):
        """(status, body bytes) for each new route, with an empty JSON body or an unknown id."""
        results = []
        for operation in payslip_api.WRITES:
            response = await self.client.post(payslip_api.PREFIX + "/" + operation, data="{}",
                                              headers={**headers, "Content-Type": "application/json"})
            results.append((response.status, await response.read()))
        response = await self.client.get(payslip_api.PREFIX + "/detail", params={"id": _UNKNOWN_ID}, headers=headers)
        results.append((response.status, await response.read()))
        return results

    def device_bearer(self):
        token = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
        return {"Authorization": "Bearer " + device_token.DEVICE_TOKEN_PREFIX + token, "Origin": fixture.ORIGIN}

    async def test_flag_off_is_404_for_every_caller_before_authorization(self):
        callers = ({}, self.headers(origin=True), self.headers("viewer", origin=True),
                   self.headers("operator", origin=True), self.headers(bearer=True, origin=True), self.device_bearer(),
                   {"Authorization": "Bearer not-a-token"})
        with mock.patch.dict(os.environ, {payslip_api.FLAG: "0"}):
            results = {result for headers in callers for result in await self.every_route(headers)}
        disabled = json.dumps({"ok": False, "error": "budget_payslips_disabled"}).encode()
        self.assertEqual(results, {(404, disabled)})

    async def test_device_and_delegate_tokens_are_refused_on_every_route(self):
        for headers in (self.device_bearer(), self.headers(bearer=True, origin=True), self.headers("viewer", origin=True)):
            self.assertEqual({status for status, _ in await self.every_route(headers)}, {403})
        db.reset_engine_cache()
        self.assertEqual(store_sql.activate_catalog_compat(path=self.path), "activated")
        engine, self.sessions = db.init_db()
        with self.sessions.begin() as session:
            session.add(db.User(username="delegate", password_hash="unused", role="viewer"))
            session.flush()
            session.add_all(db.PermissionGrant(username="delegate", permission_id=permission, target_owner="alice")
                            for permission in (*authz.LEGACY_RECEIPT_PERMISSIONS, "budget.view", "household.view"))
        with self.sessions() as session:
            self.assertEqual(authz.resolve_budget_target(session, "delegate"), "alice")
            self.assertFalse(authz.can_manage_payslips(session, "delegate"))
        for user in ("delegate", "viewer"):
            self.assertEqual({status for status, _ in await self.every_route(self.headers(user, origin=True))}, {403})
        self.assertEqual({status for status, _ in await self.every_route(self.device_bearer())}, {403})

    async def test_foreign_ids_are_indistinguishable_from_unknown_ids(self):
        parsed = await self.parse()
        mine = parsed["payslip_id"]
        for payslip_id in (mine, _UNKNOWN_ID):
            self.assertEqual((await self.detail(payslip_id, user="bob")).status, 404)

        async def as_bob(payslip_id):
            confirm = await self.post("confirm", _confirm_body(parsed, payslip_id=payslip_id), user="bob")
            delete = await self.post("delete", {"payslip_id": payslip_id, "expected_version": 1}, user="bob")
            detail = await self.detail(payslip_id, user="bob")
            return [(response.status, await response.read()) for response in (confirm, delete, detail)]

        foreign, unknown = await as_bob(mine), await as_bob(_UNKNOWN_ID)
        self.assertEqual(foreign, unknown)
        self.assertEqual({status for status, _ in foreign}, {404})
        self.assertEqual((await self.ok(await self.detail(mine), api_contract.BudgetPayslipResult))["payslip"]["version"], 1)

    async def test_flag_off_returns_404_on_every_route(self):
        with mock.patch.dict(os.environ, {payslip_api.FLAG: "0"}):
            for operation in payslip_api.WRITES:
                await self.assert_error(await self.post(operation, {}), 404, "budget_payslips_disabled")
            await self.assert_error(await self.detail("x"), 404, "budget_payslips_disabled")
        seen = {"n": 0}

        def enabled():
            # The middleware and the first handler gate see it on; the gate after the body read sees it off.
            seen["n"] += 1
            return seen["n"] <= 2

        with mock.patch.object(payslip_api, "enabled", enabled):
            await self.assert_error(await self.post("list", {}), 404, "budget_payslips_disabled")

    async def test_spouse_device_token_and_bearer_are_refused(self):
        for user in ("viewer", "operator"):
            self.assertEqual((await self.post("list", {}, user=user)).status, 403)
            self.assertEqual((await self.detail("x", user=user)).status, 403)
        device = device_token.DEVICE_TOKEN_PREFIX + base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
        for operation in payslip_api.WRITES:
            response = await self.post(operation, {}, headers={"Authorization": "Bearer " + device,
                                                               "Origin": fixture.ORIGIN})
            self.assertEqual(response.status, 403)
        bearer = await self.post("list", {}, headers=self.headers(bearer=True, origin=True))
        self.assertEqual(bearer.status, 403)
        self.assertEqual((await self.detail("x", headers=self.headers(bearer=True))).status, 403)
        await self.assert_error(await self.post("list", {}, headers=self.headers()), 403, "budget_origin_required")
        self.assertFalse(authz.PAYSLIPS_MANAGE in authz.CATALOG)

    async def test_legacy_admin_without_budget_owner_is_refused(self):
        await self.assert_error(await self.post("list", {}, user="nonowner"), 403, "budget_forbidden")
        await self.assert_error(await self.detail(_UNKNOWN_ID, user="nonowner"), 403, "budget_forbidden")
        # A non-owner never reaches the parser: not a payslip and a valid one both get the same 403.
        for text in ("not a payslip", _payslip_text()):
            await self.assert_error(await self.post("parse-text", {"text": text}, user="nonowner"),
                                    403, "budget_forbidden")
        with self.sessions() as session:
            self.assertEqual(authz.policy_phase(session), authz.POLICY_PHASE_LEGACY)
            self.assertFalse(authz.can_manage_payslips(session, "nonowner"))
            self.assertTrue(authz.can_manage_payslips(session, "alice"))

    def test_owner_check_reads_under_the_writer_lock(self):
        """A concurrent disable either waits for the operation or commits before the check, never between."""
        real_check = authz.can_manage_payslips
        attempts = []

        def concurrent_disable_then_check(session, actor):
            other = sqlite3.connect(self.path, timeout=0.05, isolation_level=None)
            try:
                with self.assertRaises(sqlite3.OperationalError):  # BEGIN IMMEDIATE holds the writer lock
                    other.execute("UPDATE users SET disabled = 1 WHERE username = ?", (actor,))
            finally:
                other.close()
            attempts.append(actor)
            return real_check(session, actor)

        values = {"limit": 1, "cursor": None}
        with mock.patch.object(authz, "can_manage_payslips", concurrent_disable_then_check):
            self.assertEqual(payslip_api._run("alice", "list", values)["payslips"], [])
        self.assertEqual(attempts, ["alice"])

        def disabled_before_check(session, actor):
            # The disable that committed first is visible to the check inside the same locked transaction.
            session.execute(update(db.User).where(db.User.username == actor).values(disabled=True))
            return real_check(session, actor)

        with mock.patch.object(authz, "can_manage_payslips", disabled_before_check), \
                self.assertRaises(api._Rejected) as caught:
            payslip_api._run("alice", "list", values)
        self.assertEqual((caught.exception.status, caught.exception.code), (403, "budget_forbidden"))

    async def test_catalog_phase_admits_only_the_active_budget_owner(self):
        db.reset_engine_cache()
        self.assertEqual(store_sql.activate_catalog_compat(path=self.path), "activated")
        engine, self.sessions = db.init_db()
        with self.sessions.begin() as session:
            session.get(db.User, "nonowner").budget_owner = False
        self.assertEqual((await self.post("list", {}, user="nonowner")).status, 403)
        await self.ok(await self.post("list", {}), api_contract.BudgetPayslipListResult)
        with self.sessions() as session:
            self.assertFalse(authz.can_manage_payslips(session, "nonowner"))
            self.assertFalse(authz.can_manage_payslips(session, "viewer"))
            self.assertTrue(authz.can_manage_payslips(session, "alice"))

    async def test_body_caps_duplicate_keys_and_invalid_requests(self):
        for operation, cap in (("parse-text", 98304), ("confirm", 16384)):
            oversized = await self.post(operation, None, raw=b" " * (cap + 1))
            self.assertEqual(oversized.status, 413)
        duplicate = await self.post("parse-text", None, raw=b'{"text": "a", "text": "b"}')
        self.assertEqual(duplicate.status, 400)
        await self.assert_error(await self.post("list", {"limit": 0}), 400, store.INVALID_REQUEST)
        await self.assert_error(await self.post("list", {"cursor": "00000000-0000-4000-8000-000000000000"}),
                                400, store.INVALID_REQUEST)
        for params in ({"id": "a", "extra": "1"}, {}):
            response = await self.client.get(payslip_api.PREFIX + "/detail", params=params, headers=self.headers())
            await self.assert_error(response, 400, store.INVALID_REQUEST)
        await self.assert_error(await self.detail("00000000-0000-4000-8000-000000000000"), 404, store.NOT_FOUND)

    async def test_parse_text_happy_path_and_parser_error(self):
        parsed = await self.parse()
        draft = parsed["draft"]
        self.assertEqual((draft["status"], draft["source_kind"], draft["version"]), ("draft", "paste", 1))
        self.assertEqual((draft["gross_amount"], draft["net_amount"], draft["pay_period"]),
                         ("5000.00", "3624.12", "2026-11"))
        self.assertIsNone(draft["employer_name"])
        self.assertIsNotNone(draft["draft_expires_at"])
        self.assertIn({"code": "ppk_employee", "amount": "50.00"}, draft["components"])
        self.assertEqual(parsed["payslip_id"], draft["id"])
        self.assertNotIn(_EMPLOYEE, json.dumps(parsed))
        secret = "Synthetic private sentence 4242"
        response = await self.post("parse-text", {"text": secret})
        self.assertEqual(response.status, 422)
        body = await response.json()
        self.assertIn(body["error"], PayslipParseError.CODES)
        self.assertNotIn("Synthetic", json.dumps(body))

    async def test_draft_quota(self):
        with self.sessions.begin() as session:
            for _ in range(store.MAX_DRAFTS):
                store.create_payslip(session, "alice", source_kind="paste", now=api._now())
        await self.assert_error(await self.post("parse-text", {"text": _payslip_text()}), 413, store.QUOTA_EXCEEDED)
        self._expire_drafts()
        await self.parse()

    async def test_confirm_flow_conflicts_and_guards(self):
        parsed = await self.parse()
        await self.assert_error(await self.post("confirm", _confirm_body(parsed, expected_version=2)),
                                409, store.CONFLICT)
        await self.assert_error(await self.post("confirm", _confirm_body(parsed, employer_name="Example " + _PESEL)),
                                422, store.SENSITIVE_FIELD)
        await self.assert_error(await self.post("confirm", _confirm_body(parsed, employer_name="Example " + _IBAN)),
                                422, store.SENSITIVE_FIELD)
        await self.assert_error(await self.post("confirm", _confirm_body(parsed, employer_name="Alice Consulting")),
                                422, store.SENSITIVE_FIELD)
        await self.assert_error(await self.post("confirm", _confirm_body(parsed, gross_amount=None)),
                                400, store.INVALID_REQUEST)
        twice = [{"code": "union_fee", "amount": "1.00"}] * 2
        await self.assert_error(await self.post("confirm", _confirm_body(parsed, components=twice)),
                                400, store.INVALID_REQUEST)
        for name in (*_FIELDS, "components"):
            body = _confirm_body(parsed)
            del body[name]
            await self.assert_error(await self.post("confirm", body), 400, store.INVALID_REQUEST)
        confirmed = await self.ok(await self.post("confirm", _confirm_body(parsed)), api_contract.BudgetPayslipResult)
        payslip = confirmed["payslip"]
        self.assertEqual((payslip["status"], payslip["version"], payslip["employer_name"]), ("confirmed", 2, _EMPLOYER))
        self.assertIsNone(payslip["draft_expires_at"])
        foreign = await self.post("confirm", _confirm_body(parsed, expected_version=2), user="bob")
        await self.assert_error(foreign, 404, store.NOT_FOUND)

    async def test_confirm_never_copies_draft_values(self):
        parsed = await self.parse()
        self.assertIsNotNone(parsed["draft"]["health"])
        body = _confirm_body(parsed, employer_name=None, employer_nip=None, payment_date=None, pit_advance=None,
                             social_employee=None, health=None, components=[])
        payslip = (await self.ok(await self.post("confirm", body), api_contract.BudgetPayslipResult))["payslip"]
        for name in ("employer_name", "employer_nip", "payment_date", "pit_advance", "social_employee", "health"):
            self.assertIsNone(payslip[name], name)
        self.assertEqual(payslip["components"], [])
        stored = await self.ok(await self.detail(parsed["payslip_id"]), api_contract.BudgetPayslipResult)
        self.assertEqual(stored["payslip"], payslip)

    async def test_list_paging_detail_delete_and_purge(self):
        with self.sessions.begin() as session:
            for period in ("2026-09", None, "2026-11", "2026-10", None):
                fields = {} if period is None else {"pay_period": period}
                store.create_payslip(session, "alice", source_kind="paste", now=api._now(), fields=fields)
            store.create_payslip(session, "bob", source_kind="paste", now=api._now())
        seen, cursor = [], None
        while True:
            body = {"limit": 2} | ({} if cursor is None else {"cursor": cursor})
            page = await self.ok(await self.post("list", body), api_contract.BudgetPayslipListResult)
            seen.extend(page["payslips"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        self.assertEqual([row["pay_period"] for row in seen], ["2026-11", "2026-10", "2026-09", None, None])
        self.assertEqual(len({row["id"] for row in seen}), 5)
        target = seen[0]
        detail = await self.ok(await self.detail(target["id"]), api_contract.BudgetPayslipResult)
        self.assertEqual(detail["payslip"]["id"], target["id"])
        self.assertEqual((await self.detail(target["id"], user="bob")).status, 404)
        stale = await self.post("delete", {"payslip_id": target["id"], "expected_version": 2})
        await self.assert_error(stale, 409, store.CONFLICT)
        deleted = await self.post("delete", {"payslip_id": target["id"], "expected_version": 1})
        self.assertEqual(await self.ok(deleted, api_contract.BudgetPayslipDeleteResult), {"deleted": True})
        await self.assert_error(await self.post("delete", {"payslip_id": target["id"], "expected_version": 1}),
                                404, store.NOT_FOUND)
        self._expire_drafts()
        self.assertEqual((await self.ok(await self.post("list", {}), api_contract.BudgetPayslipListResult))["payslips"],
                         [])

    async def test_hourly_sweep_purges_expired_payslip_drafts_with_the_flag_off(self):
        parsed = await self.parse()
        kept = await self.parse()
        await self.ok(await self.post("confirm", _confirm_body(kept)), api_contract.BudgetPayslipResult)
        await self.parse(user="bob")
        self._expire_drafts()
        with mock.patch.dict(os.environ, {payslip_api.FLAG: "0", receipt_api.FLAG: "0"}):
            receipt_api.retain_expired(self.path)
        ids = {row.id for row in self.rows(db.BudgetPayslip)}
        self.assertEqual(ids, {kept["payslip_id"]})
        audits = {row.subject_id for row in self.rows(db.BudgetAnalyticsAudit) if row.subject_type == "payslip"}
        self.assertNotIn(parsed["payslip_id"], audits)
        self.assertIn(kept["payslip_id"], audits)

    async def test_nothing_personal_reaches_storage_audit_or_logs(self):
        capture = _Capture()
        root = logging.getLogger()
        root.addHandler(capture)
        level = root.level
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, capture)
        parsed = await self.parse()
        await self.ok(await self.post("confirm", _confirm_body(parsed)), api_contract.BudgetPayslipResult)
        await self.post("confirm", _confirm_body(parsed, employer_name="Example " + _PESEL))
        await self.post("parse-text", {"text": _EMPLOYEE + " " + _IBAN})
        with mock.patch.object(payslip_api, "_run", side_effect=RuntimeError(_PESEL)):
            await self.assert_error(await self.post("list", {}), 500, "budget_internal_error")
        stored = self._dump() + "\n".join(capture.lines)
        for value in (_PESEL, _IBAN, _IBAN.replace(" ", ""), _EMPLOYEE, "5000.00", "2026-11"):
            if value in ("5000.00", "2026-11"):
                self.assertNotIn(value, "\n".join(capture.lines))
            else:
                self.assertNotIn(value, stored)
        with self.sessions() as session:
            audits = session.scalars(select(db.BudgetAnalyticsAudit.after_json)
                                     .where(db.BudgetAnalyticsAudit.subject_type == "payslip")).all()
        self.assertEqual({tuple(sorted(json.loads(row))) for row in audits},
                         {("action", "linked", "payslip_id", "source_kind", "status", "version")})

    # --- parse-pdf: the sidecar client is mocked; PDF bytes never reach an in-process parser ---

    _PDF = b"%PDF-1.7\n% synthetic payslip placeholder\n%%EOF\n"

    def _pdf_body(self, payload=None):
        return {"pdf_base64": base64.b64encode(self._PDF if payload is None else payload).decode("ascii")}

    def _sidecar(self, **kwargs):
        if not kwargs:
            kwargs["return_value"] = ParsedText(_payslip_text(), truncated=False)
        return mock.patch.object(payslip_api._WORKER, "parse", **kwargs)

    async def test_parse_pdf_drafts_the_same_as_parse_text_and_stores_nothing_raw(self):
        capture = _Capture()
        root = logging.getLogger()
        root.addHandler(capture)
        self.addCleanup(root.removeHandler, capture)
        body = self._pdf_body()
        with self._sidecar() as parse:
            from_pdf = await self.ok(await self.post("parse-pdf", body), api_contract.BudgetPayslipParseResult)
        parse.assert_called_once_with("pdf", self._PDF)
        from_text = await self.parse()
        volatile = ("id", "source_kind", "draft_expires_at", "created_at", "updated_at")
        pdf_draft, text_draft = from_pdf["draft"], from_text["draft"]
        self.assertEqual(pdf_draft["source_kind"], "pdf")
        self.assertEqual({key: value for key, value in pdf_draft.items() if key not in volatile},
                         {key: value for key, value in text_draft.items() if key not in volatile})
        self.assertEqual(from_pdf["version"], 1)
        stored = self._dump() + "\n".join(capture.lines)
        for value in (_PESEL, _IBAN, _EMPLOYEE, body["pdf_base64"], "synthetic payslip placeholder", "Lista p"):
            self.assertNotIn(value, stored)
        detail = await self.ok(await self.detail(from_pdf["payslip_id"]), api_contract.BudgetPayslipResult)
        self.assertEqual(detail["payslip"]["source_kind"], "pdf")

    async def test_parse_pdf_maps_every_sidecar_failure_to_a_fixed_code(self):
        secret = "Sidecar-detail-marker-4242"
        cases = (
            (WorkerRejected(secret, subcode="encrypted"), 422, payslip_api.PDF_ENCRYPTED),
            (WorkerRejected(secret, subcode="pages"), 422, payslip_api.PDF_TOO_MANY_PAGES),
            (WorkerRejected(secret, subcode="size"), 413, payslip_api.PDF_TOO_LARGE),
            (WorkerRejected(secret, subcode="text_lines"), 413, payslip_api.PDF_TOO_LARGE),
            (WorkerRejected(secret, subcode="invalid_pdf"), 422, payslip_api.PDF_INVALID),
            (WorkerRejected(secret, subcode="mime"), 422, payslip_api.PDF_INVALID),
            (PDFUnsupported(secret), 422, payslip_api.PDF_INVALID),
            (WorkerUnavailable(secret, subcode="timeout"), 503, payslip_api.PDF_TIMEOUT),
            (WorkerUnavailable(secret, subcode="connection"), 503, payslip_api.PARSER_UNAVAILABLE),
            (WorkerUnavailable(secret, subcode="protocol"), 503, payslip_api.PARSER_UNAVAILABLE),
        )
        capture = _Capture()
        logging.getLogger().addHandler(capture)
        self.addCleanup(logging.getLogger().removeHandler, capture)
        for error, status, code in cases:
            with self.subTest(code=code, error=type(error).__name__), self._sidecar(side_effect=error):
                response = await self.post("parse-pdf", self._pdf_body())
                await self.assert_error(response, status, code)
                self.assertNotIn("marker", await response.text())
        for extracted, status, code in ((ParsedText(_payslip_text(), truncated=True), 413, payslip_api.PDF_TOO_LARGE),
                                        (ParsedText(" \n ", truncated=False), 422, payslip_api.PDF_NO_TEXT)):
            with self._sidecar(return_value=extracted):
                await self.assert_error(await self.post("parse-pdf", self._pdf_body()), status, code)
        with self._sidecar(return_value=ParsedText("Sidecar-text-marker-4242 sentence", truncated=False)):
            response = await self.post("parse-pdf", self._pdf_body())
        self.assertEqual(response.status, 422)
        self.assertIn((await response.json())["error"], PayslipParseError.CODES)
        self.assertNotIn("marker-4242", "\n".join(capture.lines) + self._dump())
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(db.BudgetPayslip.id).where(db.BudgetPayslip.source_kind == "pdf")),
                             None)

    async def test_parse_pdf_real_client_checks_and_unreachable_socket(self):
        with TemporaryDirectory() as tmp, mock.patch.object(payslip_api._WORKER, "socket_path",
                                                            str(Path(tmp) / "missing.sock")):
            # The client checks size and the PDF signature before any socket I/O.
            await self.assert_error(await self.post("parse-pdf", self._pdf_body(b"<html>not a pdf</html>")),
                                    422, payslip_api.PDF_INVALID)
            await self.assert_error(await self.post("parse-pdf", self._pdf_body(b"%PDF-" + b"0" * (MAX_PDF_BYTES - 4))),
                                    413, payslip_api.PDF_TOO_LARGE)
            await self.assert_error(await self.post("parse-pdf", self._pdf_body()), 503,
                                    payslip_api.PARSER_UNAVAILABLE)

    async def test_parse_pdf_request_caps_and_validation(self):
        self.assertEqual(api_contract.PAYSLIP_PDF_MAX_BYTES, MAX_PDF_BYTES)
        cap = api_contract.PAYSLIP_PDF_BODY_BYTES
        with self._sidecar() as parse:
            framing = await self.post("parse-pdf", None, raw=b" " * (cap + 1))
            await self.assert_error(framing, 413, f"body must be ≤ {cap} bytes")
            one_over = base64.b64encode(b"%PDF-" + b"0" * (MAX_PDF_BYTES - 4)).decode("ascii")
            self.assertEqual(len(one_over), api_contract.PAYSLIP_PDF_BASE64_CHARS)
            await self.assert_error(await self.post("parse-pdf", {"pdf_base64": one_over}), 413,
                                    payslip_api.PDF_TOO_LARGE)
            await self.assert_error(await self.post("parse-pdf", None, raw=b"{not json"), 400, "invalid JSON")
            over = await self.post("parse-pdf", {"pdf_base64": "A" * (api_contract.PAYSLIP_PDF_BASE64_CHARS + 4)})
            await self.assert_error(over, 400, store.INVALID_REQUEST)
            for value in ("!!!!", "QUJD\u0105", "QUJ", ""):
                await self.assert_error(await self.post("parse-pdf", {"pdf_base64": value}), 400, store.INVALID_REQUEST)
            await self.assert_error(await self.post("parse-pdf", self._pdf_body() | {"extra": 1}), 400,
                                    store.INVALID_REQUEST)
            response = await self.client.post(payslip_api.PREFIX + "/parse-pdf", data=self._PDF,
                                              headers={**self.headers(origin=True), "Content-Type": "application/pdf"})
            self.assertEqual(response.status, 415)
        parse.assert_not_called()

    async def test_parse_pdf_is_owner_only_and_flag_gated(self):
        with self._sidecar() as parse:
            await self.assert_error(await self.post("parse-pdf", self._pdf_body(), user="nonowner"), 403,
                                    "budget_forbidden")
            for user in ("viewer", "operator"):
                self.assertEqual((await self.post("parse-pdf", self._pdf_body(), user=user)).status, 403)
            device = await self.post("parse-pdf", self._pdf_body(), headers=self.device_bearer())
            self.assertEqual(device.status, 403)
            with mock.patch.dict(os.environ, {payslip_api.FLAG: "0"}):
                await self.assert_error(await self.post("parse-pdf", self._pdf_body()), 404,
                                        "budget_payslips_disabled")
        parse.assert_not_called()
        # A non-owner admin's body is never read, validated or decoded: an oversized one is still 403.
        model = api_contract.BudgetPayslipParsePdfRequest
        with self._sidecar() as parse, mock.patch.object(payslip_api, "_extract_pdf") as decode, \
                mock.patch.object(model, "model_validate") as validate:
            for raw in (json.dumps(self._pdf_body()).encode(), b" " * (api_contract.PAYSLIP_PDF_BODY_BYTES + 1)):
                await self.assert_error(await self.post("parse-pdf", None, raw=raw, user="nonowner"), 403,
                                        "budget_forbidden")
        for called in (parse, decode, validate):
            called.assert_not_called()
        with mock.patch.object(authz, "can_manage_payslips", return_value=False), \
                self._sidecar() as parse, self.assertRaises(api._Rejected) as caught:
            payslip_api._check_owner("alice")
        self.assertEqual((caught.exception.status, caught.exception.code), (403, "budget_forbidden"))
        parse.assert_not_called()


class PayslipRaceTests(unittest.TestCase):
    """Deterministic interleavings: a write that lands between the read and the compare-and-swap."""

    setUp = None  # replaced below

    _FULL = dict.fromkeys(_FIELDS) | {"pay_period": "2026-11", "gross_amount": "1.00", "net_amount": "1.00"}

    def _draft(self, now=1.0):
        with self.sessions.begin() as session:
            return store.create_payslip(session, "alice", source_kind="paste", now=now)["id"]

    def _confirm(self, session, payslip_id, version, name, now=2.0):
        return store.confirm_payslip(session, "alice", payslip_id, expected_version=version,
                                     fields=self._FULL | {"employer_name": name}, components={}, now=now)

    def _row(self, payslip_id):
        with self.sessions() as session:
            return session.get(db.BudgetPayslip, payslip_id)

    def test_a_confirm_racing_another_confirm_at_the_same_version_conflicts(self):
        payslip_id = self._draft()
        original = store._owned

        def read_then_concurrent_confirm(session, owner, identifier):
            row = original(session, owner, identifier)
            # The competing confirm commits after this read and before our UPDATE.
            session.execute(update(db.BudgetPayslip).where(db.BudgetPayslip.id == identifier)
                            .values(version=2, status="confirmed", draft_expires_at=None, pay_period="2026-11",
                                    gross_amount="9.00", net_amount="9.00", employer_name="First Writer Example"))
            return row

        with self.sessions.begin() as session, mock.patch.object(store, "_owned", read_then_concurrent_confirm), \
                self.assertRaises(store.PayslipError) as caught:
            self._confirm(session, payslip_id, 1, "Second Writer Example")
        self.assertEqual((caught.exception.code, caught.exception.status), (store.CONFLICT, 409))
        # The competing write committed; the stale writer's values never landed.
        with self.sessions.begin() as session, self.assertRaises(store.PayslipError) as caught:
            self._confirm(session, payslip_id, 1, "Second Writer Example")
        self.assertEqual(caught.exception.status, 409)
        row = self._row(payslip_id)
        self.assertEqual((row.version, row.employer_name), (2, "First Writer Example"))

    def test_a_concurrently_deleted_payslip_is_not_found_on_confirm(self):
        payslip_id = self._draft()
        original = store._owned

        def read_then_concurrent_delete(session, owner, identifier):
            row = original(session, owner, identifier)
            session.execute(delete(db.BudgetPayslip).where(db.BudgetPayslip.id == identifier))
            return row

        with self.sessions.begin() as session, mock.patch.object(store, "_owned", read_then_concurrent_delete), \
                self.assertRaises(store.PayslipError) as caught:
            self._confirm(session, payslip_id, 1, "Example Employer")
        self.assertEqual((caught.exception.code, caught.exception.status), (store.NOT_FOUND, 404))

    def test_a_stale_delete_never_erases_a_freshly_confirmed_payslip(self):
        payslip_id = self._draft()
        with self.sessions.begin() as session:
            self._confirm(session, payslip_id, 1, "Example Employer")
        with self.sessions.begin() as session, self.assertRaises(store.PayslipError) as caught:
            store.delete_payslip(session, "alice", payslip_id, 1, now=3.0)
        self.assertEqual((caught.exception.code, caught.exception.status), (store.CONFLICT, 409))
        self.assertEqual((self._row(payslip_id).status, self._row(payslip_id).version), ("confirmed", 2))

    def test_an_out_of_range_version_is_a_conflict_or_not_found_never_an_overflow(self):
        payslip_id, huge = self._draft(), 2 ** 64
        for call in (lambda session: store.delete_payslip(session, "alice", payslip_id, huge, now=3.0),
                     lambda session: self._confirm(session, payslip_id, huge, "Example Employer")):
            with self.sessions.begin() as session, self.assertRaises(store.PayslipError) as caught:
                call(session)
            self.assertEqual((caught.exception.code, caught.exception.status), (store.CONFLICT, 409))
        with self.sessions.begin() as session, self.assertRaises(store.PayslipError) as caught:
            store.delete_payslip(session, "alice", "00000000-0000-4000-8000-000000000000", huge, now=3.0)
        self.assertEqual((caught.exception.code, caught.exception.status), (store.NOT_FOUND, 404))
        self.assertEqual(self._row(payslip_id).version, 1)

    def test_the_purge_never_erases_a_payslip_confirmed_after_its_draft_expired(self):
        payslip_id = self._draft(now=1.0)
        expiry = self._row(payslip_id).draft_expires_at
        with self.sessions.begin() as session:
            self.assertEqual(store.purge_expired_drafts(session, None, expiry), 0)  # strictly before ``now``
            self._confirm(session, payslip_id, 1, "Example Employer", now=expiry + 100)
        with self.sessions.begin() as session:
            self.assertEqual(store.purge_expired_drafts(session, None, expiry + 10 ** 6), 0)
            self.assertEqual(store.purge_expired_drafts(session, "alice", expiry + 10 ** 6), 0)
        self.assertEqual(self._row(payslip_id).status, "confirmed")


class PayslipStoreFlowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        engine, self.sessions = db.init_db(Path(directory.name) / "payslips.db")
        self.addCleanup(engine.dispose)
        with self.sessions.begin() as session:
            session.add_all(db.User(username=owner, password_hash="synthetic") for owner in ("alice", "bob"))

    def _code(self, function, *args, **kwargs):
        with self.sessions.begin() as session, self.assertRaises(store.PayslipError) as caught:
            function(session, *args, **kwargs)
        return caught.exception.code, caught.exception.status

    def test_confirm_requires_the_full_field_set(self):
        with self.sessions.begin() as session:
            draft = store.create_payslip(session, "alice", source_kind="paste", now=1.0)
        full = dict.fromkeys(_FIELDS) | {"pay_period": "2026-11", "gross_amount": "1.00", "net_amount": "1.00"}
        partial = {name: value for name, value in full.items() if name != "health"}
        for fields in (partial, None, full | {"extra": None}):
            self.assertEqual(self._code(store.confirm_payslip, "alice", draft["id"], expected_version=1,
                                        fields=fields, components={}, now=2.0), (store.INVALID_REQUEST, 400))
        self.assertEqual(self._code(store.confirm_payslip, "bob", draft["id"], expected_version=1,
                                    fields=full, components={}, now=2.0), (store.NOT_FOUND, 404))
        with self.sessions.begin() as session:
            confirmed = store.confirm_payslip(session, "alice", draft["id"], expected_version=1, fields=full,
                                              components={"union_fee": "2.00"}, now=2.0)
        self.assertEqual((confirmed["status"], confirmed["version"], confirmed["updated_at"]), ("confirmed", 2, 2.0))

    def test_error_statuses_and_unaudited_delete(self):
        self.assertEqual(store.PayslipError(store.CONFLICT, 409).status, 409)
        self.assertEqual(store.PayslipError(store.QUOTA_EXCEEDED, 413).status, 413)
        with self.sessions.begin() as session:
            draft = store.create_payslip(session, "alice", source_kind="paste", now=1.0)
            store.delete_payslip(session, "alice", draft["id"])
            self.assertEqual(store.purge_expired_drafts(session, "alice", 10.0 ** 12), 0)
            self.assertEqual(session.scalar(text("SELECT count(*) FROM budget_analytics_audit "
                                                 "WHERE action = 'delete'")), 0)

    def test_run_refuses_a_non_owner_and_a_non_authoritative_backend(self):
        with mock.patch.object(payslip_api, "init_db", return_value=(mock.sentinel.engine, self.sessions)), \
                mock.patch.object(payslip_api.store_sql, "auth_session_phase"), \
                mock.patch.object(payslip_api.store_sql, "is_users_db_authoritative", return_value=True):
            with self.assertRaises(api._Rejected) as caught:
                payslip_api._run("alice", "list", {"limit": 1, "cursor": None})
            self.assertEqual(caught.exception.status, 403)
        with mock.patch.object(payslip_api, "init_db", return_value=(mock.sentinel.engine, self.sessions)), \
                mock.patch.object(payslip_api.store_sql, "auth_session_phase"), \
                mock.patch.object(payslip_api.store_sql, "is_users_db_authoritative", return_value=False):
            with self.assertRaises(payslip_api.BudgetUsersBackendRequired):
                payslip_api._run("alice", "list", {"limit": 1, "cursor": None})


PayslipRaceTests.setUp = PayslipStoreFlowTests.setUp


if __name__ == "__main__":
    unittest.main()
