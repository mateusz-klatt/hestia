"""What the bank calls the other party and the payment, masked for the receipt screens."""
from __future__ import annotations

import re

from .receipt_parser import ReceiptError, redact_digit_field, redact_pan

_ACCOUNT_DIGITS = re.compile(r"\d{8,}")


def private_text(value):
    """At most 240 characters without card and account numbers, or None if nothing can be shown."""
    # Spaces and invisible characters alone are no name.
    if not value or not any(char.isprintable() and not char.isspace() for char in value):
        return None
    try:
        masked = _ACCOUNT_DIGITS.sub("••••", redact_pan(value))
        return redact_digit_field(masked)[:240]
    except ReceiptError:
        return None


def payment_titles(payload):
    """The title of a payment and its remittance lines, as the bank sent them."""
    title = payload.get("title") or payload.get("description")
    lines = payload.get("remittance_information")
    titles = [title] if isinstance(title, str) and title else []
    if isinstance(lines, list):
        titles.extend(line for line in lines if isinstance(line, str) and line)
    return titles


def suggestion_texts(payload, party):
    """``counterparty`` and ``title`` of a suggested transaction, without the ones the bank didn't send (#568)."""
    texts = {"counterparty": private_text(party), "title": private_text("\n".join(payment_titles(payload)))}
    return {name: value for name, value in texts.items() if value}
