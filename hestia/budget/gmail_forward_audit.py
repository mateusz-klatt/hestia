"""Read-only report of forward receipts that entered the trusted import path."""
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

from ..db import db_path
from .gmail_store import (
    _DOCUMENT_NUMBER_PREFIX,
    _GATEWAY_FAILED_PREFIX,
    _GATEWAY_REF_PREFIX,
    _PAYMENT_ORDER_PREFIX,
    _PAYMENT_SENDER_PREFIX,
)

_CANDIDATES = """
WITH forward_messages AS (
    SELECT m.receipt_id, m.owner, m.trust_path, m.outcome AS status,
           m.rfc_message_id_hmac IS NOT NULL AS has_rfc_message_id_hmac,
           date(m.created_at, 'unixepoch') AS created_at
    FROM budget_gmail_messages AS m
    JOIN budget_receipts AS r ON r.id = m.receipt_id AND r.owner = m.owner
    WHERE m.trust_path IN ('owner_forward', 'spouse_forward') AND r.forwarded_manually = 0
),
candidate_receipts AS (
    SELECT DISTINCT receipt_id, owner FROM forward_messages
)
"""

_MESSAGES = _CANDIDATES + """
SELECT receipt_id, status, trust_path, has_rfc_message_id_hmac, created_at
FROM forward_messages
ORDER BY receipt_id, trust_path, status, created_at, has_rfc_message_id_hmac
"""

# A deleted Gmail ledger row loses its receipt link and has no gateway ref.
# Failed-registration markers retain the ref in their owner/gateway-scoped key.
_RECEIPTS = _CANDIDATES + """
SELECT r.id, r.status, date(r.created_at, 'unixepoch') AS created_at,
       r.forwarded_manually,
       r.forwarded_sender_domain IS NOT NULL AS has_forwarded_sender_domain,
       r.gateway_ref_hmac IS NOT NULL AS has_gateway_ref_hmac,
       EXISTS (SELECT 1 FROM app_meta WHERE key = :gateway_ref || r.id) AS has_secondary_gateway_refs,
       EXISTS (SELECT 1 FROM app_meta WHERE key = :sender || r.id) AS has_sender_hmac,
       EXISTS (SELECT 1 FROM app_meta WHERE key = :order_ref || r.id) AS has_order_reference_hmac,
       EXISTS (SELECT 1 FROM app_meta WHERE key = :document || r.id) AS has_document_provenance,
       r.evidence_for_receipt_id IS NOT NULL AS has_outgoing_evidence,
       (r.linked_account_id IS NOT NULL OR EXISTS (
           SELECT 1 FROM budget_receipt_link_members WHERE receipt_id = r.id AND owner = r.owner
       ) OR EXISTS (
           SELECT 1 FROM budget_receipt_link_groups WHERE evidence_receipt_id = r.id AND owner = r.owner
       )) AS linked_to_transaction,
       EXISTS (
           SELECT 1 FROM app_meta
           WHERE key = :failed_gateway || lower(hex(r.owner)) || ':' || r.gateway || ':' || r.gateway_ref_hmac
       ) AS has_matching_failed_gateway_registration
FROM candidate_receipts AS c
JOIN budget_receipts AS r ON r.id = c.receipt_id AND r.owner = c.owner
ORDER BY r.id
"""

_INCOMING_EVIDENCE = _CANDIDATES + """
SELECT r.id, r.status, date(r.created_at, 'unixepoch') AS created_at, r.evidence_for_receipt_id
FROM budget_receipts AS r
JOIN candidate_receipts AS c ON c.receipt_id = r.evidence_for_receipt_id AND c.owner = r.owner
ORDER BY r.id
"""

_META_PREFIXES = {
    "gateway_ref": _GATEWAY_REF_PREFIX,
    "sender": _PAYMENT_SENDER_PREFIX,
    "order_ref": _PAYMENT_ORDER_PREFIX,
    "document": _DOCUMENT_NUMBER_PREFIX,
    "failed_gateway": _GATEWAY_FAILED_PREFIX,
}

_TRUSTED_EFFECTS = (
    "has_gateway_ref_hmac",
    "has_secondary_gateway_refs",
    "has_sender_hmac",
    "has_order_reference_hmac",
    "has_document_provenance",
    "has_rfc_message_id_hmac",
    "has_outgoing_evidence",
    "has_incoming_evidence",
    "linked_to_transaction",
)


def audit_forward_trust(path):
    uri = Path(path).absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")  # Keep all three projections on the same snapshot.
        messages = [dict(row) for row in connection.execute(_MESSAGES)]
        receipts = [dict(row) for row in connection.execute(_RECEIPTS, _META_PREFIXES)]
        incoming = [dict(row) for row in connection.execute(_INCOMING_EVIDENCE)]
        assert connection.total_changes == 0

    messages_by_receipt = defaultdict(list)
    for message in messages:
        message["has_rfc_message_id_hmac"] = bool(message["has_rfc_message_id_hmac"])
        messages_by_receipt[message["receipt_id"]].append(message)

    incoming_targets = {row.pop("evidence_for_receipt_id") for row in incoming}
    receipt_paths = Counter()
    for receipt in receipts:
        sources = messages_by_receipt[receipt["id"]]
        paths = sorted({source["trust_path"] for source in sources})
        receipt_paths.update(paths)
        receipt["trust_paths"] = paths
        receipt["has_rfc_message_id_hmac"] = any(source["has_rfc_message_id_hmac"] for source in sources)
        receipt["has_incoming_evidence"] = receipt["id"] in incoming_targets
        for field in (*_TRUSTED_EFFECTS, "forwarded_manually", "has_forwarded_sender_domain",
                      "has_matching_failed_gateway_registration"):
            receipt[field] = bool(receipt[field])
        receipt["has_trusted_sender_effects"] = receipt["status"] == "confirmed" or any(
            receipt[field] for field in _TRUSTED_EFFECTS
        )

    other_evidence = [row for row in incoming if row["id"] not in messages_by_receipt]
    detach_evidence = {row["id"] for row in incoming}
    detach_evidence.update(row["id"] for row in receipts if row["has_outgoing_evidence"])
    return {
        "counts": {
            "receipts": {
                "total": len(receipts),
                "by_trust_path": dict(receipt_paths),
                "by_status": dict(Counter(row["status"] for row in receipts)),
                "with_trusted_sender_effects": sum(row["has_trusted_sender_effects"] for row in receipts),
            },
            "gmail_messages": {
                "total": len(messages),
                "by_trust_path": dict(Counter(row["trust_path"] for row in messages)),
                "by_status": dict(Counter(row["status"] for row in messages)),
            },
            "other_evidence_receipts": len(other_evidence),
            "matching_failed_gateway_registrations": sum(
                row["has_matching_failed_gateway_registration"] for row in receipts
            ),
        },
        "receipts": receipts,
        "gmail_messages": messages,
        "other_evidence_receipts": other_evidence,
        "suggested_remediation": {
            "would_reclassify_to_needs_review": [row["id"] for row in receipts if row["status"] != "needs_review"],
            "would_detach_gateway_refs": [
                row["id"] for row in receipts if row["has_gateway_ref_hmac"] or row["has_secondary_gateway_refs"]
            ],
            "would_detach_evidence": sorted(detach_evidence),
        },
    }


def run_audit_command(path):
    try:
        report = audit_forward_trust(db_path() if path is None else path)
    except (OSError, sqlite3.Error):
        print("Gmail forward trust audit failed to read the database", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0
