"""Read-only remote MCP receipt listing and status projections (#597).

Built over :class:`hestia.budget.receipt_store.BudgetReceiptStore` WAL read snapshots (#598) with
an MCP-bound :class:`hestia.budget.ingress_credential.IngressCredential`, so live token/grant/user
liveness, owner binding, live ``budget.receipts.view`` RBAC, and the OAuth scope ceiling hold inside
every read transaction. Raw OCR text and candidate confirmation tokens are never returned.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import re

from pydantic import ValidationError

from .. import api_contract
from .analytics_core import sum_money
from .receipt_parser import ReceiptError

DEFAULT_RECEIPT_LIMIT = 20
MAX_RECEIPT_LIMIT = 50
_UUID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
_LIST_ONLY_FILTERS = frozenset({"month", "status", "document_kind", "linked"})
_ALLOWED_LIST_KEYS = frozenset({"month", "status", "document_kind", "linked", "query", "limit", "cursor"})
_LINKED_MAP = {"all": None, "linked": True, "unlinked": False}

LIST_RECEIPTS_PROPERTIES = {
    "month": {
        "type": "string",
        "pattern": r"^[0-9]{4}-(0[1-9]|1[0-2])$",
        "description": "Filter by receipt month (YYYY-MM). Omit when using query.",
    },
    "status": {
        "type": "string",
        "enum": ["confirmed", "draft", "imported", "needs_review"],
        "description": "Filter by receipt lifecycle status. Omit when using query.",
    },
    "document_kind": {
        "type": "string",
        "enum": ["invoice", "payment_confirmation", "receipt"],
        "description": "Filter by document kind. Omit when using query.",
    },
    "linked": {
        "type": "string",
        "enum": ["all", "linked", "unlinked"],
        "description": "Filter by bank-transaction link state (default all). Omit when using query.",
    },
    "query": {
        "type": "string",
        "minLength": 1,
        "maxLength": 128,
        "description": (
            "Case-insensitive text search across seller name, NIP, and line items. "
            "Cannot be combined with month, status, document_kind, or linked."
        ),
    },
    "limit": {
        "type": "integer",
        "minimum": 1,
        "maximum": MAX_RECEIPT_LIMIT,
        "description": "Page size (1..50, default 20).",
    },
    "cursor": {
        "type": "string",
        "minLength": 1,
        "maxLength": 8192,
        "description": "Pagination cursor from next_cursor of a previous list_receipts call.",
    },
}

GET_RECEIPT_STATUS_PROPERTIES = {
    "receipt_id": {
        "type": "string",
        "pattern": r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$",
        "description": "The receipt UUID (for example from receipt_add or list_receipts).",
    },
}


def _coerce_mapping(pairs_or_args) -> dict:
    if pairs_or_args is None:
        return {}
    if isinstance(pairs_or_args, Mapping):
        return dict(pairs_or_args)
    if isinstance(pairs_or_args, Sequence) and not isinstance(pairs_or_args, (str, bytes, bytearray)):
        return dict(pairs_or_args)
    raise ReceiptError("budget_receipt_invalid_request", 400)


def _parse_limit(raw_limit) -> int:
    if raw_limit is None:
        return DEFAULT_RECEIPT_LIMIT
    if isinstance(raw_limit, bool):
        raise ReceiptError("budget_receipt_invalid_request", 400)
    if isinstance(raw_limit, str) and raw_limit.isdigit():
        value = int(raw_limit)
    elif type(raw_limit) is int:
        value = raw_limit
    else:
        raise ReceiptError("budget_receipt_invalid_request", 400)
    if not 1 <= value <= MAX_RECEIPT_LIMIT:
        raise ReceiptError("budget_receipt_invalid_request", 400)
    return value


def parse_list_receipts_arguments(pairs_or_args) -> tuple[str, dict]:
    """Validate ``list_receipts`` arguments and return ``(mode, store_values)``."""
    data = _coerce_mapping(pairs_or_args)
    if not set(data) <= _ALLOWED_LIST_KEYS:
        raise ReceiptError("budget_receipt_invalid_request", 400)
    limit = _parse_limit(data.get("limit"))
    cursor = data.get("cursor")
    query = data.get("query")
    if query is not None:
        if set(data) & _LIST_ONLY_FILTERS:
            raise ReceiptError("budget_receipt_invalid_request", 400)
        try:
            model = api_contract.BudgetReceiptSearchRequest.model_validate({
                "query": query,
                "limit": limit,
                "cursor": cursor,
            })
        except ValidationError:
            raise ReceiptError("budget_receipt_invalid_request", 400) from None
        return "search", model.model_dump()

    month_raw = data.get("month")
    if month_raw is not None and (
        not isinstance(month_raw, str)
        or len(month_raw) != 7
        or not month_raw[:4].isdigit()
        or month_raw[4] != "-"
        or not month_raw[5:7].isdigit()
        or not 1 <= int(month_raw[5:7]) <= 12
    ):
        raise ReceiptError("budget_receipt_invalid_request", 400)
    linked_raw = data.get("linked", "all")
    if not isinstance(linked_raw, str) or linked_raw not in _LINKED_MAP:
        raise ReceiptError("budget_receipt_invalid_request", 400)
    try:
        model = api_contract.BudgetReceiptListRequest.model_validate({
            "month": data.get("month"),
            "status": data.get("status"),
            "document_kind": data.get("document_kind"),
            "linked": _LINKED_MAP[linked_raw],
            "evidence": "exclude",
            "limit": limit,
            "cursor": cursor,
        })
    except ValidationError:
        raise ReceiptError("budget_receipt_invalid_request", 400) from None
    return "list", model.model_dump(exclude_unset=True)


def parse_receipt_status_arguments(pairs_or_args) -> str:
    """Validate ``get_receipt_status`` arguments and return ``receipt_id``."""
    data = _coerce_mapping(pairs_or_args)
    if set(data) != {"receipt_id"}:
        raise ReceiptError("budget_receipt_invalid_request", 400)
    receipt_id = data["receipt_id"]
    if not isinstance(receipt_id, str) or _UUID_RE.fullmatch(receipt_id) is None:
        raise ReceiptError("budget_receipt_invalid_request", 400)
    return receipt_id


def read_list_receipts(store, owner: str, pairs_or_args=None) -> dict:
    """List or search receipts in a read-only WAL snapshot without raw OCR text or tokens."""
    mode, values = parse_list_receipts_arguments(pairs_or_args)
    result = getattr(store, mode)(
        owner,
        values,
        include_linked_transaction=True,
        include_display_shop_name=True,
    )
    return {
        "receipts": result["receipts"],
        "next_cursor": result["next_cursor"],
    }


def read_receipt_status(store, owner: str, pairs_or_args) -> dict:
    """Return safe single-receipt status and line summary without raw OCR text or candidate tokens."""
    receipt_id = parse_receipt_status_arguments(pairs_or_args)
    raw = store.detail(
        owner,
        receipt_id,
        include_display_shop_name=True,
        include_fx=True,
    )
    rec = dict(raw["receipt"])
    lines = rec.get("lines", ())
    return {
        "receipt": {
            **rec,
            "line_count": len(lines),
            "lines_total": sum_money([line["net_line_total"] for line in lines]),
        },
        "candidate_count": len(raw["candidates"]) if "candidates" in raw else None,
        "group_candidate_count": len(raw["group_candidates"]) if "group_candidates" in raw else None,
        "no_bank_data": raw.get("no_bank_data"),
    }


__all__ = [
    "DEFAULT_RECEIPT_LIMIT",
    "GET_RECEIPT_STATUS_PROPERTIES",
    "LIST_RECEIPTS_PROPERTIES",
    "MAX_RECEIPT_LIMIT",
    "parse_list_receipts_arguments",
    "parse_receipt_status_arguments",
    "read_list_receipts",
    "read_receipt_status",
]
