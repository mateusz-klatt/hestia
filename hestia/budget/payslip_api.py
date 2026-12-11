"""Default-off, owner-only payslip routes (issue #372).

Only the budget owner, in a browser session, can reach these routes: device
tokens and household members are refused. Pasted text is parsed in memory and
never stored, echoed, or logged; errors carry fixed codes only. PDF bytes are
never parsed in this process: only the isolated receipt-parser sidecar renders
them to text, which then takes the pasted-text path. Neither is stored.
"""
from __future__ import annotations

import base64
import os
import time

from aiohttp import web
from pydantic import ValidationError
from sqlalchemy import text

from .. import api_contract, authz, store_sql
from ..db import init_db
from . import analytics_api, api, payslip_store as store
from .account_label import label_candidates
from .gmail_worker import ReceiptParserWorker, WorkerRejected, WorkerUnavailable
from .ingress_credential import verify_bound_credential
from .payslip_parser import PayslipParseError, parse_payslip_text
from .views import BudgetUsersBackendRequired

PREFIX = "/api/budget/payslips"
FLAG = "HESTIA_BUDGET_PAYSLIPS_ENABLED"
DETAIL = "detail"
PDF = "parse-pdf"
_SMALL_BODY = 16384
WRITES = {
    "parse-text": (api_contract.BudgetPayslipParseTextRequest, 98304),
    PDF: (api_contract.BudgetPayslipParsePdfRequest, api_contract.PAYSLIP_PDF_BODY_BYTES),
    "confirm": (api_contract.BudgetPayslipConfirmRequest, _SMALL_BODY),
    "list": (api_contract.BudgetPayslipListRequest, _SMALL_BODY),
    "delete": (api_contract.BudgetPayslipDeleteRequest, _SMALL_BODY),
    "link-candidates": (api_contract.BudgetPayslipLinkCandidatesRequest, _SMALL_BODY),
    "link": (api_contract.BudgetPayslipLinkRequest, _SMALL_BODY),
    "unlink": (api_contract.BudgetPayslipUnlinkRequest, _SMALL_BODY),
}
_INVALID = store.INVALID_REQUEST
_FORBIDDEN = "budget_forbidden"
_DISABLED = "budget_payslips_disabled"
_TEXT_SOURCES = {"parse-text": "paste", PDF: "pdf"}
PDF_INVALID = "budget_payslip_invalid_pdf"
PDF_ENCRYPTED = "budget_payslip_encrypted_pdf"
PDF_TOO_LARGE = "budget_payslip_pdf_too_large"
PDF_TOO_MANY_PAGES = "budget_payslip_pdf_too_many_pages"
PDF_NO_TEXT = "budget_payslip_pdf_no_text"
PDF_TIMEOUT = "budget_payslip_pdf_parse_timeout"
PARSER_UNAVAILABLE = "budget_payslip_parser_unavailable"
_TOO_LARGE = (413, PDF_TOO_LARGE)
# Sidecar rejection subcodes; anything else is an invalid PDF. Subcodes never reach the response.
_PDF_REJECTIONS = {
    "encrypted": (422, PDF_ENCRYPTED), "pages": (422, PDF_TOO_MANY_PAGES),
    **dict.fromkeys(("size", "stream_size", "pdf_limit", "pdf_recursion", "memory", "text_size", "text_lines"),
                    _TOO_LARGE),
}
_WORKER = ReceiptParserWorker()


def enabled():
    return os.environ.get(FLAG) == "1"


def disabled_response():
    return api._error(404, _DISABLED)


def _sessions():
    engine, sessions = init_db()
    with sessions() as session:
        store_sql.auth_session_phase(session)
        authz.require_supported_policy_phase(session)
    if not store_sql.is_users_db_authoritative(engine):
        raise BudgetUsersBackendRequired()
    return sessions


def _parse_text(session, owner, values, now):
    parsed = values["parsed"]
    draft = store.create_draft(session, owner, source_kind=values["source_kind"], now=now,
                               fields=dict(parsed.fields), components=dict(parsed.components))
    draft.update(missing=list(parsed.missing), flags=list(parsed.flags))
    return {"payslip_id": draft["id"], "version": draft["version"], "draft": draft}


def _confirm(session, owner, values, now):
    codes = [part["code"] for part in values["components"]]
    if len(set(codes)) != len(codes):
        raise store.PayslipError()
    fields = {name: values[name] for name in api_contract.PAYSLIP_HEADLINE_FIELDS}
    payslip = store.confirm_payslip(
        session, owner, values["payslip_id"], expected_version=values["expected_version"], fields=fields,
        components={part["code"]: part["amount"] for part in values["components"]}, now=now,
    )
    return {"payslip": payslip}


def _list(session, owner, values, _now):
    return store.page_payslips(session, owner, limit=values["limit"], cursor=values["cursor"],
                               with_links=values.get("with_links", False))


def _detail(session, owner, values, _now):
    payslip = store.get_payslip(session, owner, values["payslip_id"])
    if payslip is None:
        raise store.PayslipError(store.NOT_FOUND, 404)
    return {"payslip": payslip}


def _delete(session, owner, values, now):
    store.delete_payslip(session, owner, values["payslip_id"], values["expected_version"], now=now)
    return {"deleted": True}


def _link_candidates(session, owner, values, _now):
    result = store.link_candidates(session, owner, values["payslip_id"])
    label_candidates(session, result["candidates"])
    return result


def _link(session, owner, values, now):
    payslip = store.link_payslip(
        session, owner, values["payslip_id"], expected_version=values["expected_version"],
        account_id=values["account_id"], entry_reference=values["entry_reference"],
        fingerprint=values["fingerprint"], now=now,
    )
    return {"payslip": payslip}


def _unlink(session, owner, values, now):
    payslip = store.unlink_payslip(session, owner, values["payslip_id"], expected_version=values["expected_version"],
                                   now=now)
    return {"payslip": payslip}


_OPERATIONS = {"parse-text": _parse_text, PDF: _parse_text, "confirm": _confirm, "list": _list,
               DETAIL: _detail, "delete": _delete, "link-candidates": _link_candidates, "link": _link,
               "unlink": _unlink}


def _authorize(session, owner):
    store_sql.auth_session_phase(session)
    verify_bound_credential(session)  # a revoked session is 401 before the 403 owner gate
    if not authz.can_manage_payslips(session, owner):
        raise api._Rejected(403, _FORBIDDEN)


def _check_owner(owner):
    """A read-only owner check, so only the owner's document is sent to the sidecar."""
    with _sessions()() as session:
        _authorize(session, owner)


def _extract_pdf(owner, encoded):
    """Sidecar text for base64 PDF bytes; every failure is a fixed code without input or exception text."""
    try:
        payload = base64.b64decode(encoded, validate=True)
    except ValueError:  # binascii.Error, or non-ASCII text
        raise api._Rejected(400, _INVALID) from None
    if len(payload) > api_contract.PAYSLIP_PDF_MAX_BYTES:
        # Unpadded maximum-length base64 decodes to one byte over the cap.
        raise api._Rejected(*_TOO_LARGE)
    # The upload may take a while: a session revoked or an owner demoted meanwhile never reaches the sidecar.
    _check_owner(owner)
    try:
        extracted = _WORKER.parse("pdf", payload)
    except WorkerRejected as exc:
        raise api._Rejected(*_PDF_REJECTIONS.get(exc.subcode, (422, PDF_INVALID))) from None
    except WorkerUnavailable as exc:
        raise api._Rejected(503, PDF_TIMEOUT if exc.subcode == "timeout" else PARSER_UNAVAILABLE) from None
    if extracted.truncated:
        # A cut-off payslip could lose its totals, so it is refused rather than drafted.
        raise api._Rejected(*_TOO_LARGE)
    if not extracted.strip():
        raise api._Rejected(422, PDF_NO_TEXT)
    return str(extracted)


def _run(owner, operation, values, clock=time.time):
    """One owner-checked transaction: purge expired drafts, then the operation."""
    with _sessions().begin() as session:
        # Take the writer lock first, so the owner check and the operation see one state:
        # an account disabled or demoted concurrently cannot slip between them.
        session.execute(text("BEGIN IMMEDIATE"))
        _authorize(session, owner)
        if operation in _TEXT_SOURCES:
            # Only the owner reaches the parser, so a non-owner never sees its diagnostics.
            # The parse is bounded (64 KiB, linear); the text itself is dropped here.
            values = {"parsed": parse_payslip_text(values["text"]), "source_kind": _TEXT_SOURCES[operation]}
        now = clock()
        store.purge_expired_drafts(session, owner, now)
        return _OPERATIONS[operation](session, owner, values, now)


def _wants_links(request):
    try:
        return analytics_api._requested_version(request) >= api_contract.PAYSLIP_LIST_LINK_VERSION
    except api._Rejected:
        raise store.PayslipError() from None


def _detail_id(request):
    if set(request.query) != {"id"} or len(request.query.getall("id")) != 1:
        raise store.PayslipError()
    return {"payslip_id": request.query["id"]}


def _store_error(exc):
    status = 422 if exc.code == store.SENSITIVE_FIELD else exc.status
    return api._error(status, exc.code)


def register(app, read_json_body, *, auth_enabled, session_secret):
    def gate(request):
        """Signed-in owner, flag on, browser cookie only. Re-run after the body is read."""
        owner = api._principal(request, auth_enabled)
        secret = api._secret(session_secret)
        if not enabled():
            raise api._Rejected(404, _DISABLED)
        # A device token always arrives as Authorization, which the browser-context check refuses with 403.
        if request.method == "GET":
            api.validate_browser_context(request, actor=owner, now=api._now())
        else:
            api._browser(request, owner, secret)
        return owner

    async def values_for(request, operation):
        if request.method == "GET":
            return _detail_id(request), None
        model, cap = WRITES[operation]
        if operation != PDF:
            body, error = await read_json_body(request, cap, reject_duplicates=True)
            if error:
                return None, body
            return model.model_validate(body).model_dump(), None
        # A PDF body is up to ~7 MiB: decode and validate it off the event loop.
        body, error = await read_json_body(request, cap, reject_duplicates=True, offload=api._settled_thread)
        if error:
            return None, body
        return await api._settled_thread(lambda: model.model_validate(body).model_dump()), None

    async def handle(request):
        operation = request.path.removeprefix(PREFIX + "/")
        try:
            owner = gate(request)
            if operation == PDF:
                # Only the owner's body is read, decoded or sent to the sidecar (outside the writer lock).
                await api._settled_thread(lambda: _check_owner(owner))
            values, rejected = await values_for(request, operation)
            if rejected is not None:
                return rejected
            owner = gate(request)
            if operation == "list":
                values["with_links"] = _wants_links(request)
            if operation == PDF:
                encoded = values["pdf_base64"]
                values = {"text": await api._settled_thread(lambda: _extract_pdf(owner, encoded))}
            result = await api._settled_thread(lambda: _run(owner, operation, values))
            return web.json_response(result, headers=api.PRIVATE_HEADERS)
        except PayslipParseError as exc:
            return api._error(422, exc.code)
        except store.PayslipError as exc:
            return _store_error(exc)
        except ValidationError:
            return api._error(400, _INVALID)
        except Exception as exc:
            return api._failure(exc, "payslips_" + operation)

    app.router.add_get(PREFIX + "/" + DETAIL, handle, allow_head=False)
    for operation in WRITES:
        app.router.add_post(PREFIX + "/" + operation, handle)
