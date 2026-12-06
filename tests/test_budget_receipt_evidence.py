"""Owner-private receipt evidence suggestions and transactional attachment."""
import json
import unittest
from time import time
from unittest import mock
from uuid import uuid4

from hestia import api_contract, authz, db, store_sql, web
from hestia.budget import device_token, receipt_api, receipt_store
from hestia.budget.analytics_core import financial_fingerprint
from hestia.budget.gmail_store import (
    GATEWAY_REF_DOMAIN, GMAIL_MESSAGE_DOMAIN, ORDER_REFERENCE_DOMAIN, PAYMENT_PAYEE_DOMAIN,
    _payment_order_key, _payment_payee_key, _payment_strong_order_key, digest,
)
from tests import test_budget_api as api_fixture
from tests import test_budget_receipt_group_api as group_fixture


class ReceiptEvidenceTests(unittest.IsolatedAsyncioTestCase):
    _HMAC_SECRET = group_fixture.ReceiptGroupAPITests._HMAC_SECRET
    rows = api_fixture.BudgetAPITests.rows
    token = api_fixture.BudgetAPITests.token
    headers = api_fixture.BudgetAPITests.headers
    _add_receipt = group_fixture.ReceiptGroupAPITests._add_receipt
    _receipt_headers = group_fixture.ReceiptGroupAPITests._receipt_headers
    _post_receipt = group_fixture.ReceiptGroupAPITests._post_receipt

    async def asyncSetUp(self):
        self.addCleanup(device_token.reset_limits)
        await group_fixture.ReceiptGroupAPITests.asyncSetUp(self)

    def device_store(self):
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.activate_sessions_v2(path=self.path)
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
        return device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=api_fixture.SECRET)

    async def pair_device(self, name):
        pair = await self.client.post(device_token.PAIR_PATH, json={}, headers=self.headers(origin=True))
        self.assertEqual(pair.status, 200, await pair.text())
        redeem = await self.client.post(
            device_token.REDEEM_PATH, json={"code": (await pair.json())["code"], "device_name": name},
        )
        self.assertEqual(redeem.status, 200, await redeem.text())
        return await redeem.json()

    def source(self, *, shop_name="Fikcjusz Bistro", **overrides):
        receipt_id = str(uuid4())
        # The application's startup retention sweep may run while the fixtures are inserted.
        with self.sessions.begin() as session:
            session.add(db.BudgetReceipt(**({
                "id": receipt_id, "owner": "alice", "submitted_by": "alice", "raw_shop_name": shop_name,
                "receipt_date": "2026-04-15", "total_amount": "37.4200", "currency": "PLN",
                "status": "imported", "source_kind": "email", "payment_method": None,
                "import_expires_at": 2_900_000_000, "version": 1, "created_at": 2_000_000.0,
                "updated_at": 2_000_000.0,
            } | overrides)))
        return receipt_id

    def bank(self, ref, owner, **overrides):
        account = self.alice_id if owner == "alice" else self.bob_id
        payload = api_fixture.transaction(ref, **({
            "amount": "37.42", "booking_date": "2026-04-15",
            "remittance_information": ["Synthetic charge"],
        } | overrides))
        with self.sessions.begin() as session:
            session.add(db.BudgetTransaction(
                account_id=account, entry_reference=ref, payload_json=json.dumps(payload),
                observed_at=2_000_000.0, uncertain=False,
            ))
        return account, payload

    def target(self, ref, *, owner="alice", tx=None, **overrides):
        account, payload = self.bank(ref, owner, **(tx or {}))
        target = self._add_receipt(**({
            "owner": owner, "shop_name": "Fikcjusz", "receipt_date": "2026-04-15",
            "total_amount": "37.42", "forwarded_sender_domain": None,
        } | overrides))
        self.change(target, linked_account_id=account, linked_entry_ref=ref,
                    linked_fingerprint=financial_fingerprint(payload), linked_evidence="{}")
        return target

    def gateway_target(self, ref, *, payee_host, **overrides):
        target = self.target(ref, gateway="PayU", **({"shop_name": "PayU"} | overrides))
        self.change(target, document_kind="payment_confirmation", payee_host=payee_host)
        return target

    def change(self, receipt_id, **updates):
        with self.sessions.begin() as session:
            row = session.get(db.BudgetReceipt, receipt_id)
            for name, value in updates.items():
                setattr(row, name, value)

    def add_payment_provenance(self, key_for_receipt, value, *receipt_ids):
        now = time()
        with self.sessions.begin() as session:
            for receipt_id in receipt_ids:
                # The startup sweep removes provenance without a live Gmail message.
                session.add(db.BudgetGmailMessage(
                    owner="alice", gmail_id_hmac=digest(self._HMAC_SECRET, GMAIL_MESSAGE_DOMAIN, receipt_id),
                    internal_date=now, created_at=now, trust_path="direct_allowlist",
                    outcome="imported", receipt_id=receipt_id,
                ))
                session.add(db.AppMeta(key=key_for_receipt(receipt_id), value=value))

    def add_strong_order(self, order, *receipt_ids):
        self.add_payment_provenance(_payment_order_key, order, *receipt_ids)
        with self.sessions.begin() as session:
            session.add_all(db.AppMeta(key=_payment_strong_order_key(receipt_id), value=order)
                            for receipt_id in receipt_ids)

    async def detail_response(self, receipt_id, *, user="alice", version="0.69.0", device_token_secret=None):
        return await self.client.get(
            receipt_api.PREFIX + "/detail", params={"receipt_id": receipt_id},
            headers=self._receipt_headers(user, version=version, device_token_secret=device_token_secret),
        )

    async def detail(self, receipt_id, **credentials):
        response = await self.detail_response(receipt_id, **credentials)
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    async def attach(self, source, target, *, source_version=1, target_version=1, version="0.69.0",
                     user="alice", device_token_secret=None):
        return await self._post_receipt("attach-evidence", {
            "receipt_id": source, "expected_version": source_version,
            "target_receipt_id": target, "target_expected_version": target_version,
        }, version=version, user=user, device_token_secret=device_token_secret)

    async def test_distinctive_merchant_preview_and_explicit_attach_with_legacy_omission(self):
        source = self.source()
        target = self.target("distinctive", receipt_date="2026-04-13", total_amount="36.42",
                             tx={"booking_date": "2026-04-18", "transaction_date": "2026-04-17"})
        for version in (None, "0.66.0", "0.67.0", "0.68.0"):
            with self.subTest(version=version):
                self.assertNotIn("evidence_target", await self.detail(source, version=version))
                self.assertEqual((await self.attach(source, target, version=version)).status, 404)

        preview = await self.detail(source)
        api_contract.BudgetReceiptDetailResult.model_validate(preview)
        self.assertEqual(preview["candidates"], [])
        self.assertEqual(preview["evidence_target"], {
            "receipt_id": target, "version": 1, "raw_shop_name": "Fikcjusz", "receipt_date": "2026-04-13",
        })
        self.assertIsNone(preview["receipt"]["evidence_for_receipt_id"])

        response = await self.attach(source, target)
        self.assertEqual(response.status, 200, await response.text())
        receipt = api_contract.BudgetReceiptConfirmResult.model_validate(await response.json()).receipt
        self.assertEqual((receipt.evidence_for_receipt_id, receipt.version, receipt.status, receipt.payment_method),
                         (target, 2, "confirmed", "unknown"))
        self.assertFalse(receipt.linked)
        self.assertIsNone(receipt.import_expires_at)
        target_detail = (await self.detail(target))["receipt"]
        self.assertTrue(target_detail["linked"])
        self.assertEqual(target_detail["total_amount"], "36.42")
        self.assertEqual([row["receipt_id"] for row in target_detail["payment_evidence"]], [source])
        audit = next(row for row in self.rows(db.BudgetAnalyticsAudit) if row.subject_id == source)
        self.assertEqual(audit.action, "attach_evidence")
        self.assertNotIn("Fikcjusz", audit.after_json)
        for version in (1, 2):
            self.assertEqual((await self.attach(source, target, source_version=version)).status, 409)

    async def test_similar_amount_yields_to_evidence_target(self):
        source = self.source()
        target = self.target("synthetic-evidence-target")
        self.bank("nearly-matching-charge", "alice", amount="37.90", remittance_information=["Fikcjusz"])
        detail = await self.detail(source, version="0.75.0")
        self.assertEqual(detail["candidates"], [])
        self.assertEqual(detail["evidence_target"]["receipt_id"], target)

    async def test_fx_candidate_does_not_suppress_legacy_evidence_target(self):
        source = self.source()
        target = self.target("same-currency-evidence")
        fx_account, _ = self.bank("cross-currency", "alice", currency="EUR", amount="9.35",
                                  remittance_information=["Fikcjusz", "Original amount: 37.42 PLN"])

        before_evidence = await self.detail(source, version="0.68.0")
        self.assertEqual(before_evidence["candidates"], [])
        self.assertNotIn("evidence_target", before_evidence)
        legacy = await self.detail(source, version="0.69.0")
        self.assertEqual(legacy["candidates"], [])
        self.assertEqual(legacy["evidence_target"]["receipt_id"], target)
        current = await self.detail(source, version="0.70.0")
        candidate, = current["candidates"]
        self.assertEqual(candidate["fx"]["source"], "bank_remittance")
        self.assertNotIn("evidence_target", current)

        with self.sessions.begin() as session:
            session.get(db.BudgetTransaction, (fx_account, "cross-currency")).uncertain = True
        current = await self.detail(source, version="0.70.0")
        self.assertEqual(current, legacy)
        attached = await self.attach(source, target, version="0.69.0")
        self.assertEqual(attached.status, 200, await attached.text())

    async def test_gateway_and_platform_relations_from_payment_evidence(self):
        with (
            mock.patch.object(receipt_store, "GATEWAY_TOKENS", {"fauxgateway", "othergateway"}),
            mock.patch.object(receipt_store, "_EVIDENCE_PLATFORMS", (("test", "bazaar"),)),
        ):
            source = self.source(shop_name="FauxGateway")
            target = self.target("gateway", tx={"remittance_information": ["FauxGateway Fikcjusz"]})
            self.assertEqual((await self.detail(source))["evidence_target"]["receipt_id"], target)

            source = self.source(shop_name="Fikcjusz", receipt_date="2026-05-15")
            target = self.target("platform", shop_name="Test Bazaar", receipt_date="2026-05-15", tx={
                "amount": "38.42", "booking_date": "2026-05-15", "creditor": {"name": "Fikcjusz"},
            })
            self.assertEqual((await self.detail(source))["evidence_target"]["receipt_id"], target)

            source = self.source(shop_name="FauxGateway", receipt_date="2026-06-15")
            target = self.target("payee-hmac", receipt_date="2026-06-15", tx={
                "booking_date": "2026-06-15", "remittance_information": ["OtherGateway Fikcjusz"],
            })
            self.assertNotIn("evidence_target", await self.detail(source))
            self.add_payment_provenance(
                _payment_payee_key, digest(self._HMAC_SECRET, PAYMENT_PAYEE_DOMAIN, "fikcjusz"), source,
            )
            self.assertEqual((await self.detail(source))["evidence_target"]["receipt_id"], target)

    @mock.patch.object(receipt_store, "_EVIDENCE_ORDER_PLATFORM_LABELS", frozenset({"example-food"}))
    async def test_food_order_with_strong_reference_suggests_confirmed_gateway_receipt(self):
        source = self.source(shop_name="Example-Food.pl", document_kind="payment_confirmation")
        with self.sessions.begin() as session:
            session.add_all(db.BudgetReceiptLine(
                receipt_id=source, owner="alice", line_no=index, line_kind="item",
                raw_name=name, raw_name_key=name.casefold(), quantity="1",
                gross_line_total=amount, net_line_total=amount,
            ) for index, (name, amount) in enumerate((
                ("Kanapka", "28.42"), ("Opłata za usługę", "4.00"), ("Dostawa", "5.00"),
            ), start=1))
        target_name = "Synthetic Catering Holdings sp. z o.o."
        target = self.gateway_target(
            "food-gateway", payee_host="www.example-food.pl",
            shop_name=target_name, receipt_date="2026-04-13", tx={"booking_date": "2026-04-13"},
        )

        self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))
        order = digest(self._HMAC_SECRET, ORDER_REFERENCE_DOMAIN, "demo412")
        self.add_payment_provenance(_payment_order_key, order, source, target)
        # Older bare hashes cannot prove that the underlying reference meets the threshold.
        self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))

        with self.sessions.begin() as session:
            session.add(db.AppMeta(key=_payment_strong_order_key(target), value=order))
        self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))
        with self.sessions.begin() as session:
            session.add(db.AppMeta(key=_payment_strong_order_key(source), value=order))
        self.change(target, receipt_date="2026-04-12")
        preview = await self.detail(source, version="0.73.0")
        api_contract.BudgetReceiptDetailResult.model_validate(preview)
        self.assertEqual(preview["candidates"], [])
        self.assertEqual(preview["evidence_target"], {
            "receipt_id": target, "version": 1, "raw_shop_name": target_name, "receipt_date": "2026-04-12",
        })
        self.assertEqual(preview["receipt"]["status"], "imported")
        self.assertIsNone(preview["receipt"]["payment_method"])
        self.assertIsNone(preview["receipt"]["evidence_for_receipt_id"])

        peer = self.source(shop_name="Reed Cellar", document_kind="payment_confirmation",
                           receipt_date="2026-04-09",
                           forwarded_sender_domain="reed-cellar.example-food.pl")
        self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))
        self.assertEqual((await self.attach(source, target, version="0.73.0")).status, 409)

        self.change(peer, status="confirmed", payment_method="unknown", evidence_for_receipt_id=target)
        response = await self.attach(source, target, version="0.73.0")
        self.assertEqual(response.status, 200, await response.text())
        receipt = api_contract.BudgetReceiptConfirmResult.model_validate(await response.json()).receipt
        self.assertEqual(receipt.evidence_for_receipt_id, target)
        self.assertFalse(receipt.linked)

    @mock.patch.object(receipt_store, "_EVIDENCE_ORDER_PLATFORM_LABELS", frozenset({"example-food"}))
    async def test_food_platform_accepts_shared_payment_reference(self):
        source = self.source(shop_name="Example Food", document_kind="payment_confirmation")
        target = self.gateway_target("platform-blik", payee_host="example-food.pl", receipt_date="2026-04-13",
                                     tx={"booking_date": "2026-04-13"})
        reference = digest(self._HMAC_SECRET, GATEWAY_REF_DOMAIN, "6543210")
        self.change(target, blik_ref_hmac=reference)
        self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))

        self.change(source, blik_ref_hmac=reference)
        self.assertEqual((await self.detail(source, version="0.73.0"))["evidence_target"]["receipt_id"], target)

    @mock.patch.object(receipt_store, "_EVIDENCE_ORDER_PLATFORM_LABELS", frozenset({"example-food"}))
    async def test_food_platform_rejects_malformed_gateway_receipt_date(self):
        source = self.source(shop_name="Example Food", receipt_date="2026-04-02", document_kind="payment_confirmation")
        target = self.gateway_target("platform-bad-date", payee_host="example-food.pl", receipt_date="2026-04-00",
                                     tx={"booking_date": "2026-04-01"})
        self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))
        self.assertEqual((await self.attach(source, target, version="0.73.0")).status, 409)

    @mock.patch.object(receipt_store, "_EVIDENCE_ORDER_PLATFORM_LABELS", frozenset({"example-food"}))
    async def test_food_platform_requires_exact_total_and_unique_source(self):
        source = self.source(shop_name="Fern Room Bistro", document_kind="payment_confirmation",
                             forwarded_sender_domain="fern-room.example-food.pl")
        target = self.gateway_target(
            "platform-payee", payee_host="orders.example-food.pl", total_amount="37.41",
            receipt_date="2026-04-14", tx={"booking_date": "2026-04-14"},
        )
        self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))
        self.assertEqual((await self.attach(source, target, version="0.73.0")).status, 409)

        self.change(target, total_amount="37.42")
        preview = await self.detail(source, version="0.73.0")
        self.assertEqual(preview["candidates"], [])
        self.assertEqual(preview["evidence_target"]["receipt_id"], target)

        for overrides in (
            {"owner": "bob", "submitted_by": "bob"},
            {"receipt_date": "2026-04-20"},
            {"total_amount": "37.43"},
            {"forwarded_sender_domain": "weaver-house.example-market.pl"},
        ):
            self.source(shop_name="Weaver House", document_kind="payment_confirmation",
                        **({"forwarded_sender_domain": "weaver-house.example-food.pl"} | overrides))
        self.assertEqual((await self.detail(source, version="0.73.0"))["evidence_target"]["receipt_id"], target)

        peer = self.source(shop_name="Reed Cellar", document_kind="payment_confirmation", total_amount="37.42",
                           forwarded_sender_domain="reed-cellar.example-food.pl")
        for receipt_id in (source, peer):
            with self.subTest(receipt_id=receipt_id):
                preview = await self.detail(receipt_id, version="0.73.0")
                self.assertNotIn("evidence_target", preview)
                self.assertIsNone(preview["receipt"]["evidence_for_receipt_id"])
                self.assertEqual((await self.attach(receipt_id, target, version="0.73.0")).status, 409)

    async def test_gateway_payee_host_requires_receipt_and_bank_dates_within_three_days(self):
        source = self.source(shop_name="Quenvale", document_kind="payment_confirmation")
        self.gateway_target("old-gateway", payee_host="quenvale.pl", receipt_date="2026-04-11")
        self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))

        source = self.source(shop_name="Quenvale", document_kind="payment_confirmation", receipt_date="2026-06-15")
        self.gateway_target("late-debit", payee_host="quenvale.pl", receipt_date="2026-06-15",
                            tx={"booking_date": "2026-06-19"})
        self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))

        # A shared shop name alone still uses the original, narrower window.
        self.gateway_target("unrelated-payee", payee_host="mistberry.pl", shop_name="Quenvale",
                            receipt_date="2026-06-12", tx={"booking_date": "2026-06-12"})
        self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))

    async def test_ocr_clinic_name_matches_gateway_payee_host(self):
        source = self.source(shop_name="C1inic Quenvale sp. z o.o.", document_kind="payment_confirmation")
        target = self.gateway_target("clinic-gateway", payee_host="payments.quenvale.co.uk")

        preview = await self.detail(source, version="0.73.0")
        self.assertEqual(preview["candidates"], [])
        self.assertEqual(preview["evidence_target"]["receipt_id"], target)

    async def test_forwarded_sender_domain_matches_gateway_payee_host(self):
        source = self.source(
            shop_name="C1inic Quenva1e", document_kind="payment_confirmation",
            forwarded_sender_domain="appointments.quenvale.co.uk",
        )
        target = self.gateway_target("clinic-forward-gateway", payee_host="payments.quenvale.co.uk")

        preview = await self.detail(source, version="0.73.0")
        self.assertEqual(preview["evidence_target"]["receipt_id"], target)

    async def test_merchant_receipt_attaches_to_gateway_charge_with_documented_fee(self):
        source_fields = {"shop_name": "Quenvale", "document_kind": "receipt", "total_amount": "40.37"}
        source = self.source(**source_fields)
        bank_ref = "gateway-fee-charge"
        fee = "4.84"
        gross = "45.21"
        gateway_fields = {
            "gateway": "Example Gateway", "shop_name": "Example Gateway", "total_amount": gross,
            "fee_amount": fee, "tx": {"amount": gross},
        }
        target_fields = {
            "gateway": "Example Gateway", "gateway_status": "paid", "raw_shop_name": "Example Gateway",
            "total_amount": gross, "fee_amount": fee, "document_kind": "payment_confirmation",
            "payee_host": "quenvale.test",
        }
        target = self.target(bank_ref, **gateway_fields)
        self.change(target, **target_fields)

        for label, overrides in (
            ("missing fee", {"fee_amount": None}),
            ("invalid fee", {"fee_amount": "not-money"}),
            ("zero fee", {"fee_amount": "0"}),
            ("wrong fee", {"fee_amount": "4.85"}),
            ("different booked amount", {"total_amount": "45.22", "fee_amount": "4.85"}),
            ("merchant target", {"gateway": None, "gateway_status": None, "payee_host": None,
                                 "raw_shop_name": "Quenvale"}),
            ("gateway invoice", {"document_kind": "invoice"}),
            ("unrelated payee", {"payee_host": "mistberry.test"}),
        ):
            with self.subTest(case=label):
                self.change(target, **(target_fields | overrides))
                preview = await self.detail(source, version="0.73.0")
                self.assertEqual(preview["candidates"], [])
                self.assertNotIn("evidence_target", preview)
                self.assertEqual((await self.attach(source, target, version="0.73.0")).status, 409)

        self.change(target, **target_fields)
        preview = await self.detail(source, version="0.73.0")
        self.assertEqual(preview["candidates"], [])
        self.assertEqual(preview["evidence_target"]["receipt_id"], target)
        response = await self.attach(source, target, version="0.73.0")
        self.assertEqual(response.status, 200, await response.text())
        receipt = (await response.json())["receipt"]
        self.assertEqual((receipt["status"], receipt["evidence_for_receipt_id"]), ("confirmed", target))
        self.assertFalse(receipt["linked"])

        gateway = (await self.detail(target, version="0.73.0"))["receipt"]
        self.assertEqual(gateway["linked_account_id"], self.alice_id)
        self.assertEqual(gateway["linked_entry_ref"], receipt_store.entry_reference_digest(bank_ref))
        self.assertEqual((gateway["total_amount"], gateway["fee_amount"]), (gross, fee))
        self.assertEqual([row["receipt_id"] for row in gateway["payment_evidence"]], [source])

        other_target = self.target("second-gateway-fee-charge", **gateway_fields)
        self.change(other_target, **target_fields)
        other_source = self.source(**source_fields)
        preview = await self.detail(other_source, version="0.73.0")
        self.assertNotIn("evidence_target", preview)
        self.assertEqual((await self.attach(other_source, other_target, version="0.73.0")).status, 409)

    async def test_gateway_payee_host_requires_full_ordered_label_in_shop_name(self):
        source = self.source(shop_name="Example Catering", document_kind="payment_confirmation")
        target = self.gateway_target("whole-label", payee_host="example-food.pl")
        self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))
        self.assertEqual((await self.attach(source, target, version="0.73.0")).status, 409)

        self.change(source, raw_shop_name="Food Example")
        self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))

        self.change(source, raw_shop_name="Example Food sp. z o.o.")
        self.assertEqual((await self.detail(source, version="0.73.0"))["evidence_target"]["receipt_id"], target)

    async def test_big_platform_payee_labels_do_not_establish_relationship(self):
        source = self.source(document_kind="payment_confirmation")
        target = self.gateway_target("generic-payee", payee_host="google.com")
        for label in ("google", "apple", "amazon", "microsoft", "paypal", "stripe", "tpay", "autopay", "paynow",
                      "allegro", "blik", "revolut"):
            with self.subTest(label=label):
                self.change(source, raw_shop_name=label, forwarded_sender_domain=f"orders.{label}.com")
                self.change(target, payee_host=f"{label}.com")
                self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))
                self.assertEqual((await self.attach(source, target, version="0.73.0")).status, 409)

    async def test_unrelated_and_generic_gateway_payee_hosts_do_not_suggest(self):
        source = self.source(shop_name="Quenvale", document_kind="payment_confirmation")
        target = self.gateway_target("unrelated-gateway", payee_host="quenvale.mistberry.pl")
        self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))

        for host in (None, "co.uk", "quenvale..pl"):
            with self.subTest(host=host):
                self.change(target, payee_host=host)
                self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))

        self.change(source, raw_shop_name="Example-Food.pl")
        self.change(target, payee_host="www.example-market.pl")
        self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))

        for label in ("market", "payu", "przelewy24"):
            with self.subTest(label=label):
                self.change(source, raw_shop_name=f"{label}.pl", forwarded_sender_domain=f"orders.{label}.pl")
                self.change(target, payee_host=f"www.{label}.pl")
                self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))

    async def test_two_confirmed_gateway_payee_matches_are_ambiguous(self):
        source = self.source(shop_name="Example-Food.pl", document_kind="payment_confirmation")
        target = self.gateway_target("one-gateway", payee_host="example-food.pl")
        preview = await self.detail(source, version="0.73.0")
        self.assertEqual(preview["evidence_target"]["receipt_id"], target)

        self.gateway_target("another-gateway", payee_host="example-food.pl")
        preview = await self.detail(source, version="0.73.0")
        self.assertEqual(preview["candidates"], [])
        self.assertNotIn("evidence_target", preview)
        self.assertEqual((await self.attach(source, target, version="0.73.0")).status, 409)

    async def test_gateway_evidence_attach_rechecks_stale_payee_host(self):
        source = self.source(shop_name="Quenvale", document_kind="payment_confirmation")
        target = self.gateway_target("changed-gateway", payee_host="quenvale.pl")
        preview = await self.detail(source, version="0.73.0")
        self.assertEqual(preview["evidence_target"]["receipt_id"], target)

        self.change(target, payee_host="mistberry.pl")
        self.assertEqual((await self.attach(source, target, version="0.73.0")).status, 409)
        preview = await self.detail(source, version="0.73.0")
        self.assertNotIn("evidence_target", preview)
        self.assertIsNone(preview["receipt"]["evidence_for_receipt_id"])

    async def test_unlinked_gateway_confirmation_suggests_linked_merchant_sibling_and_forward_still_works(self):
        # Forward direction: unlinked merchant order suggests confirmed gateway confirmation at D+1.
        forward_source = self.source(shop_name="Quenvale", document_kind="payment_confirmation", receipt_date="2026-05-15")
        forward_target = self.gateway_target(
            "forward-gateway-d1", payee_host="www.quenvale.pl", receipt_date="2026-05-15",
            tx={"booking_date": "2026-05-16", "remittance_information": ["Płatność kartą"]},
        )
        forward_preview = await self.detail(forward_source, version="0.73.0")
        self.assertEqual(forward_preview["candidates"], [])
        self.assertEqual(forward_preview["evidence_target"]["receipt_id"], forward_target)

        # Reverse direction: unlinked gateway confirmation suggests confirmed merchant sibling at D+1.
        source = self.source(
            shop_name="PayU", document_kind="payment_confirmation", gateway="PayU",
            payee_host="www.quenvale.pl", receipt_date="2026-04-15", total_amount="37.4200",
        )
        account, payload = self.bank(
            "reverse-d1-card", "alice", amount="37.42", booking_date="2026-04-16",
            remittance_information=["Płatność kartą"],
        )
        sibling = self.source(
            shop_name="Quenvale", document_kind="invoice", receipt_date="2026-04-15", total_amount="37.4200",
        )
        # While the sibling invoice is still unlinked, it blocks exact debit theft and offers no evidence_target.
        before_link = await self.detail(source, version="0.73.0")
        self.assertEqual(before_link["candidates"], [])
        self.assertNotIn("evidence_target", before_link)

        self.change(
            sibling, status="confirmed", payment_method="card", import_expires_at=None,
            linked_account_id=account, linked_entry_ref="reverse-d1-card",
            linked_fingerprint=financial_fingerprint(payload), linked_evidence="{}",
        )
        preview = await self.detail(source, version="0.73.0")
        api_contract.BudgetReceiptDetailResult.model_validate(preview)
        self.assertEqual(preview["candidates"], [])
        self.assertEqual(preview["evidence_target"], {
            "receipt_id": sibling, "version": 1, "raw_shop_name": "Quenvale", "receipt_date": "2026-04-15",
        })

        attached = await self.attach(source, sibling, version="0.73.0")
        self.assertEqual(attached.status, 200, await attached.text())
        attached_receipt = api_contract.BudgetReceiptConfirmResult.model_validate(await attached.json()).receipt
        self.assertEqual((attached_receipt.evidence_for_receipt_id, attached_receipt.status), (sibling, "confirmed"))
        sibling_detail = (await self.detail(sibling, version="0.73.0"))["receipt"]
        self.assertEqual([item["receipt_id"] for item in sibling_detail["payment_evidence"]], [source])

        # Reverse direction also matches merchant siblings via forwarded_sender_domain.
        domain_source = self.source(
            shop_name="PayU", document_kind="payment_confirmation", gateway="PayU",
            payee_host="www.mistberry.pl", receipt_date="2026-07-15",
        )
        domain_target = self.target(
            "reverse-domain-d1", shop_name="Synth Legal Holdings", forwarded_sender_domain="orders.mistberry.pl",
            receipt_date="2026-07-15", tx={"booking_date": "2026-07-16", "remittance_information": ["Płatność kartą"]},
        )
        self.assertEqual((await self.detail(domain_source, version="0.73.0"))["evidence_target"]["receipt_id"],
                         domain_target)

    async def test_reverse_gateway_confirmation_window_and_d13_rejection(self):
        source = self.source(
            shop_name="PayU", document_kind="payment_confirmation", gateway="PayU",
            payee_host="www.quenvale.pl", receipt_date="2026-04-15",
        )
        # D+3 bank debit and D-3 merchant receipt match symmetrically via payee_host_window.
        within_window = self.target(
            "reverse-d3", shop_name="Quenvale", receipt_date="2026-04-12",
            tx={"booking_date": "2026-04-18", "remittance_information": ["Płatność kartą"]},
        )
        self.assertEqual((await self.detail(source, version="0.73.0"))["evidence_target"]["receipt_id"], within_window)

        # D+4 bank debit falls outside the ±3 payee_host window.
        distant_source = self.source(
            shop_name="PayU", document_kind="payment_confirmation", gateway="PayU",
            payee_host="www.quenvale.pl", receipt_date="2026-06-15",
        )
        self.target(
            "reverse-d4", shop_name="Quenvale", receipt_date="2026-06-15",
            tx={"booking_date": "2026-06-19", "remittance_information": ["Płatność kartą"]},
        )
        self.assertNotIn("evidence_target", await self.detail(distant_source, version="0.73.0"))

        # D+13 debit linked to a merchant invoice stays excluded (no candidates, no evidence_target).
        d13_source = self.source(
            shop_name="PayU", document_kind="payment_confirmation", gateway="PayU",
            payee_host="www.quenvale.pl", receipt_date="2026-08-01",
        )
        d13_target = self.target(
            "reverse-d13", shop_name="Quenvale", receipt_date="2026-08-01",
            tx={"booking_date": "2026-08-14", "remittance_information": ["Płatność kartą"]},
        )
        self.change(d13_target, document_kind="invoice", due_date="2026-08-15")
        d13_preview = await self.detail(d13_source, version="0.73.0")
        self.assertEqual(d13_preview["candidates"], [])
        self.assertNotIn("evidence_target", d13_preview)
        self.assertEqual((await self.attach(d13_source, d13_target, version="0.73.0")).status, 409)

        # Without payee_host on the gateway confirmation, a D+3 linked bank date stays outside the ±2 window.
        no_host_source = self.source(
            shop_name="Quenvale", document_kind="payment_confirmation", gateway="PayU",
            payee_host=None, receipt_date="2026-09-15",
        )
        self.target(
            "reverse-no-host-d3", shop_name="Quenvale", receipt_date="2026-09-18",
            tx={"booking_date": "2026-09-18", "remittance_information": ["Płatność kartą"]},
        )
        self.assertNotIn("evidence_target", await self.detail(no_host_source, version="0.73.0"))

        # Cases B & C: two unlinked D-6/D-7 debits or no debit produce neither candidates nor evidence_target.
        case_b_source = self.source(
            shop_name="PayU", document_kind="payment_confirmation", gateway="PayU",
            payee_host="www.quenvale.pl", receipt_date="2026-10-15",
        )
        for ref, day in (("d-6", "2026-10-09"), ("d-7", "2026-10-08")):
            self.bank(ref, "alice", booking_date=day)
        case_b_preview = await self.detail(case_b_source, version="0.73.0")
        self.assertEqual(case_b_preview["candidates"], [])
        self.assertNotIn("evidence_target", case_b_preview)

        case_c_source = self.source(
            shop_name="PayU", document_kind="payment_confirmation", gateway="PayU",
            payee_host="www.quenvale.pl", receipt_date="2026-11-15",
        )
        case_c_preview = await self.detail(case_c_source, version="0.73.0")
        self.assertEqual(case_c_preview["candidates"], [])
        self.assertNotIn("evidence_target", case_c_preview)

    async def test_hostless_gateway_confirmation_accepts_later_merchant_receipt_with_near_debit(self):
        def hostless_source(day):
            return self.source(
                shop_name="Quenvale", document_kind="payment_confirmation", gateway="PayU",
                payee_host=None, receipt_date=day,
            )

        # The merchant receipt trails by three days while the linked debit stays inside the legacy window.
        source = hostless_source("2026-05-15")
        target = self.target(
            "hostless-receipt-d3", shop_name="Quenvale", receipt_date="2026-05-18",
            tx={"transaction_date": "2026-05-15", "booking_date": "2026-05-16",
                "remittance_information": ["Płatność kartą"]},
        )
        self.assertEqual((await self.detail(source, version="0.73.0"))["evidence_target"]["receipt_id"], target)
        self.assertEqual((await self.attach(source, target, version="0.73.0")).status, 200)

        # A merchant receipt four days later stays outside the outer bound.
        distant_source = hostless_source("2026-06-15")
        distant_target = self.target(
            "hostless-receipt-d4", shop_name="Quenvale", receipt_date="2026-06-19",
            tx={"transaction_date": "2026-06-15", "booking_date": "2026-06-16",
                "remittance_information": ["Płatność kartą"]},
        )
        self.assertNotIn("evidence_target", await self.detail(distant_source, version="0.73.0"))
        self.assertEqual((await self.attach(distant_source, distant_target, version="0.73.0")).status, 409)

        # Another gateway confirmation is not a merchant receipt for the relaxed bound.
        gateway_source = hostless_source("2026-07-15")
        self.gateway_target(
            "hostless-gateway-d3", payee_host=None, shop_name="Quenvale", receipt_date="2026-07-18",
            tx={"transaction_date": "2026-07-15", "booking_date": "2026-07-15",
                "remittance_information": ["Płatność kartą"]},
        )
        self.assertNotIn("evidence_target", await self.detail(gateway_source, version="0.73.0"))

        def trailing_target(ref, day, receipt_day, **overrides):
            return self.target(
                ref, receipt_date=receipt_day, **({"shop_name": "Quenvale"} | overrides),
                tx={"transaction_date": day, "booking_date": day, "remittance_information": ["Płatność kartą"]},
            )

        # A sibling merchant sharing one token is not enough outside the legacy window.
        sibling_source = self.source(
            shop_name="Quenvale North", document_kind="payment_confirmation", gateway="PayU",
            payee_host=None, receipt_date="2025-01-15",
        )
        trailing_target("hostless-sibling-d3", "2025-01-15", "2025-01-18", shop_name="Quenvale South")
        self.assertNotIn("evidence_target", await self.detail(sibling_source, version="0.73.0"))

        # A provider-only confirmation name carries no merchant identity.
        provider_source = self.source(
            shop_name="PayU", document_kind="payment_confirmation", gateway="PayU",
            payee_host=None, receipt_date="2025-02-15",
        )
        trailing_target("hostless-provider-d3", "2025-02-15", "2025-02-18", shop_name="PayU")
        self.assertNotIn("evidence_target", await self.detail(provider_source, version="0.73.0"))

        # Conflicting strong order references reject an otherwise identical merchant (repeat order).
        repeat_source = hostless_source("2025-03-15")
        repeat_target = trailing_target("hostless-repeat-d3", "2025-03-15", "2025-03-18")
        for receipt_id, order in ((repeat_source, "order-a"), (repeat_target, "order-b")):
            self.add_strong_order(order, receipt_id)
        self.assertNotIn("evidence_target", await self.detail(repeat_source, version="0.73.0"))
        self.assertEqual((await self.attach(repeat_source, repeat_target, version="0.73.0")).status, 409)

        # Order numbers have no seller namespace: an equal one does not bridge different sellers.
        shared_source = hostless_source("2025-04-15")
        shared_target = trailing_target("hostless-shared-d3", "2025-04-15", "2025-04-18", shop_name="Synth Holdings")
        self.add_strong_order("A12345", shared_source, shared_target)
        self.assertNotIn("evidence_target", await self.detail(shared_source, version="0.73.0"))
        self.assertEqual((await self.attach(shared_source, shared_target, version="0.73.0")).status, 409)

        # A shared payment reference does not bridge a differently named merchant receipt either.
        blik_source = hostless_source("2025-07-15")
        blik_target = trailing_target("hostless-blik-d3", "2025-07-15", "2025-07-18", shop_name="Synth Holdings")
        for receipt_id in (blik_source, blik_target):
            self.change(receipt_id, blik_ref_hmac="b" * 64)
        self.assertNotIn("evidence_target", await self.detail(blik_source, version="0.73.0"))

        # Category words keep sibling sellers with one shared distinctive word apart.
        category_source = self.source(
            shop_name="Quenvale Bistro", document_kind="payment_confirmation", gateway="PayU",
            payee_host=None, receipt_date="2025-08-15",
        )
        trailing_target("hostless-category-d3", "2025-08-15", "2025-08-18", shop_name="Quenvale Pizzeria")
        self.assertNotIn("evidence_target", await self.detail(category_source, version="0.73.0"))

        # Conflicting tax identifiers reject an otherwise identical seller name.
        nip_source = hostless_source("2025-09-15")
        self.change(nip_source, raw_nip="0000000001")
        nip_target = trailing_target("hostless-nip-d3", "2025-09-15", "2025-09-18")
        self.change(nip_target, raw_nip="0000000002")
        self.assertNotIn("evidence_target", await self.detail(nip_source, version="0.73.0"))

        # A malformed stored target date is skipped instead of failing the request.
        malformed_source = hostless_source("2025-02-26")
        malformed_target = trailing_target("hostless-malformed", "2025-02-26", "2025-02-27")
        self.change(malformed_target, receipt_date="2025-02-29")
        self.assertNotIn("evidence_target", await self.detail(malformed_source, version="0.73.0"))
        self.assertEqual((await self.attach(malformed_source, malformed_target, version="0.73.0")).status, 409)

        # A competing open order with the same merchant and amount makes the trailing match ambiguous.
        competing_source = hostless_source("2025-05-15")
        trailing_target("hostless-competing-d3", "2025-05-15", "2025-05-18")
        self._add_receipt(shop_name="Quenvale", receipt_date="2025-05-16", total_amount="37.42",
                          forwarded_sender_domain=None)
        self.assertNotIn("evidence_target", await self.detail(competing_source, version="0.73.0"))

        # The symmetric -3 boundary is accepted with full identity.
        before_source = hostless_source("2025-06-15")
        before_target = trailing_target("hostless-before-d3", "2025-06-14", "2025-06-12")
        self.assertEqual((await self.detail(before_source, version="0.73.0"))["evidence_target"]["receipt_id"],
                         before_target)

        # An unlinked exact-amount debit inside the window still makes the match ambiguous.
        ambiguous_source = hostless_source("2026-08-15")
        ambiguous_target = self.target(
            "hostless-ambiguous-d3", shop_name="Quenvale", receipt_date="2026-08-18",
            tx={"transaction_date": "2026-08-15", "booking_date": "2026-08-15",
                "remittance_information": ["Płatność kartą"]},
        )
        self.bank("hostless-unlinked-d2", "alice", booking_date="2026-08-17",
                  remittance_information=["Płatność kartą"])
        self.assertNotIn("evidence_target", await self.detail(ambiguous_source, version="0.73.0"))
        self.assertEqual((await self.attach(ambiguous_source, ambiguous_target, version="0.73.0")).status, 409)

    @mock.patch.object(receipt_store, "_EVIDENCE_ORDER_PLATFORM_LABELS", frozenset({"example-food"}))
    async def test_reverse_food_platform_rejects_second_unlinked_same_amount_platform_payment(self):
        source = self.source(
            shop_name="PayU", document_kind="payment_confirmation", gateway="PayU",
            payee_host="www.example-food.pl", receipt_date="2026-04-15", total_amount="37.4200",
        )
        target = self.target(
            "reverse-platform-d1", shop_name="Fern Room Bistro", forwarded_sender_domain="fern-room.example-food.pl",
            receipt_date="2026-04-14", total_amount="37.42",
            tx={"booking_date": "2026-04-15", "remittance_information": ["Płatność kartą"]},
        )
        preview = await self.detail(source, version="0.73.0")
        self.assertEqual(preview["candidates"], [])
        self.assertEqual(preview["evidence_target"]["receipt_id"], target)

        # Non-competing unlinked gateway receipts do not block the reverse platform match.
        for overrides in (
            {"owner": "bob", "submitted_by": "bob"},
            {"receipt_date": "2026-04-20"},
            {"total_amount": "37.4300"},
            {"payee_host": "www.example-market.pl"},
            {"payee_host": None},
        ):
            self.source(
                shop_name="P24", document_kind="payment_confirmation", gateway="P24",
                **({"receipt_date": "2026-04-15", "payee_host": "orders.example-food.pl"} | overrides),
            )
        self.assertEqual((await self.detail(source, version="0.73.0"))["evidence_target"]["receipt_id"], target)

        # A second unlinked same-amount platform gateway payment makes the target ambiguous for both.
        peer_gateway = self.source(
            shop_name="P24", document_kind="payment_confirmation", gateway="P24",
            payee_host="orders.example-food.pl", receipt_date="2026-04-16", total_amount="37.4200",
        )
        for receipt_id in (source, peer_gateway):
            with self.subTest(receipt_id=receipt_id):
                ambiguous = await self.detail(receipt_id, version="0.73.0")
                self.assertEqual(ambiguous["candidates"], [])
                self.assertNotIn("evidence_target", ambiguous)
                self.assertEqual((await self.attach(receipt_id, target, version="0.73.0")).status, 409)

        # Clearing the competing gateway peer restores the match; an unlinked merchant platform peer blocks it again.
        self.change(peer_gateway, total_amount="38.4200")
        self.assertEqual((await self.detail(source, version="0.73.0"))["evidence_target"]["receipt_id"], target)
        self.source(
            shop_name="Reed Cellar", document_kind="payment_confirmation", receipt_date="2026-04-15",
            total_amount="37.4200", forwarded_sender_domain="reed-cellar.example-food.pl",
        )
        self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))
        self.assertEqual((await self.attach(source, target, version="0.73.0")).status, 409)

    @mock.patch.object(receipt_store, "_EVIDENCE_ORDER_PLATFORM_LABELS", frozenset({"example-food"}))
    async def test_platform_same_day_exact_total_rejects_conflicting_order_references(self):
        order_one = digest(self._HMAC_SECRET, ORDER_REFERENCE_DOMAIN, "DEMO-421111")
        order_two = digest(self._HMAC_SECRET, ORDER_REFERENCE_DOMAIN, "DEMO-422222")

        # Reverse direction: confirmation for DEMO-421111 must not attach to same-day receipt for DEMO-422222.
        source = self.source(
            shop_name="PayU", document_kind="payment_confirmation", gateway="PayU",
            payee_host="www.example-food.pl", receipt_date="2026-04-15", total_amount="37.4200",
        )
        target = self.target(
            "platform-conflict-rev", shop_name="Fern Room Bistro", forwarded_sender_domain="fern-room.example-food.pl",
            receipt_date="2026-04-15", total_amount="37.42",
            tx={"booking_date": "2026-04-15", "remittance_information": ["Płatność kartą"]},
        )
        self.add_payment_provenance(_payment_order_key, order_one, source)
        with self.sessions.begin() as session:
            session.add(db.AppMeta(key=_payment_strong_order_key(source), value=order_one))
        # When only one side carries an order reference, the same-day exact-total match still applies.
        self.assertEqual((await self.detail(source, version="0.73.0"))["evidence_target"]["receipt_id"], target)

        self.add_payment_provenance(_payment_order_key, order_two, target)
        # A differing legacy/weak order hash without strong provenance does not veto the match.
        self.assertEqual((await self.detail(source, version="0.73.0"))["evidence_target"]["receipt_id"], target)
        with self.sessions.begin() as session:
            session.add(db.AppMeta(key=_payment_strong_order_key(target), value=order_two))
        preview = await self.detail(source, version="0.73.0")
        self.assertEqual(preview["candidates"], [])
        self.assertNotIn("evidence_target", preview)
        self.assertEqual((await self.attach(source, target, version="0.73.0")).status, 409)

        with self.sessions.begin() as session:
            session.get(db.AppMeta, _payment_order_key(target)).value = order_one
            session.get(db.AppMeta, _payment_strong_order_key(target)).value = order_one
        self.assertEqual((await self.detail(source, version="0.73.0"))["evidence_target"]["receipt_id"], target)

        # Forward direction: same-day exact-total match also rejects differing strong order references.
        fwd_source = self.source(
            shop_name="Fern Room Bistro", document_kind="payment_confirmation",
            forwarded_sender_domain="fern-room.example-food.pl", receipt_date="2026-05-15", total_amount="37.4200",
        )
        fwd_target = self.gateway_target(
            "platform-conflict-fwd", payee_host="www.example-food.pl", receipt_date="2026-05-15",
            total_amount="37.42", tx={"booking_date": "2026-05-15", "remittance_information": ["Płatność kartą"]},
        )
        self.add_payment_provenance(_payment_order_key, order_one, fwd_source)
        self.add_payment_provenance(_payment_order_key, order_two, fwd_target)
        with self.sessions.begin() as session:
            session.add_all((
                db.AppMeta(key=_payment_strong_order_key(fwd_source), value=order_one),
                db.AppMeta(key=_payment_strong_order_key(fwd_target), value=order_two),
            ))
        self.assertNotIn("evidence_target", await self.detail(fwd_source, version="0.73.0"))
        self.assertEqual((await self.attach(fwd_source, fwd_target, version="0.73.0")).status, 409)

    @mock.patch.object(receipt_store, "_EVIDENCE_ORDER_PLATFORM_LABELS", frozenset({"example-food"}))
    async def test_food_platform_shared_blik_two_days_apart_allows_differing_weak_order_hashes(self):
        source = self.source(shop_name="Example Food", document_kind="payment_confirmation", receipt_date="2026-04-15")
        target = self.gateway_target(
            "platform-blik-weak-order", payee_host="example-food.pl", receipt_date="2026-04-13",
            tx={"booking_date": "2026-04-13"},
        )
        reference = digest(self._HMAC_SECRET, GATEWAY_REF_DOMAIN, "7654321")
        weak_one = digest(self._HMAC_SECRET, ORDER_REFERENCE_DOMAIN, "LEGACY-111")
        weak_two = digest(self._HMAC_SECRET, ORDER_REFERENCE_DOMAIN, "LEGACY-222")
        self.change(source, blik_ref_hmac=reference)
        self.change(target, blik_ref_hmac=reference)
        self.add_payment_provenance(_payment_order_key, weak_one, source)
        self.add_payment_provenance(_payment_order_key, weak_two, target)

        self.assertEqual((await self.detail(source, version="0.73.0"))["evidence_target"]["receipt_id"], target)

        with self.sessions.begin() as session:
            session.add(db.AppMeta(key=_payment_strong_order_key(source), value=weak_one))
        self.assertEqual((await self.detail(source, version="0.73.0"))["evidence_target"]["receipt_id"], target)

        with self.sessions.begin() as session:
            session.add(db.AppMeta(key=_payment_strong_order_key(target), value=weak_two))
        self.assertNotIn("evidence_target", await self.detail(source, version="0.73.0"))
        self.assertEqual((await self.attach(source, target, version="0.73.0")).status, 409)

    async def test_reverse_non_platform_host_rejects_second_unlinked_same_amount_confirmation(self):
        payu = self.source(
            shop_name="PayU", document_kind="payment_confirmation", gateway="PayU",
            payee_host="www.quenvale.pl", receipt_date="2026-04-15", total_amount="37.4200",
        )
        target = self.target(
            "reverse-quenvale-single", shop_name="Quenvale",
            receipt_date="2026-04-15", total_amount="37.42",
            tx={"booking_date": "2026-04-15", "remittance_information": ["Płatność kartą"]},
        )
        self.change(target, document_kind="invoice")
        self.assertEqual((await self.detail(payu, version="0.73.0"))["evidence_target"]["receipt_id"], target)

        # Non-competing unlinked confirmations do not reserve the host match.
        for overrides in (
            {"owner": "bob", "submitted_by": "bob"},
            {"receipt_date": "2026-04-19"},
            {"total_amount": "37.4300"},
            {"payee_host": "www.mistberry.pl"},
            {"payee_host": None},
        ):
            self.source(
                shop_name="P24", document_kind="payment_confirmation", gateway="P24",
                **({"receipt_date": "2026-04-15", "payee_host": "www.quenvale.pl"} | overrides),
            )
        self.assertEqual((await self.detail(payu, version="0.73.0"))["evidence_target"]["receipt_id"], target)

        # A second same-day confirmation naming quenvale.pl makes the target ambiguous for both.
        p24 = self.source(
            shop_name="P24", document_kind="payment_confirmation", gateway="P24",
            payee_host="www.quenvale.pl", receipt_date="2026-04-15", total_amount="37.4200",
        )
        for receipt_id in (payu, p24):
            with self.subTest(receipt_id=receipt_id):
                preview = await self.detail(receipt_id, version="0.73.0")
                self.assertEqual(preview["candidates"], [])
                self.assertNotIn("evidence_target", preview)
                self.assertEqual((await self.attach(receipt_id, target, version="0.73.0")).status, 409)

        # Clearing the P24 confirmation restores the match; an unlinked same-amount Quenvale invoice blocks it again.
        self.change(p24, total_amount="38.4200")
        self.assertEqual((await self.detail(payu, version="0.73.0"))["evidence_target"]["receipt_id"], target)
        self.source(
            shop_name="Quenvale", document_kind="invoice", receipt_date="2026-04-15", total_amount="37.4200",
        )
        self.assertNotIn("evidence_target", await self.detail(payu, version="0.73.0"))
        self.assertEqual((await self.attach(payu, target, version="0.73.0")).status, 409)

    async def test_reverse_gateway_confirmation_requires_exact_bank_debit_amount(self):
        source = self.source(
            shop_name="PayU", document_kind="payment_confirmation", gateway="PayU",
            payee_host="www.quenvale.pl", receipt_date="2026-04-15", total_amount="37.4200",
        )
        mismatched = self.target(
            "reverse-bank-52", shop_name="Quenvale", receipt_date="2026-04-15", total_amount="37.42",
            tx={"amount": "52.00", "booking_date": "2026-04-15", "remittance_information": ["Płatność kartą"]},
        )
        self.change(mismatched, document_kind="invoice")
        preview = await self.detail(source, version="0.73.0")
        self.assertEqual(preview["candidates"], [])
        self.assertNotIn("evidence_target", preview)
        self.assertEqual((await self.attach(source, mismatched, version="0.73.0")).status, 409)

        # Even if grouped on a 52.00 debit, a 37.42 gateway confirmation does not match the 52.00 debit.
        grouped_target = self._add_receipt(
            shop_name="Quenvale", receipt_date="2026-05-15", total_amount="37.42", forwarded_sender_domain=None,
        )
        grouped_other = self._add_receipt(
            shop_name="Mistberry", receipt_date="2026-05-15", total_amount="14.58", forwarded_sender_domain=None,
        )
        group_id = str(uuid4())
        account, payload = self.bank("reverse-group-52", "alice", amount="52.00", booking_date="2026-05-15")
        with self.sessions.begin() as session:
            session.add(db.BudgetReceiptLinkGroup(
                id=group_id, owner="alice", account_id=account, entry_reference="reverse-group-52",
                currency="PLN", tx_amount="52.00", credit_debit_indicator="DBIT", status="confirmed", version=1,
                linked_fingerprint=financial_fingerprint(payload), linked_evidence="{}",
                created_at=2_000_000.0, updated_at=2_000_000.0,
            ))
            session.flush()
            session.add_all(db.BudgetReceiptLinkMember(group_id=group_id, receipt_id=member, owner="alice")
                            for member in (grouped_target, grouped_other))
        grouped_source = self.source(
            shop_name="PayU", document_kind="payment_confirmation", gateway="PayU",
            payee_host="www.quenvale.pl", receipt_date="2026-05-15", total_amount="37.4200",
        )
        self.assertNotIn("evidence_target", await self.detail(grouped_source, version="0.73.0"))
        self.assertEqual((await self.attach(grouped_source, grouped_target, version="0.73.0")).status, 409)

        # Forward (#365) path stays unchanged: a 37.42 merchant receipt still matches a 37.42 gateway target on 52.00.
        fwd_source = self.source(shop_name="Quenvale", document_kind="invoice", receipt_date="2026-06-15")
        fwd_target = self.gateway_target(
            "forward-bank-52", payee_host="www.quenvale.pl", receipt_date="2026-06-15", total_amount="37.42",
            tx={"amount": "52.00", "booking_date": "2026-06-15", "remittance_information": ["Płatność kartą"]},
        )
        self.assertEqual((await self.detail(fwd_source, version="0.73.0"))["evidence_target"]["receipt_id"], fwd_target)

    @mock.patch.object(receipt_store, "_EVIDENCE_ORDER_PLATFORM_LABELS", frozenset({"example-food"}))
    async def test_reverse_gateway_confirmation_rejects_when_unlinked_exact_debit_is_in_window(self):
        source = self.source(
            shop_name="PayU", document_kind="payment_confirmation", gateway="PayU",
            payee_host="www.example-food.pl", receipt_date="2026-04-15", total_amount="37.4200",
        )
        target = self.target(
            "reverse-platform-linked-d0", shop_name="Fern Room Bistro",
            forwarded_sender_domain="fern-room.example-food.pl", receipt_date="2026-04-15", total_amount="37.42",
            tx={"booking_date": "2026-04-15", "remittance_information": ["Płatność kartą"]},
        )
        self.assertEqual((await self.detail(source, version="0.73.0"))["evidence_target"]["receipt_id"], target)

        # Non-matching or out-of-window unlinked transactions do not make the match ambiguous.
        for ref, owner, tx_overrides in (
            ("unlinked-diff-amount", "alice", {"amount": "37.43", "booking_date": "2026-04-18"}),
            ("unlinked-credit", "alice", {"credit_debit_indicator": "CRDT", "booking_date": "2026-04-18"}),
            ("unlinked-pending", "alice", {"status": "PDNG", "booking_date": "2026-04-18"}),
            ("unlinked-eur", "alice", {"currency": "EUR", "booking_date": "2026-04-18"}),
            ("unlinked-foreign-owner", "bob", {"booking_date": "2026-04-18"}),
            ("unlinked-d4", "alice", {"booking_date": "2026-04-19", "transaction_date": "2026-04-19"}),
        ):
            self.bank(ref, owner, **({"amount": "37.42", "remittance_information": ["Płatność kartą"]} | tx_overrides))
        self.assertEqual((await self.detail(source, version="0.73.0"))["evidence_target"]["receipt_id"], target)

        # An unlinked exact-amount debit at D+3 (inside +/-3 window, outside +/-2 candidate window) makes it ambiguous.
        account, payload = self.bank(
            "unlinked-exact-d3", "alice", amount="37.42", booking_date="2026-04-18",
            transaction_date="2026-04-18", remittance_information=["Płatność kartą"],
        )
        preview = await self.detail(source, version="0.73.0")
        self.assertEqual(preview["candidates"], [])
        self.assertNotIn("evidence_target", preview)
        self.assertEqual((await self.attach(source, target, version="0.73.0")).status, 409)

        # Linking that D+3 debit to an unrelated confirmed receipt resolves the ambiguity.
        unrelated = self._add_receipt(
            shop_name="Mistberry", receipt_date="2026-04-18", total_amount="37.42", forwarded_sender_domain=None,
        )
        self.change(
            unrelated, linked_account_id=account, linked_entry_ref="unlinked-exact-d3",
            linked_fingerprint=financial_fingerprint(payload), linked_evidence="{}",
        )
        self.assertEqual((await self.detail(source, version="0.73.0"))["evidence_target"]["receipt_id"], target)

        # Non-platform reverse host matches also reject when an unlinked exact-amount debit sits inside the window.
        np_source = self.source(
            shop_name="PayU", document_kind="payment_confirmation", gateway="PayU",
            payee_host="www.quenvale.pl", receipt_date="2026-06-15", total_amount="37.4200",
        )
        np_target = self.target(
            "reverse-np-linked-d0", shop_name="Quenvale", receipt_date="2026-06-15", total_amount="37.42",
            tx={"booking_date": "2026-06-15", "remittance_information": ["Płatność kartą"]},
        )
        self.assertEqual((await self.detail(np_source, version="0.73.0"))["evidence_target"]["receipt_id"], np_target)
        self.bank(
            "np-unlinked-d3", "alice", amount="37.42", booking_date="2026-06-18",
            transaction_date="2026-06-18", remittance_information=["Płatność kartą"],
        )
        np_preview = await self.detail(np_source, version="0.73.0")
        self.assertEqual(np_preview["candidates"], [])
        self.assertNotIn("evidence_target", np_preview)
        self.assertEqual((await self.attach(np_source, np_target, version="0.73.0")).status, 409)

        # Without payee_host on the confirmation, the reverse path checks the narrower +/-2 legacy window.
        legacy_source = self.source(
            shop_name="Quenvale", document_kind="payment_confirmation", gateway="PayU",
            payee_host=None, receipt_date="2026-08-15", total_amount="37.4200",
        )
        legacy_target = self.target(
            "reverse-legacy-linked-d0", shop_name="Quenvale", receipt_date="2026-08-15", total_amount="37.42",
            tx={"booking_date": "2026-08-15", "remittance_information": ["Płatność kartą"]},
        )
        self.bank(
            "legacy-unlinked-d3", "alice", amount="37.42", booking_date="2026-08-18",
            transaction_date="2026-08-18", remittance_information=["Płatność kartą"],
        )
        self.assertEqual((await self.detail(legacy_source, version="0.73.0"))["evidence_target"]["receipt_id"],
                         legacy_target)
        self.bank(
            "legacy-unlinked-d2", "alice", amount="37.42", booking_date="2026-08-17",
            transaction_date="2026-08-17", remittance_information=["Płatność kartą"],
        )
        self.assertNotIn("evidence_target", await self.detail(legacy_source, version="0.73.0"))
        self.assertEqual((await self.attach(legacy_source, legacy_target, version="0.73.0")).status, 409)

    async def test_no_bank_data_only_counts_valid_dates(self):
        source = self.source()
        self.bank("invalid-date", "alice", amount="1.00", booking_date="2026-02-30")
        preview = await self.detail(source)
        self.assertEqual(preview["candidates"], [])
        self.assertIs(preview["no_bank_data"], True)

        self.bank("covered-date", "alice", amount="1.00", booking_date=None, value_date="2026-04-15")
        preview = await self.detail(source)
        self.assertEqual(preview["candidates"], [])
        self.assertIs(preview["no_bank_data"], False)

    async def test_shared_order_reference_or_invoice_number(self):
        source = self.source(shop_name="Mistberry")
        target = self.target("order-hmac")
        order = digest(self._HMAC_SECRET, ORDER_REFERENCE_DOMAIN, "ORDER-DEMO-412")
        self.add_payment_provenance(_payment_order_key, order, source, target)
        self.assertEqual((await self.detail(source))["evidence_target"]["receipt_id"], target)

        target = self.target("invoice-number", receipt_date="2026-05-15", tx={"booking_date": "2026-05-15"})
        source = self.source(shop_name="Mistberry", receipt_date="2026-05-15", invoice_number="FV2026/11/001")
        self.assertNotIn("evidence_target", await self.detail(source))
        for invoice_number in ("fv2026/11/001", "abcde1"):
            with self.subTest(invoice_number=invoice_number):
                self.change(source, invoice_number=invoice_number.upper())
                self.change(target, invoice_number=invoice_number)
                self.assertEqual((await self.detail(source))["evidence_target"]["receipt_id"], target)
        response = await self.attach(source, target)
        self.assertEqual(response.status, 200, await response.text())

    async def test_weak_shared_invoice_number_cannot_suggest_or_attach(self):
        source = self.source(shop_name="Mistberry")
        target = self.target("weak-invoice-number")
        for invoice_number in ("1", "2026", "INVOICE"):
            with self.subTest(invoice_number=invoice_number):
                self.change(source, invoice_number=invoice_number)
                self.change(target, invoice_number=invoice_number)
                self.assertNotIn("evidence_target", await self.detail(source))
                self.assertEqual((await self.attach(source, target)).status, 409)

    async def test_ineligible_targets(self):
        source = self.source(shop_name="Fikcjusz sp. z o.o. PL Shop")
        for ref, receipt_options, bank_options in (
            ("generic-only", {"shop_name": "Mistberry sp. z o.o. PL Shop"}, {}),
            ("unconfirmed", {"status": "needs_review"}, {}),
            ("distant-receipt", {"receipt_date": "2026-04-12"}, {}),
            ("distant-bank-debit", {}, {"booking_date": "2026-04-18"}),
            ("different-currency", {}, {"currency": "EUR"}),
            ("different-amount", {"total_amount": "37.41"}, {"amount": "37.43"}),
            ("credit", {}, {"credit_debit_indicator": "CRDT"}),
        ):
            with self.subTest(ref=ref):
                target = self.target(ref, tx=bank_options, **receipt_options)
                self.assertNotIn("evidence_target", await self.detail(source))
                self.assertEqual((await self.attach(source, target)).status, 409)

        self.target("malformed-json")
        with self.sessions.begin() as session:
            tx = session.get(db.BudgetTransaction, (self.alice_id, "malformed-json"))
            # SQLite accepts duplicate JSON keys. Receipt matching rejects them.
            tx.payload_json = tx.payload_json[:-1] + ', "status": "BOOK"}'
        self.assertNotIn("evidence_target", await self.detail(source))
        self.target("missing-debit-amount")
        with self.sessions.begin() as session:
            tx = session.get(db.BudgetTransaction, (self.alice_id, "missing-debit-amount"))
            payload = json.loads(tx.payload_json)
            payload.pop("amount")
            tx.payload_json = json.dumps(payload)
        self.assertNotIn("evidence_target", await self.detail(source))

    async def test_evidence_can_attach_to_confirmed_group_member(self):
        source = self.source(payment_method="card")
        target = self._add_receipt(shop_name="Fikcjusz", receipt_date="2026-04-15", total_amount="37.42",
                                   forwarded_sender_domain=None)
        other = self._add_receipt(shop_name="Mistberry", receipt_date="2026-04-15", total_amount="18.23",
                                  forwarded_sender_domain=None)
        group_id = str(uuid4())
        account, payload = self.bank("group-debit", "alice", amount="55.65")
        with self.sessions.begin() as session:
            session.add(db.BudgetReceiptLinkGroup(
                id=group_id, owner="alice", account_id=account, entry_reference="group-debit",
                currency="PLN", tx_amount="55.65", credit_debit_indicator="DBIT", status="confirmed", version=1,
                linked_fingerprint=financial_fingerprint(payload), linked_evidence="{}",
                created_at=2_000_000.0, updated_at=2_000_000.0,
            ))
            session.flush()
            session.add_all(db.BudgetReceiptLinkMember(group_id=group_id, receipt_id=member, owner="alice")
                            for member in (target, other))
        self.assertEqual((await self.detail(source))["evidence_target"]["receipt_id"], target)
        response = await self.attach(source, target)
        self.assertEqual(response.status, 200, await response.text())
        detail = (await self.detail(target))["receipt"]
        self.assertEqual(detail["payment_evidence"][0]["receipt_id"], source)
        self.assertEqual(detail["link_group"]["member_count"], 2)

    async def test_ambiguity_and_rechecked_confirmation_and_link(self):
        source = self.source()
        target = self.target("first")
        self.assertEqual((await self.detail(source))["evidence_target"]["receipt_id"], target)
        other = self.target("second")
        self.assertNotIn("evidence_target", await self.detail(source))
        self.assertEqual((await self.attach(source, target)).status, 409)

        self.change(other, status="needs_review")
        self.assertEqual((await self.detail(source))["evidence_target"]["receipt_id"], target)
        self.change(target, status="needs_review")
        self.assertEqual((await self.attach(source, target)).status, 409)

        self.change(target, status="confirmed", version=2)
        self.assertEqual((await self.attach(source, target)).status, 409)
        self.change(target, linked_account_id=None, linked_entry_ref=None, linked_fingerprint=None, linked_evidence=None)
        self.assertEqual((await self.attach(source, target, target_version=2)).status, 409)
        self.assertIsNone((await self.detail(source))["receipt"]["evidence_for_receipt_id"])

    async def test_owner_isolation_and_write_privilege(self):
        source = self.source()
        target = self.target("foreign", owner="bob")
        self.assertNotIn("evidence_target", await self.detail(source))
        self.assertEqual((await self.attach(source, target)).status, 409)
        self.assertEqual((await self.attach(source, target, user="bob")).status, 409)

        local = self.target("only-owner")
        store_sql.activate_catalog_compat(path=self.path)
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
            session.add_all(db.PermissionGrant(username="operator", permission_id=permission, target_owner="alice")
                            for permission in (
                                "budget.receipts.add", "budget.receipts.view",
                                "budget.receipts.edit", "budget.receipts.match",
                            ))
        self.assertEqual((await self.detail(source))["evidence_target"]["receipt_id"], local)
        # #413: a delegate holding match and edit sees and attaches evidence on the owner's ledger.
        self.assertEqual((await self.detail(source, user="operator"))["evidence_target"]["receipt_id"], local)
        self.assertEqual((await self.attach(source, local, user="operator")).status, 200)
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter(
                db.PermissionGrant.username == "alice", db.PermissionGrant.permission_id == "budget.receipts.match",
            ).delete()
        self.assertEqual((await self.attach(source, local)).status, 403)

    async def test_device_evidence_requires_issued_and_live_owner_match_grant(self):
        source = self.source()
        target = self.target("device-grant")
        tokens = self.device_store()
        match = "budget.receipts.match"
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(
                username="alice", target_owner="alice", permission_id=match,
            ).delete()
        without_match = tokens.exchange("alice", "Device without match", generation=0)
        self.assertIn("budget.receipts.view", without_match["issued_permissions"])
        self.assertNotIn(match, without_match["issued_permissions"])
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="alice", target_owner="alice", permission_id=match))
        allowed = tokens.exchange("alice", "Device with match", generation=0)
        self.assertIn(match, allowed["issued_permissions"])
        version = api_contract.CONTRACT_VERSION
        preview = await self.detail(source, version=version, device_token_secret=allowed["token"])
        self.assertEqual(preview["evidence_target"]["receipt_id"], target)

        async def assert_denied(device):
            credentials = {"version": version, "device_token_secret": device["token"]}
            responses = (await self.detail_response(source, **credentials), await self.attach(source, target, **credentials))
            for response in responses:
                self.assertEqual(response.status, 403, await response.text())
                self.assertEqual(await response.json(), {"ok": False, "error": "budget_forbidden"})

        await assert_denied(without_match)
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(
                username="alice", target_owner="alice", permission_id=match,
            ).delete()
            session.add(db.PermissionGrant(username="alice", target_owner="bob", permission_id=match))
        await assert_denied(allowed)

    async def test_device_evidence_write_also_requires_receipt_edit_grant(self):
        source = self.source()
        target = self.target("device-no-edit")
        tokens = self.device_store()
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(
                username="alice", target_owner="alice", permission_id="budget.receipts.edit",
            ).delete()
        device = tokens.exchange("alice", "Device without edit", generation=0)
        self.assertIn("budget.receipts.match", device["issued_permissions"])
        self.assertNotIn("budget.receipts.edit", device["issued_permissions"])
        credentials = {"version": api_contract.CONTRACT_VERSION, "device_token_secret": device["token"]}
        self.assertNotIn("evidence_target", await self.detail(source, **credentials))
        response = await self.attach(source, target, **credentials)
        self.assertEqual(response.status, 403, await response.text())
        self.assertEqual(await response.json(), {"ok": False, "error": "budget_forbidden"})

    async def test_device_evidence_reuses_write_revalidation_and_audits_device(self):
        source = self.source()
        target = self.target("device-attach")
        device = self.device_store().exchange("alice", "Receipt evidence device", generation=0)
        secret = device["token"]

        for version in (None, "0.69.0", "0.71.0", "0.73.0"):
            with self.subTest(version=version):
                preview = await self.detail(source, version=version, device_token_secret=secret)
                self.assertNotIn("evidence_target", preview)
                response = await self.attach(source, target, version=version, device_token_secret=secret)
                self.assertEqual(response.status, 403, await response.text())

        credentials = {"version": api_contract.CONTRACT_VERSION, "device_token_secret": secret}
        suggestion = (await self.detail(source, **credentials))["evidence_target"]
        self.assertEqual(suggestion, {
            "receipt_id": target, "version": 1, "raw_shop_name": "Fikcjusz", "receipt_date": "2026-04-15",
        })
        self.change(target, version=2)
        response = await self.attach(source, target, **credentials)
        self.assertEqual(response.status, 409, await response.text())
        response = await self.attach(source, target, target_version=2, **credentials)
        self.assertEqual(response.status, 200, await response.text())
        receipt = api_contract.BudgetReceiptConfirmResult.model_validate(await response.json()).receipt
        self.assertEqual((receipt.evidence_for_receipt_id, receipt.status, receipt.version), (target, "confirmed", 2))

        audits = self.rows(db.BudgetAnalyticsAudit)
        audit, = (row for row in audits if row.action == "attach_evidence")
        device_audit, = (row for row in audits if row.action == "receipt_attach_evidence")
        self.assertEqual((audit.owner, audit.subject_type, audit.subject_id), ("alice", "receipt", source))
        self.assertEqual(json.loads(audit.after_json)["actor"], "alice")
        self.assertEqual(json.loads(audit.after_json)["token_id"], device["token_id"])
        self.assertEqual((device_audit.owner, device_audit.subject_type, device_audit.subject_id),
                         ("alice", "receipt_device_token", device["token_id"]))
        self.assertEqual(json.loads(device_audit.after_json),
                         {"actor": "alice", "device_name": None, "token_id": device["token_id"]})

    async def test_evidence_target_redacts_merchant_names_with_long_digit_runs(self):
        source = self.source()
        target = self.target("device-redaction", shop_name="Fikcjusz 012345678901")
        device = await self.pair_device("Evidence redaction test")

        for secret in (device["token"], None):
            preview = await self.detail(source, version=api_contract.CONTRACT_VERSION, device_token_secret=secret)
            self.assertEqual(preview["evidence_target"], {
                "receipt_id": target, "version": 1, "raw_shop_name": "[usunięto]", "receipt_date": "2026-04-15",
            })

    async def test_device_evidence_cannot_read_or_attach_foreign_receipts(self):
        source = self.source()
        foreign_source = self.source(owner="bob", submitted_by="bob", shop_name="Private Synthetic Receipt")
        foreign_target = self.target("foreign-device-target", owner="bob")
        device = self.device_store().exchange("alice", "Owner scoped device", generation=0)
        credentials = {"version": api_contract.CONTRACT_VERSION, "device_token_secret": device["token"]}

        self.assertNotIn("evidence_target", await self.detail(source, **credentials))
        for receipt_id in (foreign_source, foreign_target, str(uuid4())):
            response = await self.detail_response(receipt_id, **credentials)
            self.assertEqual(response.status, 404, await response.text())
            self.assertEqual(await response.json(), {"ok": False, "error": "budget_receipt_not_found"})

        local_target = self.target("local-device-target")
        response = await self.attach(foreign_source, local_target, **credentials)
        self.assertEqual(response.status, 404, await response.text())
        self.assertEqual(await response.json(), {"ok": False, "error": "budget_receipt_not_found"})
        for receipt_id in (foreign_target, str(uuid4())):
            response = await self.attach(source, receipt_id, **credentials)
            self.assertEqual(response.status, 409, await response.text())
            self.assertEqual(await response.json(), {"ok": False, "error": "budget_receipt_stale_source"})
        self.assertEqual((await self.detail(source, **credentials))["evidence_target"]["receipt_id"], local_target)
        self.assertTrue(all(row.evidence_for_receipt_id is None for row in self.rows(db.BudgetReceipt)))

    async def test_paired_device_evidence_shares_per_device_detail_and_search_quota(self):
        source = self.source()
        target = self.target("device-quota")
        first = await self.pair_device("Synthetic first device")
        second = await self.pair_device("Synthetic second device")
        credentials = {"version": api_contract.CONTRACT_VERSION, "device_token_secret": first["token"]}

        with mock.patch.object(device_token, "DETAIL_LIMIT", 2):
            self.assertEqual((await self.detail(source, **credentials))["evidence_target"]["receipt_id"], target)
            attached = await self.attach(source, target, **credentials)
            self.assertEqual(attached.status, 200, await attached.text())
            search = await self.client.post(
                device_token.TRANSACTION_SEARCH_PATH, json={"receipt_id": source, "wide": True, "amount_min": "0"},
                headers=self._receipt_headers(**credentials),
            )
            for response in (search, await self.detail_response(source, **credentials),
                             await self.attach(source, target, **credentials)):
                self.assertEqual(response.status, 429, await response.text())
                self.assertEqual(await response.json(), {"ok": False, "error": "device_token_rate_limited"})
                self.assertGreater(int(response.headers["Retry-After"]), 0)

            receipt = (await self.detail(source, version=credentials["version"], device_token_secret=second["token"]))["receipt"]
            self.assertEqual(receipt["evidence_for_receipt_id"], target)

    async def test_stale_attach_after_source_is_bank_linked(self):
        source = self.source()
        target = self.target("original-target")
        self.assertEqual((await self.detail(source))["evidence_target"]["receipt_id"], target)
        account, payload = self.bank("new-source-link", "alice")
        self.change(source, status="confirmed", payment_method="card", version=2, linked_account_id=account,
                    linked_entry_ref="new-source-link", linked_fingerprint=financial_fingerprint(payload),
                    linked_evidence="{}")
        self.assertEqual((await self.attach(source, target, source_version=2)).status, 409)
        actual = (await self.detail(source))["receipt"]
        self.assertIsNone(actual["evidence_for_receipt_id"])
        self.assertTrue(actual["linked"])

    async def test_free_bank_candidate_takes_precedence(self):
        source = self.source(payment_method="card")
        self.target("occupied")
        self.bank("free", "alice", remittance_information=["Fikcjusz Bistro"])
        preview = await self.detail(source)
        self.assertEqual(len(preview["candidates"]), 1)
        self.assertNotIn("evidence_target", preview)

    async def test_late_unreferenced_invoice_match_yields_to_evidence_suggestion(self):
        source = self.source(document_kind="invoice", due_date="2026-04-29", invoice_number="SYN-4821")
        self.bank("late-unreferenced-invoice", "alice", booking_date="2026-05-03",
                  transaction_date=None, value_date=None)
        preview = await self.detail(source)
        candidate, = preview["candidates"]
        self.assertEqual((candidate["match_strength"], candidate["date_distance"]), ("none", 18))

        target = self.target("linked-invoice-evidence")
        preview = await self.detail(source)
        self.assertEqual(preview["candidates"], [])
        self.assertEqual(preview["evidence_target"]["receipt_id"], target)
        self.assertFalse(preview["receipt"]["linked"])

    async def test_weak_round_up_yields_to_evidence_suggestion(self):
        source = self.source()
        self.bank(
            "weak-ceil", "alice", amount="38", booking_date="2026-04-18", transaction_date=None, value_date=None,
            remittance_information=["Card purchase Fikcyjny Targ"],
        )
        preview = await self.detail(source)
        self.assertEqual(
            [(item["match_rule"], item["match_strength"]) for item in preview["candidates"]],
            [("rounded_up", "weak")],
        )
        self.assertNotIn("evidence_target", preview)
        self.assertIs(preview["no_bank_data"], False)

        target = self.target(
            "evidence-debit", receipt_date="2026-04-14", total_amount="36.42",
            tx={"amount": "37.42", "booking_date": "2026-04-15", "transaction_date": "2026-04-15", "value_date": None},
        )
        preview = await self.detail(source)
        self.assertEqual(preview["candidates"], [])
        self.assertEqual(preview["evidence_target"]["receipt_id"], target)
        self.assertIs(preview["no_bank_data"], False)

        with self.sessions.begin() as session:
            row = session.get(db.BudgetTransaction, (self.alice_id, "weak-ceil"))
            payload = json.loads(row.payload_json)
            payload["remittance_information"] = ["Card purchase Fikcjusz Bistro"]
            row.payload_json = json.dumps(payload)
        preview = await self.detail(source)
        self.assertEqual(
            [(item["match_rule"], item["match_strength"]) for item in preview["candidates"]],
            [("rounded_up", "medium")],
        )
        self.assertNotIn("evidence_target", preview)
