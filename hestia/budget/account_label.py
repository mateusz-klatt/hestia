"""Short, non-identifying account labels for receipt bank-transaction candidates.

A label is only ever a masked suffix such as ``•• 1234``. It never carries a full
account identifier, and never a bank-provided product, display or owner name,
because those can contain the account holder's personal name. Hestia keeps no
user-set account nickname, so the masked suffix is the only label source.
"""
from __future__ import annotations

import json

from sqlalchemy import and_, select

from ..db import BudgetAccount, BudgetAccountDisplay, BudgetAccountIdentity

MASK_PREFIX = "•• "
SUFFIX_LENGTH = 4
# Shorter identifiers would reveal most of themselves through a four-character suffix.
MIN_IDENTIFIER_LENGTH = 8


def _suffix(value):
    return isinstance(value, str) and len(value) == SUFFIX_LENGTH and value.isascii() and value.isalnum()


def masked_identifier_label(identifier):
    """Return ``•• NNNN`` from the last four ASCII alphanumerics, or None when unsafe."""
    if not isinstance(identifier, str):
        return None
    chars = [char for char in identifier if char.isascii() and char.isalnum()]
    if len(chars) < MIN_IDENTIFIER_LENGTH:
        return None
    return MASK_PREFIX + "".join(chars[-SUFFIX_LENGTH:]).upper()


def _identity_label(identities_json):
    try:
        values = json.loads(identities_json)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(values, list):
        return None
    for item in values:
        label = masked_identifier_label(item.get("identification")) if isinstance(item, dict) else None
        if label is not None:
            return label
    return None


def account_label(masked_suffix, identities_json):
    """Prefer the imported masked suffix, then the account's own identifier."""
    if _suffix(masked_suffix):
        return MASK_PREFIX + masked_suffix.upper()
    return None if identities_json is None else _identity_label(identities_json)


def account_labels(session, account_ids):
    """Map each account ID to its label with one query; accounts without a safe label are absent.

    Callers pass account IDs from candidates the store already scoped to the owner.
    """
    if not account_ids:
        return {}
    rows = session.execute(
        select(BudgetAccount.id, BudgetAccountDisplay.masked_suffix, BudgetAccountIdentity.identities_json)
        .outerjoin(BudgetAccountDisplay, BudgetAccountDisplay.account_id == BudgetAccount.id)
        .outerjoin(BudgetAccountIdentity, and_(BudgetAccountIdentity.account_id == BudgetAccount.id,
                                               BudgetAccountIdentity.owner == BudgetAccount.owner))
        .where(BudgetAccount.id.in_(sorted(account_ids)))
    )
    labels = {}
    for account_id, masked_suffix, identities_json in rows:
        label = account_label(masked_suffix, identities_json)
        if label is not None:
            labels[account_id] = label
    return labels


def label_candidates(session, candidates):
    """Add ``account_label`` in place to candidates whose account has a safe label."""
    labels = account_labels(session, {candidate["account_id"] for candidate in candidates})
    for candidate in candidates:
        label = labels.get(candidate["account_id"])
        if label is not None:
            candidate["account_label"] = label
    return candidates
