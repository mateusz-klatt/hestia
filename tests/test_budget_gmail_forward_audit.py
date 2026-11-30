from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from sqlalchemy import text

from hestia import db
from hestia.budget import __main__ as cli, gmail_forward_audit
from hestia.budget.gmail_store import (
    _document_number_key, _failed_gateway_key, _gateway_ref_key, _payment_order_key, _payment_payee_key,
    _payment_sender_key,
)

_OWNER = "Synthetic Żaneta"
_OTHER_OWNER = "Synthetic Other Owner"
_MERCHANT = "Synthetic Merchant Name"
_GATEWAY = "Synthetic Gateway Name"
_EMAIL = "synthetic-forward@example.test"
_AMOUNT = "98765.43"
_TEXT = "Synthetic private receipt body"
_CREATED = datetime(2026, 11, 20, 23, 30, tzinfo=UTC).timestamp()
_GATEWAY_HMAC = "a" * 64
_RFC_HMAC = "b" * 64
_SENDER_HMAC = "c" * 64
_ORDER_HMAC = "d" * 64
_DOCUMENT_HMAC = "e" * 64
_SECONDARY_HMAC = "f" * 64
_FORMER_PRIMARY_HMAC = "1" * 64
_PAYEE_HMAC = "2" * 64


def _receipt(receipt_id, **fields):
    defaults = dict(
        owner=_OWNER, status="imported", source_kind="email", version=1,
        raw_shop_name=_MERCHANT, total_amount=_AMOUNT, currency="PLN", payment_method="card",
        receipt_date="2026-11-18", raw_ocr_text=_TEXT, raw_text_expires_at=_CREATED + 86400,
        created_at=_CREATED, updated_at=_CREATED,
    )
    return db.BudgetReceipt(id=receipt_id, **(defaults | fields))


def _gmail_id(name):
    return sha256(name.encode()).hexdigest()


def _message(name, receipt_id, *, trust="owner_forward", outcome="imported", rfc=None):
    return db.BudgetGmailMessage(
        owner=_OWNER, gmail_id_hmac=_gmail_id(name), trust_path=trust, outcome=outcome, receipt_id=receipt_id,
        internal_date=_CREATED - 86400, created_at=_CREATED + 86400, rfc_message_id_hmac=rfc,
    )


def _registration(owner, gateway, ref, *, expires_at=_CREATED + 86400):
    return db.AppMeta(
        key=_failed_gateway_key(owner, gateway, ref),
        value=json.dumps({"gateway": gateway, "ref_hmac": ref, "expires_at": expires_at}),
    )


def _gmail_row_id(session, name):
    return session.scalar(text(
        "SELECT rowid FROM budget_gmail_messages WHERE owner = :owner AND gmail_id_hmac = :gmail_id"
    ), {"owner": _OWNER, "gmail_id": _gmail_id(name)})


class GmailForwardAuditTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "audit #?.db"
        _, self.sessions = db.init_db(self.path)
        with self.sessions.begin() as session:
            session.add_all(db.User(username=owner, password_hash="fixture") for owner in (_OWNER, _OTHER_OWNER))

    def _invoke(self, *options):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main([*options, "gmail", "audit-forward-trust"])
        return code, out.getvalue(), err.getvalue()

    def _report(self):
        code, out, err = self._invoke("--db", str(self.path))
        self.assertEqual((code, err), (0, ""))
        return json.loads(out)

    def test_reports_production_shape_and_external_evidence(self):
        with self.sessions.begin() as session:
            session.add_all([
                _receipt("spouse-gateway", gateway=_GATEWAY, gateway_ref_hmac=_GATEWAY_HMAC),
                _receipt("spouse-plain"),
                _receipt("manual", forwarded_manually=1, status="needs_review"),
                _receipt("direct", gateway=_GATEWAY, gateway_ref_hmac=_SECONDARY_HMAC),
                _receipt("orphan"),
            ])
            session.flush()
            session.add_all([
                _receipt("other-evidence", evidence_for_receipt_id="spouse-gateway", gateway=_GATEWAY),
                _message("gateway", "spouse-gateway", trust="spouse_forward"),
                _message("plain", "spouse-plain", trust="spouse_forward"),
                _message("manual", "manual"),
                _message("direct", "direct", trust="direct_allowlist", rfc=_RFC_HMAC),
                _message("deleted", None, outcome="deleted"),
                _registration(_OWNER, _GATEWAY, _GATEWAY_HMAC),
                _registration(_OTHER_OWNER, _GATEWAY, _GATEWAY_HMAC),
                _registration(_OWNER, "Another Synthetic Gateway", _GATEWAY_HMAC),
                _registration(_OWNER, _GATEWAY, _SECONDARY_HMAC),
            ])

        report = self._report()
        self.assertEqual(report["counts"], {
            "receipts": {
                "total": 2, "by_trust_path": {"spouse_forward": 2}, "by_status": {"imported": 2},
                "with_trusted_sender_effects": 1,
            },
            "gmail_messages": {"total": 2, "by_trust_path": {"spouse_forward": 2}, "by_status": {"imported": 2}},
            "tombstoned_forward_gmail_rows": 0,
            "other_evidence_receipts": 1,
            "matching_failed_gateway_registrations": 1,
        })
        gateway, plain = report["receipts"]
        self.assertEqual((gateway["id"], gateway["status"], gateway["trust_paths"], gateway["created_at"]),
                         ("spouse-gateway", "imported", ["spouse_forward"], "2026-11-20"))
        self.assertIs(gateway["forwarded_manually"], False)
        self.assertIs(gateway["has_gateway_ref_hmac"], True)
        self.assertIs(gateway["has_incoming_evidence"], True)
        self.assertIs(gateway["has_matching_failed_gateway_registration"], True)
        self.assertIs(gateway["has_trusted_sender_effects"], True)
        self.assertEqual(plain["id"], "spouse-plain")
        self.assertIs(plain["has_gateway_ref_hmac"], False)
        self.assertIs(plain["has_trusted_sender_effects"], False)
        self.assertEqual(report["gmail_messages"], [
            {"receipt_id": receipt_id, "status": "imported", "trust_path": "spouse_forward",
             "has_rfc_message_id_hmac": False, "created_at": "2026-11-21"}
            for receipt_id in ("spouse-gateway", "spouse-plain")
        ])
        self.assertEqual(report["other_evidence_receipts"],
                         [{"id": "other-evidence", "status": "imported", "created_at": "2026-11-20"}])
        remediation = report["suggested_remediation"]
        self.assertEqual(remediation["would_reclassify_to_needs_review"], ["spouse-gateway", "spouse-plain"])
        self.assertEqual(remediation["would_detach_gateway_refs"], ["spouse-gateway"])
        self.assertEqual(remediation["would_detach_evidence"], ["other-evidence"])

    def test_detects_each_trusted_effect_and_counts_each_receipt_once(self):
        with self.sessions.begin() as session:
            session.add(db.BudgetConnection(
                id="bank", owner=_OWNER, application_id="fixture", bank_name="Fixture",
                country="PL", enabled=True, next_attempt=0, failures=0,
            ))
            session.flush()
            session.add(db.BudgetAccount(id="account", connection_id="bank", owner=_OWNER,
                                         identification_hash="fixture", enabled=True, balances_json="{}"))
            session.flush()
            session.add_all(db.BudgetTransaction(account_id="account", entry_reference=entry, payload_json="{}",
                                                observed_at=_CREATED, uncertain=False) for entry in ("direct", "group"))
            session.flush()
            session.add_all([
                _receipt("confirmed", status="confirmed"),
                _receipt("linked", status="needs_review", linked_account_id="account", linked_entry_ref="direct",
                         linked_evidence="{}", linked_fingerprint="fixture"),
                _receipt("group-member", status="needs_review"),
                _receipt("group-evidence", status="needs_review", gateway=_GATEWAY),
                _receipt("target"),
                _receipt("sender"),
                _receipt("order"),
                _receipt("payee"),
                _receipt("document"),
                _receipt("rfc"),
                _receipt("secondary", gateway=_GATEWAY),
            ])
            session.flush()
            session.add_all([
                _receipt("outgoing", evidence_for_receipt_id="target", gateway=_GATEWAY),
                db.BudgetReceiptLinkGroup(
                    id="group", owner=_OWNER, account_id="account", entry_reference="group",
                    currency="PLN", tx_amount=_AMOUNT, credit_debit_indicator="DBIT",
                    status="needs_review", evidence_receipt_id="group-evidence", linked_evidence="{}",
                    linked_fingerprint="fixture", version=1, created_at=_CREATED, updated_at=_CREATED,
                ),
                db.AppMeta(key=_payment_sender_key("sender"), value=_SENDER_HMAC),
                db.AppMeta(key=_payment_order_key("order"), value=_ORDER_HMAC),
                db.AppMeta(key=_payment_payee_key("payee"), value=""),
                db.AppMeta(key=_document_number_key("document"), value=json.dumps({"hmac": _DOCUMENT_HMAC})),
                db.AppMeta(key=_gateway_ref_key("secondary"), value=json.dumps([_SECONDARY_HMAC])),
            ])
            session.flush()
            session.add(db.BudgetReceiptLinkMember(group_id="group", owner=_OWNER, receipt_id="group-member"))
            expected = {
                "confirmed": "has_trusted_sender_effects",
                "linked": "linked_to_transaction",
                "group-member": "linked_to_transaction",
                "group-evidence": "linked_to_transaction",
                "outgoing": "has_outgoing_evidence",
                "target": "has_incoming_evidence",
                "sender": "has_sender_hmac",
                "order": "has_order_reference_hmac",
                "payee": "has_payee_provenance",
                "document": "has_document_provenance",
                "rfc": "has_rfc_message_id_hmac",
                "secondary": "has_secondary_gateway_refs",
            }
            session.add_all(_message(key, key, rfc=_RFC_HMAC if key == "rfc" else None) for key in expected)
            session.add(_message("extra", "rfc", trust="spouse_forward", outcome="skipped_duplicate", rfc=_RFC_HMAC))
            session.add(_message("extra-owner", "rfc"))
            session.flush()
            rfc_row_id = _gmail_row_id(session, "rfc")

        report = self._report()
        self.assertEqual(report["counts"]["receipts"], {
            "total": 12, "by_trust_path": {"owner_forward": 12, "spouse_forward": 1},
            "by_status": {"confirmed": 1, "imported": 8, "needs_review": 3},
            "with_trusted_sender_effects": 12,
        })
        self.assertEqual(report["counts"]["gmail_messages"], {
            "total": 14, "by_trust_path": {"owner_forward": 13, "spouse_forward": 1},
            "by_status": {"imported": 13, "skipped_duplicate": 1},
        })
        self.assertEqual(report["other_evidence_receipts"], [])
        remediation = report["suggested_remediation"]
        self.assertEqual(remediation["would_reclassify_to_needs_review"],
                         sorted(set(expected) - {"linked", "group-member", "group-evidence"}))
        self.assertEqual(remediation["would_detach_gateway_refs"], ["secondary"])
        self.assertEqual(remediation["would_detach_evidence"], ["outgoing"])
        self.assertEqual(remediation["gmail_rows"], [
            {"id": rfc_row_id, "blocking_keys": {"rfc_message_id_hmac": 1}},
        ])
        for row in report["receipts"]:
            with self.subTest(receipt=row["id"]):
                self.assertIs(row[expected[row["id"]]], True)
                self.assertIs(row["has_trusted_sender_effects"], True)

    def test_gateway_marker_requires_exact_ref_and_same_owner_and_gateway(self):
        with self.sessions.begin() as session:
            session.add(_receipt("gateway", gateway=_GATEWAY, gateway_ref_hmac=_GATEWAY_HMAC))
            session.flush()
            session.add_all([
                _message("gateway", "gateway"),
                _registration(_OTHER_OWNER, _GATEWAY, _GATEWAY_HMAC),
                _registration(_OWNER, "Another Synthetic Gateway", _GATEWAY_HMAC),
                _registration(_OWNER, _GATEWAY, "a" * 63 + "b"),
            ])
        report = self._report()
        self.assertEqual(report["counts"]["matching_failed_gateway_registrations"], 0)
        self.assertIs(report["receipts"][0]["has_matching_failed_gateway_registration"], False)

    def test_tombstones_with_live_forward_rfc_keys_have_safe_row_ids(self):
        with self.sessions.begin() as session:
            session.add(_receipt("still-linked"))
            session.flush()
            session.add_all([
                _message("owner-tombstone", None, outcome="deleted", rfc=_RFC_HMAC),
                _message("spouse-tombstone", None, trust="spouse_forward", outcome="deleted", rfc=_RFC_HMAC),
                _message("linked-tombstone", "still-linked", outcome="deleted", rfc=_RFC_HMAC),
                _message("cleared-tombstone", None, outcome="deleted"),
                _message("direct-tombstone", None, trust="direct_allowlist", outcome="deleted", rfc=_RFC_HMAC),
                _message("skipped-forward", None, outcome="skipped_duplicate", rfc=_RFC_HMAC),
            ])
            session.flush()
            expected = {
                _gmail_row_id(session, name): name == "linked-tombstone"
                for name in ("owner-tombstone", "spouse-tombstone", "linked-tombstone")
            }

        report = self._report()
        self.assertEqual(report["counts"]["tombstoned_forward_gmail_rows"], 3)
        self.assertEqual(report["tombstoned_forward_gmail_rows"], [
            {"id": row_id, "created_at": "2026-11-21", "has_receipt_id": expected[row_id],
             "has_rfc_message_id_hmac": True}
            for row_id in sorted(expected)
        ])
        self.assertEqual(report["suggested_remediation"]["gmail_rows"], [
            {"id": row_id, "blocking_keys": {"rfc_message_id_hmac": 1}} for row_id in sorted(expected)
        ])

    def test_gateway_markers_match_new_primary_secondary_and_former_primary(self):
        with self.sessions.begin() as session:
            session.add_all([
                _receipt("upgraded", gateway=_GATEWAY, gateway_ref_hmac=_GATEWAY_HMAC),
                _receipt("overlap", gateway=_GATEWAY, gateway_ref_hmac=_FORMER_PRIMARY_HMAC),
            ])
            session.flush()
            session.add_all([
                _message("upgraded", "upgraded"),
                _message("overlap", "overlap"),
                # The upgrade stores former primary and incoming secondary in the same list.
                # A redundant copy of the current primary must not double-count its marker.
                db.AppMeta(key=_gateway_ref_key("upgraded"),
                           value=json.dumps([_FORMER_PRIMARY_HMAC, _SECONDARY_HMAC, _GATEWAY_HMAC])),
                _registration(_OWNER, _GATEWAY, _GATEWAY_HMAC),
                _registration(_OWNER, _GATEWAY, _SECONDARY_HMAC),
                _registration(_OWNER, _GATEWAY, _FORMER_PRIMARY_HMAC, expires_at=_CREATED + 3 * 86400),
                _registration(_OTHER_OWNER, _GATEWAY, _SECONDARY_HMAC),
                _registration(_OWNER, "Another Synthetic Gateway", _FORMER_PRIMARY_HMAC),
            ])

        report = self._report()
        self.assertEqual(report["counts"]["matching_failed_gateway_registrations"], 3)
        overlap, upgraded = report["receipts"]
        self.assertEqual(overlap["failed_gateway_markers"], {"count": 1, "expiry_dates": ["2026-11-23"]})
        self.assertEqual(upgraded["failed_gateway_markers"],
                         {"count": 3, "expiry_dates": ["2026-11-21", "2026-11-21", "2026-11-23"]})
        self.assertEqual(report["suggested_remediation"]["receipts"][1], {
            "id": "upgraded",
            "would_set_forwarded_manually": True,
            "blocking_keys": {
                "failed_gateway_marker_primary": 1, "failed_gateway_marker_secondary": 2,
                "gateway_ref_hmac": 1, "secondary_gateway_refs": 2, "secondary_gateway_refs_app_meta": 1,
            },
        })

    def test_invalid_secondary_ref_metadata_does_not_match_markers(self):
        with self.sessions.begin() as session:
            invalid = {
                "broken-json": "[",
                "not-an-array": json.dumps({"ref": _SECONDARY_HMAC}),
                "invalid-items": json.dumps([_SECONDARY_HMAC, ""]),
                "too-many": json.dumps([_SECONDARY_HMAC] * 4),
            }
            session.add_all(_receipt(receipt_id, gateway=_GATEWAY) for receipt_id in invalid)
            session.flush()
            for receipt_id, payload in invalid.items():
                session.add(_message(receipt_id, receipt_id))
                session.add(db.AppMeta(key=_gateway_ref_key(receipt_id), value=payload))
            session.add(_registration(_OWNER, _GATEWAY, _SECONDARY_HMAC))

        report = self._report()
        self.assertEqual(report["counts"]["matching_failed_gateway_registrations"], 0)
        self.assertEqual(report["suggested_remediation"]["receipts"], [
            {"id": receipt_id, "would_set_forwarded_manually": True,
             "blocking_keys": {"secondary_gateway_refs_app_meta": 1}} for receipt_id in sorted(invalid)
        ])

    def test_reports_every_blocking_key_without_private_values(self):
        with self.sessions.begin() as session:
            session.add(_receipt("receipt-01", gateway=_GATEWAY, gateway_ref_hmac=_GATEWAY_HMAC,
                                 forwarded_sender_domain="example.test"))
            session.flush()
            session.add_all([
                _message("private-message-id", "receipt-01", rfc=_RFC_HMAC),
                _message("private-deleted-message-id", None, outcome="deleted", rfc=_RFC_HMAC),
                db.AppMeta(key=_payment_sender_key("receipt-01"), value=_SENDER_HMAC),
                db.AppMeta(key=_payment_order_key("receipt-01"), value=_ORDER_HMAC),
                db.AppMeta(key=_payment_payee_key("receipt-01"), value=_PAYEE_HMAC),
                db.AppMeta(key=_document_number_key("receipt-01"),
                           value=json.dumps({"hmac": _DOCUMENT_HMAC, "sender": _EMAIL})),
                db.AppMeta(key=_gateway_ref_key("receipt-01"), value=json.dumps([_SECONDARY_HMAC])),
                _registration(_OWNER, _GATEWAY, _GATEWAY_HMAC),
                _registration(_OWNER, _GATEWAY, _SECONDARY_HMAC),
            ])
            session.flush()
            gmail_row_ids = sorted(_gmail_row_id(session, name)
                                  for name in ("private-message-id", "private-deleted-message-id"))
        code, out, err = self._invoke("--db", str(self.path))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("receipt-01", out)
        for private in (_OWNER, _OTHER_OWNER, _MERCHANT, _GATEWAY, _EMAIL, "example.test", _AMOUNT, _TEXT,
                        _GATEWAY_HMAC, _RFC_HMAC, _SENDER_HMAC, _ORDER_HMAC, _DOCUMENT_HMAC, _SECONDARY_HMAC,
                        _PAYEE_HMAC, "private-message-id", "private-deleted-message-id",
                        _gmail_id("private-message-id"), _gmail_id("private-deleted-message-id"),
                        _failed_gateway_key(_OWNER, _GATEWAY, _GATEWAY_HMAC)):
            with self.subTest(private=private):
                self.assertNotIn(private, out)
        report = json.loads(out)
        remediation = report["suggested_remediation"]
        self.assertEqual(remediation["receipts"], [{
            "id": "receipt-01",
            "would_set_forwarded_manually": True,
            "blocking_keys": {
                "failed_gateway_marker_primary": 1, "failed_gateway_marker_secondary": 1,
                "payment_sender_app_meta": 1, "payment_order_app_meta": 1, "payment_payee_app_meta": 1,
                "document_number_app_meta": 1, "gateway_ref_hmac": 1, "secondary_gateway_refs": 1,
                "secondary_gateway_refs_app_meta": 1,
            },
        }])
        self.assertEqual(remediation["gmail_rows"], [
            {"id": row_id, "blocking_keys": {"rfc_message_id_hmac": 1}} for row_id in gmail_row_ids
        ])
        self.assertIn("Changing status to needs_review alone leaves blocking keys active", remediation["note"])
        self.assertIn("Setting forwarded_manually=1 hides the receipt", remediation["note"])
        self.assertEqual(len(report["known_limits"]), 2)
        self.assertIn("skipped_duplicate", report["known_limits"][0])
        self.assertIn("gateway_upgrade", report["known_limits"][0])
        self.assertIn("400-day", report["known_limits"][1])

    def test_uses_read_only_connection_and_leaves_database_unchanged(self):
        with self.sessions.begin() as session:
            session.add(_receipt("receipt-01", gateway=_GATEWAY, gateway_ref_hmac=_GATEWAY_HMAC))
            session.flush()
            session.add_all([
                _message("gmail", "receipt-01", rfc=_RFC_HMAC),
                _message("tombstone", None, outcome="deleted", rfc=_RFC_HMAC),
                db.AppMeta(key=_gateway_ref_key("receipt-01"), value=json.dumps([_SECONDARY_HMAC])),
                _registration(_OWNER, _GATEWAY, _SECONDARY_HMAC),
            ])

        connect = sqlite3.connect
        statements = []

        def probe(*args, **kwargs):
            connection = connect(*args, **kwargs)
            self.assertTrue(kwargs["uri"])
            self.assertTrue(args[0].endswith("?mode=ro"))
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                connection.execute("CREATE TABLE audit_write_probe (id)")
            connection.set_trace_callback(statements.append)
            return connection

        with closing(connect(self.path)) as connection:
            before = list(connection.iterdump())
            with mock.patch.dict(os.environ, {"HESTIA_DB": str(self.path)}, clear=True), \
                 mock.patch.object(gmail_forward_audit.sqlite3, "connect", side_effect=probe) as opened:
                code, out, err = self._invoke()
            opened.assert_called_once()
            self.assertEqual((code, err), (0, ""))
            counts = json.loads(out)["counts"]
            self.assertEqual(counts["receipts"]["total"], 1)
            self.assertEqual(counts["tombstoned_forward_gmail_rows"], 1)
            self.assertEqual(counts["matching_failed_gateway_registrations"], 1)
            self.assertEqual(list(connection.iterdump()), before)
        self.assertEqual([statement.split()[0] for statement in statements],
                         ["BEGIN", "WITH", "SELECT", "WITH", "WITH", "WITH"])

    def test_missing_database_fails_without_creation_or_path_disclosure(self):
        missing = self.path.with_name("private-file-name.db")
        self.assertEqual(self._invoke("--db", str(missing)),
                         (1, "", "Gmail forward trust audit failed to read the database\n"))
        self.assertFalse(missing.exists())

    def test_apply_flag_is_rejected(self):
        err = StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            cli.main(["--db", str(self.path), "gmail", "audit-forward-trust", "--apply"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("unrecognized arguments: --apply", err.getvalue())
