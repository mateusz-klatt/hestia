"""Whose account it is (#563): one person, or ``joint``. A label only: it decides no access and no amount.

A person is a name that the owner types, not a login, so everybody who can see the ledger reads the same word and a
child without a login can have an account. Stored in AppMeta like the credit limit, so it needs no schema change.
"""
from __future__ import annotations

import json
import unicodedata

from sqlalchemy import select

from ..db import AppMeta
from .client import _reject_constant, _unique_error_fields

JOINT, PERSON = "joint", "person"
HOLDER_META_PREFIX = "budget_account_holder:"
MAX_HOLDER_NAME = 40


def holder_meta_key(account_id):
    return HOLDER_META_PREFIX + account_id


def _is_name(value):
    return (isinstance(value, str) and 0 < len(value) <= MAX_HOLDER_NAME
            and value == value.strip() and "  " not in value and value.isprintable())


def parse_holder(value):
    """The canonical holder (Unicode NFC), or ``None`` if it isn't one."""
    if not isinstance(value, dict) or set(value) != {"kind", "name"}:
        return None
    kind, raw_name = value["kind"], value["name"]
    if kind == JOINT:
        return {"kind": JOINT, "name": None} if raw_name is None else None
    if kind == PERSON and isinstance(raw_name, str):
        name = unicodedata.normalize("NFC", raw_name)
        if _is_name(name):
            return {"kind": PERSON, "name": name}
    return None


def load_holders(session, account_ids):
    """Holders by account ID, without accounts that have none. Raises ``ValueError`` for a corrupt value."""
    keys = {holder_meta_key(account_id): account_id for account_id in account_ids}
    found = {}
    if not keys:
        return found
    for row in session.scalars(select(AppMeta).where(AppMeta.key.in_(keys))):
        try:
            decoded = json.loads(row.value, object_pairs_hook=_unique_error_fields, parse_constant=_reject_constant)
        except (ValueError, TypeError, RecursionError) as exc:
            raise ValueError("Corrupted account holder") from exc
        holder = parse_holder(decoded)
        if holder is None or decoded != holder:
            raise ValueError("Corrupted account holder")
        found[keys[row.key]] = holder
    return found
