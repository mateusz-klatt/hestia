"""Read-only report of forward receipts that entered the trusted import path."""
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

from ..db import db_path
from .gmail_store import (
    MAX_GATEWAY_REFS,
    _DOCUMENT_NUMBER_PREFIX,
    _GATEWAY_FAILED_PREFIX,
    _GATEWAY_REF_PREFIX,
    _PAYMENT_ORDER_PREFIX,
    _PAYMENT_PAYEE_PREFIX,
    _PAYMENT_SENDER_PREFIX,
)

_CANDIDATES = """
WITH forward_messages AS (
    SELECT m.rowid AS gmail_row_id, m.receipt_id, m.owner, m.trust_path, m.outcome AS status,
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
SELECT gmail_row_id, receipt_id, status, trust_path, has_rfc_message_id_hmac, created_at
FROM forward_messages
ORDER BY receipt_id, trust_path, status, created_at, has_rfc_message_id_hmac, gmail_row_id
"""

# The Gmail primary key contains sensitive values. Use the SQLite rowid from this snapshot.
_TOMBSTONES = """
SELECT rowid AS id, date(created_at, 'unixepoch') AS created_at,
       receipt_id IS NOT NULL AS has_receipt_id
FROM budget_gmail_messages
WHERE outcome = 'deleted' AND rfc_message_id_hmac IS NOT NULL
  AND trust_path IN ('owner_forward', 'spouse_forward')
ORDER BY rowid
"""

_RECEIPTS = _CANDIDATES + """
SELECT r.id, r.status, date(r.created_at, 'unixepoch') AS created_at,
       r.forwarded_manually,
       r.forwarded_sender_domain IS NOT NULL AS has_forwarded_sender_domain,
       r.gateway_ref_hmac IS NOT NULL AS has_gateway_ref_hmac,
       EXISTS (SELECT 1 FROM app_meta WHERE key = :gateway_ref || r.id) AS has_secondary_gateway_refs,
       EXISTS (SELECT 1 FROM app_meta WHERE key = :sender || r.id) AS has_sender_hmac,
       EXISTS (SELECT 1 FROM app_meta WHERE key = :order_ref || r.id) AS has_order_reference_hmac,
       EXISTS (SELECT 1 FROM app_meta WHERE key = :payee || r.id) AS has_payee_provenance,
       EXISTS (SELECT 1 FROM app_meta WHERE key = :document || r.id) AS has_document_provenance,
       r.evidence_for_receipt_id IS NOT NULL AS has_outgoing_evidence,
       (r.linked_account_id IS NOT NULL OR EXISTS (
           SELECT 1 FROM budget_receipt_link_members WHERE receipt_id = r.id AND owner = r.owner
       ) OR EXISTS (
           SELECT 1 FROM budget_receipt_link_groups WHERE evidence_receipt_id = r.id AND owner = r.owner
       )) AS linked_to_transaction
FROM candidate_receipts AS c
JOIN budget_receipts AS r ON r.id = c.receipt_id AND r.owner = c.owner
ORDER BY r.id
"""

# Incoming secondary refs and former primary refs share the same JSON array.
# Match the store's array validation and keep the reference and key comparisons in SQLite.
_GATEWAY_REFS = _CANDIDATES + """
, gateways AS (
    SELECT r.id,
           :failed_gateway || lower(hex(r.owner)) || ':' || r.gateway || ':' AS marker_prefix,
           CASE WHEN json_valid(meta.value) THEN meta.value END AS secondary_refs
    FROM candidate_receipts AS c
    JOIN budget_receipts AS r ON r.id = c.receipt_id AND r.owner = c.owner
    LEFT JOIN app_meta AS meta ON meta.key = :gateway_ref || r.id
    WHERE r.gateway IS NOT NULL
)
SELECT g.id AS receipt_id,
       CASE WHEN ref.value = r.gateway_ref_hmac THEN 'primary' ELSE 'secondary' END AS ref_kind,
       marker.rowid AS marker_id,
       date(json_extract(CASE WHEN json_valid(marker.value) THEN marker.value END, '$.expires_at'),
            'unixepoch') AS expires_at
FROM gateways AS g
JOIN budget_receipts AS r ON r.id = g.id
CROSS JOIN json_each(json_insert(
    CASE WHEN json_type(g.secondary_refs) = 'array'
           AND json_array_length(g.secondary_refs) < :max_gateway_refs
           AND NOT EXISTS (
               SELECT 1 FROM json_each(g.secondary_refs) AS item
               WHERE item.type != 'text' OR item.value = ''
           )
         THEN g.secondary_refs ELSE '[]' END,
    '$[#]', r.gateway_ref_hmac
)) AS ref
LEFT JOIN app_meta AS marker ON marker.key = g.marker_prefix || ref.value
WHERE ref.type = 'text'
GROUP BY g.id, ref.value
ORDER BY g.id, expires_at, ref_kind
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
    "payee": _PAYMENT_PAYEE_PREFIX,
    "document": _DOCUMENT_NUMBER_PREFIX,
    "failed_gateway": _GATEWAY_FAILED_PREFIX,
    "max_gateway_refs": MAX_GATEWAY_REFS,
}

_TRUSTED_EFFECTS = (
    "has_gateway_ref_hmac",
    "has_secondary_gateway_refs",
    "has_sender_hmac",
    "has_order_reference_hmac",
    "has_payee_provenance",
    "has_document_provenance",
    "has_rfc_message_id_hmac",
    "has_outgoing_evidence",
    "has_incoming_evidence",
    "linked_to_transaction",
)

_REMEDIATION_NOTE = (
    "Changing status to needs_review alone leaves blocking keys active. "
    "Setting forwarded_manually=1 hides the receipt and any remaining blockers from the next audit. "
    "That flag neutralizes RFC dedupe for linked Gmail rows. Clear the RFC key on tombstoned rows. "
    "Gmail row IDs are SQLite rowids from this snapshot."
)

_KNOWN_LIMITS = (
    "A skipped_duplicate forward can upgrade another gateway receipt. The gateway_upgrade audit "
    "has no Gmail ID, so the upgrade cannot be attributed to the forward.",
    "Receipts whose Gmail rows have been deleted by the 400-day provenance retention rule "
    "cannot be attributed to a forward.",
)


def audit_forward_trust(path):
    uri = Path(path).absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")  # Keep all projections on the same snapshot.
        messages = [dict(row) for row in connection.execute(_MESSAGES)]
        tombstones = [dict(row) for row in connection.execute(_TOMBSTONES)]
        receipts = [dict(row) for row in connection.execute(_RECEIPTS, _META_PREFIXES)]
        gateway_refs = connection.execute(_GATEWAY_REFS, _META_PREFIXES).fetchall()
        incoming = [dict(row) for row in connection.execute(_INCOMING_EVIDENCE)]
        assert connection.total_changes == 0

    gmail_rows_with_rfc_keys = {row["id"] for row in tombstones}
    for row in tombstones:
        row["has_receipt_id"] = bool(row["has_receipt_id"])
        row["has_rfc_message_id_hmac"] = True

    messages_by_receipt = defaultdict(list)
    for message in messages:
        row_id = message.pop("gmail_row_id")
        message["has_rfc_message_id_hmac"] = bool(message["has_rfc_message_id_hmac"])
        if message["has_rfc_message_id_hmac"] and message["status"] in ("imported", "deleted"):
            gmail_rows_with_rfc_keys.add(row_id)
        messages_by_receipt[message["receipt_id"]].append(message)

    secondary_ref_counts = Counter()
    markers_by_receipt = defaultdict(list)
    matched_marker_ids = set()
    for receipt_id, ref_kind, marker_id, expires_at in gateway_refs:
        if ref_kind == "secondary":
            secondary_ref_counts[receipt_id] += 1
        if marker_id is not None:
            markers_by_receipt[receipt_id].append((ref_kind, expires_at))
            matched_marker_ids.add(marker_id)

    incoming_targets = {row.pop("evidence_for_receipt_id") for row in incoming}
    receipt_paths = Counter()
    receipt_remediation = []
    for receipt in receipts:
        receipt_id = receipt["id"]
        sources = messages_by_receipt[receipt_id]
        paths = sorted({source["trust_path"] for source in sources})
        receipt_paths.update(paths)
        receipt["trust_paths"] = paths
        receipt["has_rfc_message_id_hmac"] = any(source["has_rfc_message_id_hmac"] for source in sources)
        receipt["has_incoming_evidence"] = receipt_id in incoming_targets
        for field in (*_TRUSTED_EFFECTS, "forwarded_manually", "has_forwarded_sender_domain"):
            receipt[field] = bool(receipt[field])
        receipt["has_trusted_sender_effects"] = receipt["status"] == "confirmed" or any(
            receipt[field] for field in _TRUSTED_EFFECTS
        )
        markers = markers_by_receipt[receipt_id]
        marker_counts = Counter(kind for kind, _ in markers)
        receipt["has_matching_failed_gateway_registration"] = bool(markers)
        receipt["failed_gateway_markers"] = {
            "count": len(markers),
            "expiry_dates": [expires_at for _, expires_at in markers],
        }
        blocking_keys = {
            "failed_gateway_marker_primary": marker_counts["primary"],
            "failed_gateway_marker_secondary": marker_counts["secondary"],
            "payment_sender_app_meta": int(receipt["has_sender_hmac"]),
            "payment_order_app_meta": int(receipt["has_order_reference_hmac"]),
            "payment_payee_app_meta": int(receipt["has_payee_provenance"]),
            "document_number_app_meta": int(receipt["has_document_provenance"]),
            "gateway_ref_hmac": int(receipt["has_gateway_ref_hmac"]),
            "secondary_gateway_refs": secondary_ref_counts[receipt_id],
            "secondary_gateway_refs_app_meta": int(receipt["has_secondary_gateway_refs"]),
        }
        receipt_remediation.append({
            "id": receipt_id,
            "would_set_forwarded_manually": True,
            "blocking_keys": {key: count for key, count in blocking_keys.items() if count},
        })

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
            "tombstoned_forward_gmail_rows": len(tombstones),
            "other_evidence_receipts": len(other_evidence),
            "matching_failed_gateway_registrations": len(matched_marker_ids),
        },
        "receipts": receipts,
        "gmail_messages": messages,
        "tombstoned_forward_gmail_rows": tombstones,
        "other_evidence_receipts": other_evidence,
        "suggested_remediation": {
            "note": _REMEDIATION_NOTE,
            "would_reclassify_to_needs_review": [row["id"] for row in receipts if row["status"] != "needs_review"],
            "would_detach_gateway_refs": [
                row["id"] for row in receipts if row["has_gateway_ref_hmac"] or row["has_secondary_gateway_refs"]
            ],
            "would_detach_evidence": sorted(detach_evidence),
            "receipts": receipt_remediation,
            "gmail_rows": [
                {"id": row_id, "blocking_keys": {"rfc_message_id_hmac": 1}}
                for row_id in sorted(gmail_rows_with_rfc_keys)
            ],
        },
        "known_limits": _KNOWN_LIMITS,
    }


def run_audit_command(path):
    try:
        report = audit_forward_trust(db_path() if path is None else path)
    except (OSError, sqlite3.Error):
        print("Gmail forward trust audit failed to read the database", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0
