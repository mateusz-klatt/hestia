"""Receipts for AI assistants (#597): a filtered or searched list, and one receipt. Nothing here writes.

An assistant gets the fields named here and nothing else, so a new column never reaches it by itself. Receipts imported
from Gmail stay out: the privacy page promises to use Gmail data only for the import.
"""
from __future__ import annotations

from sqlalchemy import func, select

from ..db import BudgetReceiptLine as Line
from .analytics_core import sum_money
from .receipt_parser import ReceiptError
from .receipt_store import BudgetReceiptStore

DEFAULT_LIMIT = 20
_FIELDS = ("receipt_id", "status", "document_kind", "receipt_kind", "raw_shop_name", "raw_nip", "receipt_date",
           "receipt_time", "total_amount", "currency", "payment_method", "invoice_number", "due_date", "linked",
           "line_count", "date_assumed")
_LINKED = {"all": None, "linked": True, "unlinked": False}

LIST_PROPERTIES = {
    "month": {"type": "string", "pattern": "^[0-9]{4}-(0[1-9]|1[0-2])$", "description": "Month on the receipt, YYYY-MM."},
    "status": {"type": "string", "enum": ["draft", "confirmed", "needs_review"],
               "description": "draft: not confirmed by the user yet. needs_review: the user has to check it again."},
    "document_kind": {"type": "string", "enum": ["receipt", "invoice"]},
    "linked": {"type": "string", "enum": list(_LINKED), "description": "With or without a bank transaction, default all."},
    "query": {"type": "string", "minLength": 1, "maxLength": 128,
              "description": "Search by shop, tax number or item. Only limit and cursor can be combined with it."},
    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": f"Page size, default {DEFAULT_LIMIT}."},
    "cursor": {"type": "string", "minLength": 1, "maxLength": 8192, "description": "next_cursor of the previous page."},
}
STATUS_PROPERTIES = {
    "receipt_id": {"type": "string", "pattern": "^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$",
                   "description": "From list_receipts or receipt_add."},
}


class AssistantReceiptStore(BudgetReceiptStore):
    _purges_on_read = False
    _hidden_sources = ("email", "attachment")

    def _summary(self, session, row, **options):
        # Without the number of lines, the difference of a receipt that has none looks like an error in reading it.
        lines = session.scalar(select(func.count()).where(Line.receipt_id == row.id, Line.owner == row.owner))
        return {**super()._summary(session, row, **options), "line_count": lines,
                "date_assumed": bool(row.date_assumed)}


def _shown(receipt):
    return {**{name: receipt[name] for name in _FIELDS},
            "display_shop_name": receipt.get("display_shop_name"), "difference": receipt["math_delta"]}


def list_receipts(store, owner, arguments):
    values = dict(arguments)
    page = {"limit": int(values.pop("limit", DEFAULT_LIMIT)), "cursor": values.pop("cursor", None)}
    linked = _LINKED[values.pop("linked", "all")]
    if "query" not in values:
        found = store.list(owner, {**values, **page, "linked": linked}, include_display_shop_name=True)
    elif linked is None and len(values) == 1:
        found = store.search(owner, {**values, **page}, include_display_shop_name=True)
    else:
        raise ReceiptError()
    return {"receipts": [_shown(receipt) for receipt in found["receipts"]], "next_cursor": found["next_cursor"]}


def receipt_status(store, owner, arguments):
    receipt = store.detail(owner, dict(arguments)["receipt_id"], include_display_shop_name=True)["receipt"]
    return {**_shown(receipt), "lines_total": sum_money([line["net_line_total"] for line in receipt["lines"]])}
