"""Tests for hestia.api_contract — the public API contract.

Contract guarantees:
  1. The checked-in ``docs/api/openapi.json`` never drifts from the models (regenerate with
     ``python -m hestia.api_contract``).
  2. Each request DTO accepts/rejects exactly what the authoritative runtime validator does, so the
     generated client types can never lie about what the server will accept.
  3. Monthly-budget additions from 0.27.0 through 0.32.0 leave the preceding OpenAPI contract
     structurally intact. 0.33.0 is not strictly additive: it withdraws ``budget_forecast_config_conflict``.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from hestia import api_contract, mcp_admin_api
from hestia.automations import rule_vocab
from hestia.budget import device_token
from hestia.proxy import _discovery_entry, globals_snapshot
from hestia.state import State
from hestia.web import _summary, _validate_control_payload


def _wire(model, payload):
    """Validate the JSON-roundtripped payload — the ACTUAL wire shape the client sees (so e.g. a
    multi-gang's int endpoint keys become strings, matching the DTO)."""
    return model.model_validate(json.loads(json.dumps(payload)))


def _min_device() -> dict:
    """A minimal valid DeviceInfo: every always-present field null, no optional labels."""
    nulls = ("power", "confidence", "battery", "level", "switch", "door", "motion", "setpoint",
             "thermostat_on", "thermostat_last_cmd", "temperature", "power_w", "energy_kwh",
             "voltage_v", "endpoints", "last_seen")
    return {**{k: None for k in nulls}, "type": "light"}


def _dto_accepts(payload) -> bool:
    try:
        api_contract.CONTROL_ADAPTER.validate_python(payload)
        return True
    except ValueError:
        return False


class OpenApiArtifactTests(unittest.TestCase):
    def test_checked_in_openapi_matches_models(self):
        on_disk = json.loads(api_contract.OPENAPI_PATH.read_text(encoding="utf-8"))
        self.assertEqual(
            on_disk,
            api_contract.build_openapi(),
            "docs/api/openapi.json is stale — run `python -m hestia.api_contract`",
        )

    def test_openapi_preserves_0_76_0_and_earlier_snapshots(self):
        """Remove each additive surface before verifying earlier contract snapshots."""
        document = api_contract.build_openapi()
        schemas = document["components"]["schemas"]
        paths = document["paths"]
        self.assertEqual(document["info"]["version"], api_contract.CONTRACT_VERSION)
        # 0.143.0 (#769): 3-state channel_mode on switch-capable targets of GET/POST /api/assistant-devices.
        channels_label = api_contract.ASSISTANT_CHANNELS_VERSION_LABEL
        for model_name in ("AssistantDeviceRequest", "AssistantTarget"):
            self.assertNotIn("channel_mode", schemas[model_name]["required"])
            added = schemas[model_name]["properties"].pop("channel_mode")
            self.assertNotIn("default", added)
            self.assertIn(channels_label, added["description"])
            self.assertEqual(added["enum"], ["one", "two", "unknown"])
        paths["/api/assistant-devices"]["get"]["parameters"][0]["description"] = (
            f"From {api_contract.ASSISTANT_MULTI_CHANNEL_VERSION_LABEL}, adds multi_channel on "
            "switch-capable device targets. Earlier versions or an omitted header omit it."
        )
        paths["/api/assistant-devices"]["post"]["parameters"][0]["description"] = (
            f"From {api_contract.ASSISTANT_MULTI_CHANNEL_VERSION_LABEL}, allows setting or clearing "
            "multi_channel on a switch-capable device target."
        )
        document["info"]["version"] = api_contract.SAVINGS_RUNWAY_VERSION_LABEL
        # 0.142.0 (#772): for how many months the savings cover the recent spending.
        budget = schemas["BudgetAnalyticsMonthlyBudget"]
        self.assertNotIn("savings_runway", budget["required"])
        added = budget["properties"].pop("savings_runway")
        self.assertIn(api_contract.SAVINGS_RUNWAY_VERSION_LABEL, added["description"])
        self.assertNotIn("default", added)
        del schemas["BudgetAnalyticsSavingsRunway"]
        document["info"]["version"] = "0.141.0"
        canonical_0_141 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_141).hexdigest(),
                         "2747a1d58d1742dd971cc17fddd9cf98a8694ace1c387ee45ad9a1f69c1b68db")
        # 0.141.0 (#771): two liquidity scenarios for the aggregate, with unchanged holder rows.
        savings = schemas["BudgetAnalyticsMonthForecastSavings"]
        for field in ("at_pace", "in_budget", "lowest_on", "expected_income", "rent_cover", "everyday_in_budget",
                      "shortfall_is_minor"):
            self.assertNotIn(field, savings["required"])
            added = savings["properties"].pop(field)
            self.assertIn(api_contract.LIQUIDITY_VERSION_LABEL, added["description"])
            self.assertNotIn("default", added)
        for field in ("spare", "holders"):
            self.assertIn(api_contract.LIQUIDITY_VERSION_LABEL, savings["properties"][field]["description"])
        savings["properties"]["spare"]["description"] = (
            schemas["BudgetAnalyticsMonthForecastHolder"]["properties"]["spare"]["description"])
        savings["properties"]["holders"]["description"] = (
            "The same by holder, adding up to the total. Everyday spending is divided by whose accounts it "
            "left. Empty while no account has a holder.")
        document["info"]["version"] = "0.140.0"
        canonical_0_140 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_140).hexdigest(),
                         "345d5a79c36ccce177d668137d0e8233e29b3183eed8fec229993a860ccd4f51")
        # 0.140.0: what is left after the fixed payments, per day and per week.
        forecast = schemas["BudgetAnalyticsMonthForecast"]
        self.assertNotIn("allowance", forecast["required"])
        added = forecast["properties"].pop("allowance")
        self.assertIn(api_contract.ALLOWANCE_VERSION_LABEL, added["description"])
        self.assertNotIn("default", added)
        del schemas["BudgetAnalyticsMonthForecastAllowance"]
        # 0.139.0 (#760): what the everyday pace of the month-end forecast doesn't count in full.
        everyday = schemas["BudgetAnalyticsMonthForecastEveryday"]
        self.assertNotIn("left_out", everyday["required"])
        added = everyday["properties"].pop("left_out")
        self.assertIn(api_contract.LEFT_OUT_VERSION_LABEL, added["description"])
        self.assertNotIn("default", added)
        del schemas["BudgetAnalyticsMonthForecastLeftOut"], schemas["BudgetAnalyticsMonthForecastLeftOutItem"]
        spent = everyday["properties"]["spent"]  # Only the text changed: the pace caps large purchases.
        self.assertIn(", with large purchases and refunds counted up to a limit.", spent["description"])
        spent["description"] = spent["description"].replace(", with large purchases and refunds counted up to a limit", "")
        # 0.138.0 (#758): money on the way between own accounts.
        for name in ("BudgetAnalyticsMoney", "BudgetAnalyticsMoneyTotal", "BudgetAnalyticsMonthForecastSavings"):
            self.assertNotIn("in_transit", schemas[name]["required"])
            added = schemas[name]["properties"].pop("in_transit")
            self.assertIn(api_contract.IN_TRANSIT_VERSION_LABEL, added["description"])
            self.assertNotIn("default", added)
        del schemas["BudgetAnalyticsMoneyInTransit"]
        after_cards = schemas["BudgetAnalyticsMoneyTotal"]["properties"]["after_cards"]  # Only the text changed.
        self.assertIn("card_debt, plus money on the way to a current account.", after_cards["description"])
        after_cards["description"] = after_cards["description"].replace(", plus money on the way to a current account", "")
        # 0.137.0 (#747): whole-household presence automation trigger, condition, vocab lists, and alarm.view gating.
        household_label = api_contract.HOUSEHOLD_RULES_VERSION_LABEL
        del schemas["TriggerHousehold"], schemas["HouseholdCondition"]
        for rule_model in ("Rule", "RuleInput"):
            trig = schemas[rule_model]["properties"]["trigger"]
            self.assertEqual(trig["discriminator"]["mapping"].pop("household"), "#/components/schemas/TriggerHousehold")
            trig["oneOf"].remove({"$ref": "#/components/schemas/TriggerHousehold"})
            cond_any = schemas[rule_model]["properties"]["conditions"]["items"]["anyOf"]
            cond_any.remove({"$ref": "#/components/schemas/HouseholdCondition"})
        vocab_schema = schemas["RuleVocab"]
        for field in ("household_states", "household_trigger_states"):
            self.assertNotIn(field, vocab_schema["required"])
            added = vocab_schema["properties"].pop(field)
            self.assertNotIn("default", added)
            self.assertIn(household_label, added["description"])
        schemas["StatePredicate"]["description"] = "A condition with NO `type` key (the absence IS the discriminant vs time_window)."
        discovery_hdr, = paths["/api/discovery"]["get"]["parameters"]
        self.assertTrue(discovery_hdr["description"].endswith(api_contract._DISCOVERY_HOUSEHOLD_VOCAB_NOTE))
        discovery_hdr["description"] = discovery_hdr["description"].removesuffix(api_contract._DISCOVERY_HOUSEHOLD_VOCAB_NOTE)
        audit_get = paths["/api/audit"]["get"]
        self.assertTrue(audit_get["description"].endswith(api_contract._AUDIT_HOUSEHOLD_NOTE))
        audit_get["description"] = audit_get["description"].removesuffix(api_contract._AUDIT_HOUSEHOLD_NOTE)
        for path, method in (("/api/automations", "get"), ("/api/automations", "post"), ("/api/automations/delete", "post")):
            operation = paths[path][method]
            self.assertTrue(operation["description"].endswith(api_contract._HOUSEHOLD_RULES_NOTE))
            operation["description"] = operation["description"].removesuffix(api_contract._HOUSEHOLD_RULES_NOTE)
            if method == "post":
                self.assertIn(household_label, operation["responses"].pop("403")["description"])
        # 0.136.0 (#736): the device list marks ended tokens.
        device = schemas["BudgetReceiptDeviceToken"]
        self.assertNotIn("ended", device["required"])
        added = device["properties"].pop("ended")
        self.assertNotIn("default", added)
        self.assertIn(api_contract.DEVICE_ENDED_VERSION_LABEL, added["description"])
        listed, = paths["/api/budget/receipts/device-token/list"]["post"]["parameters"]
        self.assertTrue(listed["description"].endswith(api_contract._DEVICE_ENDED_NOTE))
        listed["description"] = listed["description"].removesuffix(api_contract._DEVICE_ENDED_NOTE)
        ends_at = schemas["AlarmPresenceDevice"]["properties"]["credential_ends_at"]  # Only the advice changed.
        self.assertIn("credential: sign in again, then unpair it", ends_at["description"])
        ends_at["description"] = ends_at["description"].replace("sign in again, then unpair", "unpair")
        document["info"]["version"] = "0.135.0"
        canonical_0_135 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_135).hexdigest(),
                         "0c43c8016b339abb2ac199e25ad7cfce482cde5d41e1ab0694c997091ef3ab8b")
        # 0.135.0 (#639): optional expected_settled precondition on POST /api/budget/analytics/month-settled.
        expected_label = api_contract.MONTH_SETTLED_EXPECTED_VERSION_LABEL
        settled_request = schemas["BudgetAnalyticsMonthSettledRequest"]
        self.assertNotIn("expected_settled", settled_request["required"])
        added = settled_request["properties"].pop("expected_settled")
        self.assertNotIn("default", added)
        self.assertIn(expected_label, added["description"])
        schemas.pop("BudgetAnalyticsMonthSettledExpected")
        settled_header = paths["/api/budget/analytics/month-settled"]["post"]["parameters"][0]
        settled_note = f" expected_settled, the settled mark that the person saw, requires {expected_label}."
        self.assertTrue(settled_header["description"].endswith(settled_note))
        settled_header["description"] = settled_header["description"].removesuffix(settled_note)
        # 0.134.0 (#715): explicit admin opt-in combining allow_devices with budget and receipt scopes.
        created = schemas["McpClientCreateRequest"]
        self.assertNotIn("allow_devices_with_budget", created["required"])
        added = created["properties"].pop("allow_devices_with_budget")
        self.assertNotIn("default", added)
        self.assertIn(api_contract.MCP_COMBINED_CLIENT_VERSION_LABEL, added["description"])
        for parameter in paths["/api/mcp-oauth/clients"]["post"]["parameters"]:
            parameter["description"] = parameter["description"].replace(api_contract._MCP_COMBINED_NOTE, "")
        # 0.133.0 (vesta#185): self-bound presence.report-only device-token exchange without a budget target.
        presence_only_label = api_contract.PRESENCE_ONLY_EXCHANGE_VERSION_LABEL
        self.assertNotIn("device_token_presence_only", schemas["AuthFeatures"]["required"])
        added = schemas["AuthFeatures"]["properties"].pop("device_token_presence_only")
        self.assertNotIn("default", added)
        self.assertIn(presence_only_label, added["description"])
        self.assertEqual(added["type"], "boolean")
        for path, method, note in (
            ("/api/auth/device-token", "post", api_contract._PRESENCE_ONLY_EXCHANGE_NOTE),
            ("/api/auth/features", "get", api_contract._PRESENCE_ONLY_EXCHANGE_FEATURE_NOTE),
        ):
            header = paths[path][method]["parameters"][0]
            self.assertTrue(header["description"].endswith(note))
            header["description"] = header["description"].removesuffix(note)
        # 0.132.0 (#597): persisted multi_channel flag on switch-capable targets of GET/POST /api/assistant-devices.
        multi_label = api_contract.ASSISTANT_MULTI_CHANNEL_VERSION_LABEL
        for model_name in ("AssistantDeviceRequest", "AssistantTarget"):
            self.assertNotIn("multi_channel", schemas[model_name]["required"])
            added = schemas[model_name]["properties"].pop("multi_channel")
            self.assertNotIn("default", added)
            self.assertIn(multi_label, added["description"])
            self.assertEqual(added["type"], "boolean")
        self.assertEqual(schemas["AssistantDeviceRequest"]["required"], ["target"])
        for operation in paths["/api/assistant-devices"].values():
            self.assertIn(multi_label, operation.pop("parameters")[0]["description"])
        paths["/api/assistant-devices"]["get"]["responses"].pop("400")
        # 0.131.0 (#565): date_assumed on BudgetReceiptDetail when parse-text filled in today's date.
        assumed_label = api_contract.RECEIPT_DATE_ASSUMED_VERSION_LABEL
        self.assertNotIn("date_assumed", schemas["BudgetReceiptDetail"]["required"])
        added = schemas["BudgetReceiptDetail"]["properties"].pop("date_assumed")
        self.assertNotIn("default", added)
        self.assertIn(assumed_label, added["description"])
        self.assertEqual(added["type"], "boolean")
        # 0.130.0 (#634): whether an account no longer exists at the bank.
        for name in ("BudgetAccount", "BudgetAccountChanged"):
            self.assertNotIn("closed", schemas[name]["required"])
            added = schemas[name]["properties"].pop("closed")
            self.assertIn(api_contract.ACCOUNT_CLOSED_VERSION_LABEL, added["description"])
            self.assertNotIn("default", added)
        # 0.129.0 (#552): rotating a live device token resets its 180-day hard limit.
        hard_label = api_contract.CREDENTIAL_RENEW_LIMIT_VERSION_LABEL
        self.assertNotIn("device_token_hard_ttl_renewal", schemas["AuthFeatures"]["required"])
        added = schemas["AuthFeatures"]["properties"].pop("device_token_hard_ttl_renewal")
        self.assertNotIn("default", added)
        self.assertIn(hard_label, added["description"])
        for path, method, note in (
            ("/api/auth/device-token", "post", api_contract._CREDENTIAL_RENEW_LIMIT_NOTE),
            ("/api/auth/features", "get", api_contract._CREDENTIAL_RENEW_LIMIT_FEATURE_NOTE),
        ):
            header = paths[path][method]["parameters"][0]
            self.assertTrue(header["description"].endswith(note))
            header["description"] = header["description"].removesuffix(note)
        # 0.128.0 (#555): members without system.manage_users read their own phones from GET /api/alarm/devices.
        self.assertEqual(paths[api_contract.ALARM_DEVICES_PATH]["get"]["x-required-role"], "operator")
        paths[api_contract.ALARM_DEVICES_PATH]["get"]["x-required-role"] = "admin"
        own_label = api_contract.ALARM_OWN_DEVICES_VERSION_LABEL
        self.assertNotIn("alarm_own_devices", schemas["MeCapabilities"]["required"])
        added = schemas["MeCapabilities"]["properties"].pop("alarm_own_devices")
        self.assertNotIn("default", added)
        self.assertIn(own_label, added["description"])
        cap_header = paths["/api/me/capabilities"]["get"]["parameters"][0]
        self.assertTrue(cap_header["description"].endswith(api_contract._ALARM_OWN_DEVICES_CAPABILITY_NOTE))
        cap_header["description"] = cap_header["description"].removesuffix(api_contract._ALARM_OWN_DEVICES_CAPABILITY_NOTE)
        dev_get = paths["/api/alarm/devices"]["get"]
        self.assertTrue(dev_get["description"].endswith(api_contract._ALARM_OWN_DEVICES_NOTE))
        dev_get["description"] = dev_get["description"].removesuffix(api_contract._ALARM_OWN_DEVICES_NOTE)
        self.assertEqual(
            dev_get["x-required-permission"],
            "alarm.control + system.manage_users or alarm.view or presence.report",
        )
        dev_get["x-required-permission"] = "alarm.control + system.manage_users"
        self.assertEqual(
            dev_get["responses"]["200"]["content"]["application/json"]["schema"],
            {"anyOf": [
                {"$ref": "#/components/schemas/AlarmDevicesPage"},
                {"$ref": "#/components/schemas/AlarmOwnDevicesPage"},
            ]},
        )
        dev_get["responses"]["200"]["content"]["application/json"]["schema"] = {
            "$ref": "#/components/schemas/AlarmDevicesPage",
        }
        del schemas["AlarmOwnPresenceDevice"], schemas["AlarmOwnDevicesPage"]
        self.assertIn("90 days", schemas["AlarmPresenceDevice"]["properties"]["credential_ends_at"]["description"])
        schemas["AlarmPresenceDevice"]["properties"]["credential_ends_at"]["description"] = (
            "Epoch seconds of the credential's hard limit, which neither use nor rotation extends. After it the "
            "device can report only with a new credential: unpair it and pair it again. "
            f"Omitted before {api_contract.ALARM_CREDENTIAL_VERSION_LABEL}."
        )
        # 0.127.0 (#578): the receipts of given bank entries.
        listing = schemas["BudgetReceiptListRequest"]
        self.assertNotIn("row_keys", listing.get("required", []))
        added = listing["properties"].pop("row_keys")
        self.assertNotIn("default", added)
        self.assertIn(api_contract.RECEIPTS_BY_ROW_KEYS_VERSION_LABEL, added["description"])
        # 0.126.0 (#643): retrying a lost renewal answer rotates the unused successor in place.
        retry_label = api_contract.PHONE_RENEWAL_RETRY_VERSION_LABEL
        self.assertIn(retry_label, schemas["AuthDeviceTokenRequest"]["properties"]["prior_token"]["description"])
        self.assertIn(retry_label, schemas["AuthDeviceTokenResult"]["properties"]["token_id"]["description"])
        self.assertNotIn("device_token_renewal_retry", schemas["AuthFeatures"]["required"])
        added = schemas["AuthFeatures"]["properties"].pop("device_token_renewal_retry")
        self.assertNotIn("default", added)
        self.assertIn(retry_label, added["description"])
        for path, method, note in (
            ("/api/auth/device-token", "post", api_contract._PHONE_RENEWAL_RETRY_NOTE),
            ("/api/auth/features", "get", api_contract._PHONE_RENEWAL_RETRY_FEATURE_NOTE),
        ):
            header = paths[path][method]["parameters"][0]
            self.assertTrue(header["description"].endswith(note))
            header["description"] = header["description"].removesuffix(note)
        # 0.125.0 (#597): the devices that assistants may control.
        added = paths.pop("/api/assistant-devices")
        self.assertEqual(set(added), {"get", "post"})
        for operation in added.values():
            self.assertIn(api_contract.ASSISTANT_DEVICES_VERSION_LABEL, operation["description"])
        created = schemas["McpClientCreateRequest"]
        self.assertNotIn("allow_devices", created["required"])
        added = created["properties"].pop("allow_devices")
        self.assertNotIn("default", added)
        self.assertIn(api_contract.ASSISTANT_DEVICES_VERSION_LABEL, added["description"])
        for parameter in paths["/api/mcp-oauth/clients"]["post"]["parameters"]:
            parameter["description"] = parameter["description"].replace(api_contract._MCP_DEVICES_NOTE, "")
        del schemas["AssistantDeviceRequest"], schemas["AssistantDevices"], schemas["AssistantTarget"]
        # 0.123.0 (#637): the version of an automation.
        label = api_contract.AUTOMATION_VERSION_VERSION_LABEL
        self.assertNotIn("version", schemas["Rule"]["required"])
        self.assertIn(label, schemas["Rule"]["properties"].pop("version")["description"])
        self.assertNotIn("expected_version", schemas["RuleInput"]["required"])
        self.assertIn(label, schemas["RuleInput"]["properties"].pop("expected_version")["description"])
        self.assertNotIn("version", schemas["AutomationSaved"]["required"])
        self.assertIn(label, schemas["AutomationSaved"]["properties"].pop("version")["description"])
        for operation in paths["/api/automations"].values():
            self.assertIn(label, operation.pop("parameters")[0]["description"])
        paths["/api/automations"]["get"]["responses"].pop("400")
        paths["/api/automations"]["post"]["responses"]["400"]["description"] = "invalid rule"
        deletion = paths["/api/automations/delete"]["post"]
        body = deletion["requestBody"]["content"]["application/json"]["schema"]
        self.assertEqual(body["required"], ["id"])
        self.assertIn(label, body["properties"].pop("expected_version")["description"])
        for operation in (paths["/api/automations"]["post"], deletion):
            self.assertIn("automation_version_conflict", operation["responses"].pop("409")["description"])
        # 0.121.0 (#620): the links between receipts and payments can't be checked.
        connections = schemas["BudgetConnections"]
        self.assertNotIn("receipt_link_check_failing", connections["required"])
        added = connections["properties"].pop("receipt_link_check_failing")
        self.assertIn(api_contract.RECEIPT_LINK_CHECK_VERSION_LABEL, added["description"])
        self.assertNotIn("default", added)
        # 0.119.0 (#563): the money flow of the accounts.
        added = paths.pop("/api/budget/analytics/money-flow")
        self.assertEqual(set(added), {"get"})
        self.assertIn(api_contract.MONEY_FLOW_VERSION_LABEL, added["get"]["description"])
        for name in ("", "Account", "Change", "Holder", "Line", "Total"):
            del schemas["BudgetAnalyticsMoneyFlow" + name]
        # 0.117.0 (#557): a member's own MCP connector clients.
        client = schemas["McpClient"]
        self.assertNotIn("owner", client["required"])
        added = client["properties"].pop("owner")
        self.assertIn(api_contract.MCP_MEMBERS_VERSION_LABEL, added["description"])
        self.assertNotIn("default", added)
        clients = paths["/api/mcp-oauth/clients"]
        header, = clients["get"].pop("parameters")
        self.assertEqual((header["name"], header["required"]), ("X-Hestia-Contract-Version", False))
        self.assertEqual(header["description"], api_contract._MCP_OWNER_NOTE.strip())
        header, = clients["post"]["parameters"]
        self.assertTrue(header["description"].endswith(api_contract._MCP_OWNER_NOTE))
        header["description"] = header["description"].removesuffix(api_contract._MCP_OWNER_NOTE)
        for status, code in (("409", "mcp_client_limit"), ("429", "mcp_client_rate")):
            self.assertIn(code, clients["post"]["responses"].pop(status)["description"])
        members, owner_only = api_contract._MCP_MEMBERS_NOTE, api_contract._MCP_OWNER_ONLY_NOTE
        for path, method, note in (("clients", "get", members),
                                   ("clients", "post", members + api_contract._MCP_MEMBER_CHOICE_NOTE),
                                   ("clients/revoke", "post", members), ("consent", "get", owner_only),
                                   ("consent/approve", "post", owner_only), ("consent/deny", "post", owner_only)):
            operation = paths["/api/mcp-oauth/" + path][method]
            self.assertEqual(operation["description"].count(note), 1)
            operation["description"] = operation["description"].replace(note, "")
            if path.startswith("clients"):
                self.assertEqual(operation["x-required-permission"], "system.manage_users or mcp.connect")
                operation["x-required-permission"] = "system.manage_users"
        # 0.114.0 (#568): what the bank calls a suggested transaction.
        candidate = schemas["BudgetReceiptCandidate"]
        for field in ("counterparty", "title"):
            self.assertNotIn(field, candidate["required"])
            added = candidate["properties"].pop(field)
            self.assertIn(api_contract.RECEIPT_CANDIDATE_TEXT_VERSION_LABEL, added["description"])
            self.assertNotIn("default", added)
        # 0.112.0 (#603): the optional opt-in to automations of a new MCP connector client.
        created = schemas["McpClientCreateRequest"]
        self.assertNotIn("allow_automations", created["required"])
        added = created["properties"].pop("allow_automations")
        self.assertNotIn("default", added)
        self.assertEqual(added["type"], "boolean")
        self.assertIn(api_contract.MCP_AUTOMATIONS_VERSION_LABEL, added["description"])
        header, = paths["/api/mcp-oauth/clients"]["post"]["parameters"]
        self.assertTrue(header["description"].endswith(api_contract._MCP_AUTOMATIONS_NOTE))
        header["description"] = header["description"].removesuffix(api_contract._MCP_AUTOMATIONS_NOTE)
        # 0.115.0 (#606): an ended or revoked prior_token. Only the feature flag is new, the rest are descriptions.
        self.assertIn(api_contract.PHONE_RENEWAL_VERSION_LABEL,
                      schemas["AuthDeviceTokenRequest"]["properties"]["prior_token"].pop("description"))
        self.assertIn("prior_token", schemas["AuthDeviceTokenResult"]["properties"]["token_id"].pop("description"))
        self.assertNotIn("device_token_renewal", schemas["AuthFeatures"]["required"])
        added = schemas["AuthFeatures"]["properties"].pop("device_token_renewal")
        self.assertNotIn("default", added)
        self.assertIn(api_contract.PHONE_RENEWAL_VERSION_LABEL, added["description"])
        for path, method, note in (("/api/auth/device-token", "post", api_contract._PHONE_RENEWAL_NOTE),
                                   ("/api/auth/features", "get", api_contract._PHONE_RENEWAL_FEATURE_NOTE)):
            header = paths[path][method]["parameters"][0]
            self.assertTrue(header["description"].endswith(note))
            header["description"] = header["description"].removesuffix(note)
        # 0.116.0 (#562): the month that an income counts towards.
        month = schemas["BudgetAnalyticsMonthlyBudget"]
        for name, field in (("MonthlyBudget", "income_suggestions"), ("Transaction", "counts_towards"),
                            ("Annotation", "budget_period"), ("AnnotationSaved", "budget_period"),
                            ("AnnotationRequest", "budget_period")):
            schema = schemas["BudgetAnalytics" + name]
            self.assertNotIn(field, schema["required"])
            added = schema["properties"].pop(field)
            self.assertIn(api_contract.INCOME_MONTH_VERSION_LABEL, added["description"])
            self.assertNotIn("default", added)
        del schemas["BudgetAnalyticsIncomeSuggestion"], schemas["BudgetAnalyticsCountsTowards"]
        for path in ("monthly-budget", "monthly-budget/charts"):
            operation = paths[f"/api/budget/analytics/{path}"]["get"]
            self.assertTrue(operation["description"].endswith(api_contract._INCOME_MONTH_NOTE))
            operation["description"] = operation["description"].removesuffix(api_contract._INCOME_MONTH_NOTE)
        for path, method, start in (("transactions", "get", " From "), ("transactions-by-keys", "post", " From "),
                                    ("annotation", "post", " budget_period, ")):
            # Both transaction reads share one header object.
            parameters = paths[f"/api/budget/analytics/{path}"][method]["parameters"]
            header = parameters[-1] = dict(parameters[-1])
            self.assertEqual((header["name"], header["required"]), ("X-Hestia-Contract-Version", False))
            header["description"], _, note = header["description"].rpartition(start)
            self.assertIn(api_contract.INCOME_MONTH_VERSION_LABEL, note)
        # 0.113.0 (#560): the result of an ended month, the savings transfers and the mark that a month is settled.
        for name in ("month_result", "savings_transfers"):
            self.assertNotIn(name, month["required"])
            added = month["properties"].pop(name)
            self.assertIn(api_contract.MONTH_RESULT_VERSION_LABEL, added["description"])
            self.assertNotIn("default", added)
        self.assertEqual(set(paths.pop("/api/budget/analytics/month-settled")), {"post"})
        for name in ("MonthResult", "MonthResultMove", "MonthSettled", "SavingsTransfers", "SavingsUnknown",
                     "MonthSettlement", "MonthSettledResult", "MonthSettledRequest"):
            del schemas["BudgetAnalytics" + name]
        for path in ("monthly-budget", "monthly-budget/charts"):
            operation = paths[f"/api/budget/analytics/{path}"]["get"]
            self.assertTrue(operation["description"].endswith(api_contract._MONTH_RESULT_NOTE))
            operation["description"] = operation["description"].removesuffix(api_contract._MONTH_RESULT_NOTE)
        header = paths["/api/budget/household/monthly-budget"]["get"]["parameters"].pop(1)
        self.assertEqual((header["name"], header["required"]), ("X-Hestia-Contract-Version", False))
        self.assertIn(api_contract.MONTH_RESULT_VERSION_LABEL, header["description"])
        # 0.111.0 (#561): the month-end forecast and the amount that can go to savings.
        self.assertNotIn("forecast", month["required"])
        added = month["properties"].pop("forecast")
        self.assertIn(api_contract.MONTH_FORECAST_VERSION_LABEL, added["description"])
        self.assertNotIn("default", added)
        for name in ("", "Unsettled", "Payment", "Fixed", "Everyday", "MonthEnd", "Day", "Holder", "Savings"):
            del schemas["BudgetAnalyticsMonthForecast" + name]
        for path in ("monthly-budget", "monthly-budget/charts"):
            operation = paths[f"/api/budget/analytics/{path}"]["get"]
            self.assertTrue(operation["description"].endswith(api_contract._MONTH_FORECAST_NOTE))
            operation["description"] = operation["description"].removesuffix(api_contract._MONTH_FORECAST_NOTE)
        # 0.110.0 (#563): whose account it is.
        self.assertEqual(set(paths.pop("/api/budget/account-holder")), {"post"})
        for name, field in (("BudgetAccount", "holder"), ("BudgetAccountChanged", "holder"),
                            ("BudgetAnalyticsMoneyAccount", "holder"),
                            ("BudgetAnalyticsMoney", "holders")):
            self.assertNotIn(field, schemas[name]["required"])
            added = schemas[name]["properties"].pop(field)
            self.assertIn(api_contract.ACCOUNT_HOLDER_VERSION_LABEL, added["description"])
            self.assertNotIn("default", added)
        for name in ("BudgetAccountHolder", "BudgetAccountHolderValue", "BudgetAccountHolderRequest",
                     "BudgetAnalyticsMoneyHolder"):
            del schemas[name]
        # 0.109.0 (#559): the money on the selected accounts.
        added = paths.pop("/api/budget/analytics/money")
        self.assertEqual(set(added), {"get"})
        self.assertIn(api_contract.MONEY_VERSION_LABEL, added["get"]["description"])
        for name in ("", "Account", "Income", "Total"):
            del schemas["BudgetAnalyticsMoney" + name]
        # Receipt drafts are kept for 14 days, with higher limits than the 20 named before (#565).
        parse_limit = paths["/api/budget/receipts/parse-text"]["post"]["responses"]["413"]
        self.assertIn("a limit of active drafts is reached", parse_limit["description"])
        parse_limit["description"] = parse_limit["description"].replace(
            "a limit of active drafts is reached", "the owner already has 20 active drafts")
        # 0.108.0 (#574): optional klima.aliases on GET /api/inactive-devices.
        inactive_klima = schemas["InactiveKlima"]
        self.assertNotIn("aliases", inactive_klima["required"])
        aliases_field = inactive_klima["properties"].pop("aliases")
        self.assertIn(api_contract.INACTIVE_KLIMA_ALIASES_VERSION_LABEL, aliases_field["description"])
        self.assertNotIn("default", aliases_field)
        inactive_get = paths["/api/inactive-devices"]["get"]
        self.assertTrue(inactive_get["description"].endswith(api_contract._INACTIVE_ALIASES_NOTE))
        header, = inactive_get["parameters"]
        self.assertEqual((header["name"], header["required"]), ("X-Hestia-Contract-Version", False))
        self.assertIn("400", inactive_get["responses"])
        # 0.107.0 (#541): when a presence device's credential ends.
        device = schemas["AlarmPresenceDevice"]
        for name in ("credential_ends_at", "credential_ending"):
            self.assertNotIn(name, device["required"])
            field = device["properties"].pop(name)
            self.assertIn(api_contract.ALARM_CREDENTIAL_VERSION_LABEL, field["description"])
            self.assertNotIn("default", field)
        audit = paths["/api/audit"]["get"]
        self.assertTrue(audit["description"].endswith(api_contract._AUDIT_CREDENTIAL_NOTE))
        audit["description"] = audit["description"].removesuffix(api_contract._AUDIT_CREDENTIAL_NOTE)
        # 0.106.0 (#543): when each person was home or away, for those who accepted it.
        for path, methods in ((api_contract.PRESENCE_HISTORY_PATH, {"get"}),
                              (api_contract.PRESENCE_HISTORY_CONSENT_PATH, {"put", "delete"})):
            added = paths.pop(path)
            self.assertEqual(set(added), methods)
            for operation in added.values():
                self.assertIn(api_contract.PRESENCE_HISTORY_VERSION_LABEL, operation["description"])
                header = operation["parameters"][0]
                self.assertEqual((header["name"], header["required"]), ("X-Hestia-Contract-Version", True))
        for name in ("AlarmPresenceSpan", "AlarmPresenceHistoryPerson", "AlarmPresenceHistory",
                     "AlarmPresenceHistoryConsent"):
            del schemas[name]
        # 0.105.0 (#539): inactive devices have their own path; discovery keeps its shape.
        self.assertEqual(set(paths.pop("/api/inactive-devices")), {"get", "post"})
        invalid = paths["/api/alarm/settings"]["put"]["responses"]["400"]
        self.assertIn("alarm_sensor_inactive", invalid["description"])
        invalid["description"] = "invalid settings"
        del schemas["InactiveRequest"], schemas["InactiveKlima"], schemas["InactiveDevices"]
        # 0.104.0 (#525): members whom Auto doesn't count, and leaving one out.
        leave_out = paths.pop(api_contract.ALARM_MEMBERS_LEAVE_OUT_PATH)["post"]
        self.assertIn(api_contract.ALARM_MEMBERS_VERSION_LABEL, leave_out["description"])
        header, = leave_out["parameters"]
        self.assertEqual((header["name"], header["required"]), ("X-Hestia-Contract-Version", True))
        self.assertEqual(set(leave_out["responses"]), {"200", "400", "401", "403", "404", "409", "429", "503"})
        status = schemas["AlarmStatus"]
        self.assertNotIn("uncounted_members", status["required"])
        uncounted = status["properties"].pop("uncounted_members")
        self.assertIn(api_contract.ALARM_MEMBERS_VERSION_LABEL, uncounted["description"])
        self.assertNotIn("default", uncounted)
        reason = status["properties"]["auto_idle_reason"]
        self.assertEqual(reason["anyOf"][0]["enum"].pop(), "member_not_counted")
        reason["description"] = (
            "Why Auto mode cannot arm: no enrolled device can report presence (no_device), every device that could has "
            "been silent too long (silent_devices), or the location of at least one member is unknown "
            "(location_unknown). Null in another mode and while the household is empty or occupied. Treat an unknown "
            "value as a generic reason. Omitted before 0.96.0.")
        for name in ("AlarmUncountedMember", "AlarmMemberLeaveOutRequest", "AlarmMemberLeaveOutResult"):
            del schemas[name]
        for path, note in (("/api/alarm/status", api_contract._ALARM_MEMBERS_NOTE),
                           ("/api/audit", api_contract._AUDIT_MEMBERS_NOTE)):
            self.assertIn(note, paths[path]["get"]["description"])
            paths[path]["get"]["description"] = paths[path]["get"]["description"].removesuffix(note)
        # 0.103.0 (#489): acknowledge fired events through a seen event.
        ack_all = paths.pop("/api/alarm/events/ack-all")["post"]
        self.assertIn(api_contract.ALARM_ACK_ALL_VERSION_LABEL, ack_all["description"])
        header, = ack_all["parameters"]
        self.assertEqual((header["name"], header["required"]), ("X-Hestia-Contract-Version", True))
        self.assertEqual(set(ack_all["responses"]), {"200", "400", "401", "403", "404", "409", "429", "503"})
        record = schemas["AlarmEventRecord"]
        self.assertNotIn("fire_at", record["required"])
        fire_at = record["properties"].pop("fire_at")
        self.assertIn(api_contract.ALARM_ACK_ALL_VERSION_LABEL, fire_at["description"])
        self.assertNotIn("default", fire_at)
        del schemas["AlarmAckAllRequest"], schemas["AlarmAckAllResult"]
        document["info"]["version"] = "0.102.0"
        # Restore the historical descriptions before comparing the pinned snapshots.
        description, ingress_errors = document["info"]["description"].rsplit("\n\n", 1)
        self.assertIn("returns 503 and keeps the login", ingress_errors)
        document["info"]["description"] = description
        for operation in paths[api_contract.ALARM_PUSH_PATH].values():
            unavailable = operation["responses"]["503"]
            self.assertEqual(unavailable["description"], "push registration or credential check unavailable")
            unavailable["description"] = "push registration unavailable"
        # Household alarm access changes operation metadata without changing the wire schemas.
        old_settings = "Requires the admin role. Manager-only. Available from 0.90.0." + api_contract._ALARM_SILENT_NOTE
        old_push = (
            "Requires a manager session with alarm.view or a presence-scoped hdt1 token "
            "whose binding ID matches device_install_id. Available from 0.91.0."
        )
        for path, method, description in (
            ("/api/alarm/devices", "get",
             "Manager session with alarm.control (and account administration) required; device tokens and delegates "
             "are refused. Includes silent enrollments. Available from 0.94.0."),
            ("/api/alarm/devices/unenroll", "post",
             "Manager session with alarm.control required; a cookie session also needs a same-origin Origin header. "
             "Withdraws presence.report from the device credential (a presence-only credential is revoked), so the "
             "device rejoins only through a fresh opt-in. Audited as alarm_device_unenrolled. The household and "
             "effective arming are re-evaluated. Available from 0.94.0."),
            ("/api/alarm/events", "get", "Requires alarm.view. Available from 0.90.0."),
            ("/api/alarm/events/ack", "post", "Requires alarm.control. Available from 0.90.0."),
            ("/api/alarm/mode", "put", "Requires alarm.control. Available from 0.90.0."),
            ("/api/alarm/push-token", "post", old_push),
            ("/api/alarm/push-token", "delete", old_push),
            ("/api/alarm/settings", "get", old_settings),
            ("/api/alarm/settings", "put", old_settings),
            ("/api/audit", "get", "Requires the viewer role." + api_contract._AUDIT_IDLE_NOTE),
            ("/api/events", "get",
             "Requires the viewer role. An unbounded text/event-stream; each `data:` frame is one LiveEvent. "
             "`:`-comment keepalives carry no data. Browser/native clients auto-reconnect "
             "(the stream closes on a max-lifetime deadline)."),
        ):
            paths[path][method]["description"] = description
        paths["/api/events"]["get"]["x-required-permission"] = "ioc.view"
        for path, method in (("/api/alarm/devices", "get"), ("/api/alarm/devices/unenroll", "post"),
                             ("/api/alarm/settings", "put")):
            paths[path][method]["x-required-permission"] = "alarm.control"
        canonical_0_102 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_102).hexdigest(),
                         "190e082b2fa9b0f5a18393000a6a4cd7121e3841b5aff0971d3170bc6a5518fb")
        # 0.102.0 (#485): an id for each alarm push registration.
        for name in ("AlarmPushUnregisterRequest", "AlarmApnsRegistration", "AlarmFcmRegistration"):
            self.assertNotIn("registration_id", schemas[name]["required"])
            added = schemas[name]["properties"].pop("registration_id")
            self.assertNotIn("default", added)
            self.assertIn(api_contract.PUSH_REGISTRATION_VERSION_LABEL, added["description"])
        document["info"]["version"] = "0.101.0"
        # 0.101.0 (#483): a phone gives up only its own presence reporting.
        self.assertIn(api_contract.PRESENCE_WITHDRAW_VERSION_LABEL,
                      paths["/api/alarm/presence"].pop("delete")["description"])
        del schemas["AlarmPresenceWithdrawal"]
        document["info"]["version"] = "0.100.0"
        # 0.100.0 (#476 lifted): several reporting phones per person again.
        opt_in = schemas["AuthDeviceTokenRequest"]["properties"]["presence_opt_in"]
        several = " A person may have several reporting devices; they are away as soon as one of them reports away."
        self.assertTrue(opt_in["description"].endswith(several))
        opt_in["description"] = opt_in["description"].removesuffix(several) + (
            " A device that gains presence.report this way replaces the person's other reporting devices: they "
            "lose presence.report, and one left with no other permission is revoked.")
        header, = paths["/api/alarm/presence"]["post"]["parameters"]
        lifted = (f" From {api_contract.SEVERAL_REPORTERS_VERSION_LABEL} no device is replaced any more.")
        self.assertTrue(header["description"].endswith(lifted))
        header["description"] = header["description"].removesuffix(lifted).replace(" under 0.99.0", "")
        document["info"]["version"] = "0.99.0"
        # 0.99.0 (#476): one reporting phone per person, and the negotiated refusal of a replaced one.
        presence = paths["/api/alarm/presence"]["post"]
        header, = presence.pop("parameters")
        self.assertEqual((header["name"], header["required"]), ("X-Hestia-Contract-Version", False))
        self.assertIn(api_contract.PRESENCE_REPLACED_VERSION_LABEL, header["description"])
        self.assertIn("alarm_presence_replaced", presence["responses"].pop("403")["description"])
        opt_in = schemas["AuthDeviceTokenRequest"]["properties"]["presence_opt_in"]
        replaced = " A device that gains presence.report this way replaces the person's other reporting devices"
        self.assertIn(replaced, opt_in["description"])
        opt_in["description"] = opt_in["description"].partition(replaced)[0]
        document["info"]["version"] = "0.98.0"
        canonical_0_98 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_98).hexdigest(),
                         "3689d5f7d1cb6be3b01b69811e4e77c366614a41266f384c9c7e06075b42420d")
        # 0.98.0 (#372): the linked credit in the payslip list.
        summary = schemas["BudgetPayslipSummary"]
        self.assertNotIn("linked_transaction", summary["required"])
        added = summary["properties"].pop("linked_transaction")
        self.assertNotIn("default", added)
        self.assertIn(api_contract.PAYSLIP_LIST_LINK_VERSION_LABEL, added["description"])
        del schemas["BudgetPayslipListLink"]
        header, = paths["/api/budget/payslips/list"]["post"].pop("parameters")
        self.assertEqual((header["name"], header["required"]), ("X-Hestia-Contract-Version", False))
        document["info"]["version"] = "0.97.0"
        canonical_0_97 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_97).hexdigest(),
                         "2fb8488206c99012c7c000c0b17acc8955b48ed654ec4ea617bf4e0d3c4a3639")
        # 0.97.0 (#468): the optional write opt-in of a new MCP connector client.
        created = schemas["McpClientCreateRequest"]
        self.assertNotIn("allow_receipts", created["required"])
        opt_in = created["properties"].pop("allow_receipts")
        self.assertNotIn("default", opt_in)
        self.assertEqual(opt_in["type"], "boolean")
        self.assertIn("0.97.0", opt_in["description"])
        header, = paths["/api/mcp-oauth/clients"]["post"].pop("parameters")
        self.assertEqual((header["name"], header["required"]), ("X-Hestia-Contract-Version", False))
        document["info"]["version"] = "0.96.0"
        canonical_0_96 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_96).hexdigest(),
                         "06fc1d3c335d23ea21ed34a2c3f1b359e88ffa15113d99ec899ad341c60b3271")
        # 0.96.0: why Auto mode is idle, and a revoke that keeps another member's presence.
        for name, field in (("AlarmStatus", "auto_idle_reason"),
                            ("BudgetReceiptDeviceRevokeResult", "presence_kept")):
            self.assertNotIn(field, schemas[name]["required"])
            added = schemas[name]["properties"].pop(field)
            self.assertNotIn("default", added)
            self.assertIn(api_contract.ALARM_IDLE_VERSION_LABEL, added["description"])
        for described, note in (
            (paths["/api/alarm/status"]["get"], api_contract._ALARM_IDLE_NOTE),
            (paths["/api/audit"]["get"], api_contract._AUDIT_IDLE_NOTE),
            (paths["/api/budget/receipts/device-token/list"]["post"]["responses"]["200"],
             api_contract._DEVICE_LIST_NOTE),
            (paths["/api/budget/receipts/device-token/revoke"]["post"]["responses"]["200"],
             api_contract._DEVICE_REVOKE_NOTE),
        ):
            self.assertTrue(described["description"].endswith(note))
            described["description"] = described["description"].removesuffix(note)
        document["info"]["version"] = "0.95.0"
        canonical_0_95 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_95).hexdigest(),
                         "51f199f87ceba8cb6d4997a1f14cfe36141762fb6752d83158b4d578ab4f4a25")
        # 0.95.0 (#432): negotiated delegated budget.edit. Unwound first, onto the previous contract.
        for schema_name, field in (("DelegatedBudgetCapabilities", "can_edit"), ("AuthFeatures", "budget_native_edit")):
            self.assertNotIn(field, schemas[schema_name]["required"])
            added = schemas[schema_name]["properties"].pop(field)
            self.assertNotIn("default", added)
            self.assertIn("0.95.0", added["description"])
        for path, method, note in (("/api/me/capabilities", "get", "capabilities"),
                                   ("/api/auth/features", "get", "features"),
                                   ("/api/auth/device-token", "post", "exchange")):
            header, = paths[path][method]["parameters"]
            suffix = api_contract._DELEGATED_EDIT_NOTES[note]
            self.assertTrue(header["description"].endswith(suffix))
            header["description"] = header["description"].removesuffix(suffix)
        devices_note = api_contract._DELEGATED_EDIT_NOTES["devices"]
        noted = [operation for operations in paths.values() for operation in operations.values()
                 if devices_note in operation.get("description", "")]
        self.assertTrue(noted)
        for operation in noted:
            operation["description"] = operation["description"].replace(devices_note, "")
        edits = {path: operations["post"] for path, operations in paths.items()
                 if api_contract._ANALYTICS_EDIT_ACCESS in operations.get("post", {}).get("description", "")}
        self.assertEqual({("POST", path) for path in (*edits, "/api/budget/analytics/month-settled")},  # 0.113.0
                         device_token.NATIVE_WRITE_ALLOWED)
        cookie = "browser cookie and configured HTTPS Origin."
        for path, operation in edits.items():
            quarantine = "/quarantine-dismiss" in path
            before = ("Requires the exact owner, budget edit permission, " if quarantine
                      else "Requires the exact admin owner, ") + cookie
            operation["description"] = operation["description"].replace(api_contract._ANALYTICS_EDIT_ACCESS, before)
            header, = operation["parameters"]
            self.assertIn("0.95.0", header["description"])
            if quarantine:
                header["description"] = header["description"].removesuffix(
                    " A delegate's browser must send 0.95.0 or later.")
            elif path.endswith("/mortgage-save"):
                header["description"] = header["description"].removesuffix(api_contract._ANALYTICS_EDIT_VERSION_NOTE)
            else:
                operation.pop("parameters")
        document["info"]["version"] = "0.94.0"
        # 0.94.0: manager presence-device list/unenroll and the negotiated silent-device threshold.
        for path, method in ((api_contract.ALARM_DEVICES_PATH, "get"),
                             (api_contract.ALARM_DEVICES_UNENROLL_PATH, "post")):
            operations = paths.pop(path)
            self.assertEqual(set(operations), {method})
            operation = operations[method]
            self.assertIn(api_contract.ALARM_DEVICES_VERSION_LABEL, operation["description"])
            header, = operation["parameters"]
            self.assertEqual((header["name"], header["in"], header["required"]),
                             ("X-Hestia-Contract-Version", "header", True))
            self.assertEqual(operation["x-required-permission"], "alarm.control")
        for name in ("AlarmPresenceDevice", "AlarmDevicesPage", "AlarmDeviceUnenrollRequest",
                     "AlarmDeviceUnenrollResult"):
            schemas.pop(name)
        for name in ("AlarmSettings", "AlarmSettingsResult", "AlarmSettingsRequest"):
            self.assertNotIn("silent_device_threshold_s", schemas[name].get("required", []))
            silent = schemas[name]["properties"].pop("silent_device_threshold_s")
            self.assertNotIn("default", silent)
            self.assertEqual(silent["type"], "integer")
            self.assertIn(api_contract.ALARM_DEVICES_VERSION_LABEL, silent["description"])
        request_silent_bounds = api_contract.AlarmSettingsRequest.model_json_schema()["properties"][
            "silent_device_threshold_s"]
        self.assertEqual((request_silent_bounds["minimum"], request_silent_bounds["maximum"]), (86400, 7776000))
        for method in ("get", "put"):
            operation = paths["/api/alarm/settings"][method]
            self.assertTrue(operation["description"].endswith(api_contract._ALARM_SILENT_NOTE))
            operation["description"] = operation["description"].removesuffix(api_contract._ALARM_SILENT_NOTE)
        document["info"]["version"] = "0.93.0"
        canonical_0_93 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_93).hexdigest(),
                         "8832af2aabec6690c6b8c9358a7b49a6c8b0df268488f529a089e351ea97759d")
        mcp_paths = [path for path in paths if path.startswith("/api/mcp-oauth/")]
        self.assertEqual(len(mcp_paths), 7)
        consent = paths["/api/mcp-oauth/consent"]["get"]
        self.assertEqual(consent["parameters"], [{
            "name": "X-Hestia-MCP-Request", "in": "header", "required": True,
            "description": "The opaque pending request id from the consent page fragment.",
            "schema": {"type": "string", "minLength": 1},
        }])
        self.assertEqual(api_contract.MCP_REQUEST_HEADER, mcp_admin_api.REQUEST_HEADER)
        for path in mcp_paths:
            for operation in paths[path].values():
                self.assertEqual(operation["responses"]["404"], {"description": api_contract._MCP_DISABLED_404})
        for path in mcp_paths:
            for operation in paths.pop(path).values():
                self.assertIn("0.93.0", operation["description"])
        for name in [name for name in schemas if name.startswith("Mcp")]:
            schemas.pop(name)
        document["info"]["version"] = "0.92.0"
        canonical_0_92 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_92).hexdigest(),
                         "7637599de535563627d86c243821dde98d5057c4dfaeacad4f91a984892d0b2d")
        group_schema = schemas["BudgetReceiptGroupDetailResult"]
        self.assertNotIn("payment_summary", group_schema["required"])
        payment_summary = group_schema["properties"].pop("payment_summary")
        self.assertNotIn("default", payment_summary)
        self.assertIn(api_contract.GROUP_PAYMENT_SUMMARY_VERSION_LABEL, payment_summary["description"])
        group_detail = paths["/api/budget/receipts/group/detail"]["get"]
        self.assertTrue(group_detail["description"].endswith(api_contract._GROUP_PAYMENT_SUMMARY_NOTE))
        group_detail["description"] = group_detail["description"].removesuffix(
            api_contract._GROUP_PAYMENT_SUMMARY_NOTE,
        )
        document["info"]["version"] = "0.91.0"
        self.assertEqual(document["info"]["version"], "0.91.0")
        push = paths.pop("/api/alarm/push-token")
        self.assertEqual(set(push), {"post", "delete"})
        for operation in push.values():
            self.assertIn("0.91.0", operation["description"])
        for name in ("AlarmPushRegisterRequest", "AlarmPushUnregisterRequest",
                     "AlarmApnsRegistration", "AlarmFcmRegistration"):
            schemas.pop(name)
        document["info"]["version"] = "0.90.0"
        live = schemas["LiveEvent"]
        self.assertEqual(live["discriminator"]["mapping"].pop("alarm"),
                         "#/components/schemas/AlarmLiveEvent")
        live["oneOf"] = [ref for ref in live["oneOf"]
                         if ref.get("$ref") != "#/components/schemas/AlarmLiveEvent"]
        schemas.pop("AlarmLiveEvent")
        for name in (
            "AlarmPresenceRequest", "AlarmModeRequest", "AlarmSensor", "AlarmQuietHours",
            "AlarmSettingsRequest", "AlarmAckRequest", "AlarmMemberPresence", "AlarmEventRecord",
            "AlarmStatus", "AlarmSettings", "AlarmEventsPage", "AlarmOk",
            "AlarmPresenceResult", "AlarmModeResult", "AlarmSettingsResult", "AlarmAckResult",
        ):
            schemas.pop(name)
        for path in (
            "/api/alarm/presence", "/api/alarm/status", "/api/alarm/mode",
            "/api/alarm/settings", "/api/alarm/events", "/api/alarm/events/ack",
        ):
            self.assertIn("0.90.0", json.dumps(paths.pop(path)))
        exchange = schemas["AuthDeviceTokenRequest"]
        opt_in = exchange["properties"].pop("presence_opt_in")
        self.assertNotIn("presence_opt_in", exchange["required"])
        self.assertNotIn("default", opt_in)
        self.assertEqual(opt_in["type"], "boolean")
        self.assertIn("0.90.0", opt_in["description"])
        document["info"]["version"] = "0.89.0"
        self.assertEqual(document["info"]["version"], "0.89.0")
        pass_through = schemas["BudgetAnalyticsMonthlyBudgetPassThrough"]
        self.assertNotIn("expected_rent", pass_through["required"])
        expected_rent = pass_through["properties"].pop("expected_rent")
        self.assertNotIn("default", expected_rent)
        self.assertIn("0.89.0", expected_rent["description"])
        month_headers = [
            next(parameter for parameter in paths[f"/api/budget/analytics/{endpoint}"]["get"]["parameters"]
                 if parameter["name"] == "X-Hestia-Contract-Version")
            for endpoint in ("monthly-budget", "monthly-budget/charts")
        ]
        self.assertIs(month_headers[0], month_headers[1])
        self.assertIn("0.89.0", month_headers[0]["description"])
        month_headers[0]["description"] = month_headers[0]["description"].removesuffix(
            " From 0.89.0, expected rent from the previous month covers mortgage pass-through"
            " until actual rent is booked."
        )
        document["info"]["version"] = "0.88.0"
        self.assertEqual(document["info"]["version"], "0.88.0")
        for schema_name in ("BudgetAnalyticsMortgageSchedule", "BudgetAnalyticsMortgageScheduleSaved"):
            self.assertNotIn("auto_paid_months", schemas[schema_name]["required"])
            auto_paid = schemas[schema_name]["properties"].pop("auto_paid_months")
            self.assertNotIn("default", auto_paid)
            self.assertIn("0.88.0", auto_paid["description"])
        mortgages_header, = paths["/api/budget/analytics/mortgages"]["get"]["parameters"]
        self.assertIn("0.88.0", mortgages_header["description"])
        mortgages_header["description"] = mortgages_header["description"].removesuffix(
            " From 0.88.0, schedules include auto_paid_months derived from non-stale linked bank evidence."
        )
        document["info"]["version"] = "0.87.0"
        self.assertEqual(document["info"]["version"], "0.87.0")
        # 0.87.0 (#413): negotiated delegated budget capability, feature, and device-list actor.
        delegated = schemas["MeCapabilities"]["properties"].pop("delegated_budget")
        self.assertNotIn("delegated_budget", schemas["MeCapabilities"]["required"])
        self.assertIn("0.87.0", delegated["description"])
        self.assertEqual(schemas.pop("DelegatedBudgetCapabilities")["required"],
                         ["permissions", "can_view", "can_use_receipts"])
        self.assertIn("0.87.0", schemas["AuthFeatures"]["properties"].pop("budget_delegated_read")["description"])
        self.assertIn("0.87.0", schemas["BudgetReceiptDeviceToken"]["properties"].pop("actor")["description"])
        capabilities_header, = paths["/api/me/capabilities"]["get"].pop("parameters")
        self.assertEqual(capabilities_header["name"], "X-Hestia-Contract-Version")
        features_header, = paths["/api/auth/features"]["get"]["parameters"]
        features_header["description"] = features_header["description"].removesuffix(
            " Request budget_delegated_read from 0.87.0 with the same negotiation."
        )
        listed = paths["/api/budget/receipts/device-token/list"]["post"]["responses"]["200"]
        listed["description"] = listed["description"].removesuffix(
            " From 0.87.0, X-Hestia-Contract-Version adds each device's actor."
        )
        exchange_header, = paths["/api/auth/device-token"]["post"].pop("parameters")
        self.assertEqual((exchange_header["name"], exchange_header["in"], exchange_header["required"]),
                         ("X-Hestia-Contract-Version", "header", False))
        self.assertIn("0.87.0", exchange_header["description"])
        list_header, = paths["/api/budget/receipts/device-token/list"]["post"].pop("parameters")
        self.assertEqual((list_header["name"], list_header["in"], list_header["required"]),
                         ("X-Hestia-Contract-Version", "header", False))
        self.assertIn("0.87.0", list_header["description"])
        status = schemas["BudgetConnectionStatus"]
        self.assertNotIn("request_limits", status["required"])
        self.assertIn("0.87.0", status["properties"]["request_limits"].pop("description"))
        status["required"].insert(status["required"].index("valid_until") + 1, "request_limits")
        limits = paths["/api/budget/limits"]["get"]
        self.assertEqual(limits["x-required-permission"], "owner_only")
        limits["x-required-permission"] = "budget.view"
        document["info"]["version"] = "0.86.0"
        self.assertEqual(document["info"]["version"], "0.86.0")
        operation, = paths.pop("/api/budget/payslips/parse-pdf").values()
        self.assertEqual(operation["x-required-permission"], "budget.payslips.manage")
        schemas.pop("BudgetPayslipParsePdfRequest")
        document["info"]["version"] = "0.85.0"
        canonical_0_85 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_85).hexdigest(),
                         "f5e6add2a5c7ce3e4d5bead12f29130021c050eebe58980ea4a9fbf5963e20be")

        for name in ("link-candidates", "link", "unlink"):
            operation, = paths.pop(f"/api/budget/payslips/{name}").values()
            self.assertEqual(operation["x-required-permission"], "budget.payslips.manage")
            self.assertIn(api_contract._PAYSLIP_LINK_CONFLICTS[name], operation["responses"]["409"]["description"])
        link_schemas = ("BudgetPayslipLinkedTransaction", "BudgetPayslipLinkCandidatesRequest",
                        "BudgetPayslipLinkRequest", "BudgetPayslipUnlinkRequest", "BudgetPayslipLinkCandidate",
                        "BudgetPayslipLinkCandidatesResult")
        for name in link_schemas:
            schemas.pop(name)
        for name in ("BudgetPayslipDetail", "BudgetPayslipDraft"):
            self.assertNotIn("linked_transaction", schemas[name]["required"])
            self.assertIn("0.85.0", schemas[name]["properties"].pop("linked_transaction")["description"])
        confirm = paths["/api/budget/payslips/confirm"]["post"]
        self.assertTrue(confirm["description"].endswith(api_contract._PAYSLIP_CONFIRM_LINKED))
        confirm["description"] = confirm["description"].removesuffix(api_contract._PAYSLIP_CONFIRM_LINKED)
        document["info"]["version"] = "0.84.0"
        canonical_0_84 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_84).hexdigest(),
                         "3df03827c1bcb7c5228d1a73d494805103a7fb32b1bbb07d129acf08c1960a88")

        logout = paths["/api/logout"]["post"]
        for code in ("403", "503"):
            self.assertEqual(logout["responses"].pop(code)["content"]["application/json"]["schema"],
                             {"$ref": "#/components/schemas/ControlError"})
        self.assertIn("0.84.0", logout["description"])
        logout["description"] = "Public. Clears the cookie; a bearer client simply discards its token."
        document["info"]["version"] = "0.83.0"
        canonical_0_83 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_83).hexdigest(),
                         "c0b6e5eef7299e704adefa86dde9450dd19881eaf5f64b0f726dd0d9c8610dd9")

        payslip_paths = sorted(path for path in paths if path.startswith("/api/budget/payslips/"))
        self.assertEqual(payslip_paths, [f"/api/budget/payslips/{name}"
                                         for name in ("confirm", "delete", "detail", "list", "parse-text")])
        for path in payslip_paths:
            operation, = paths.pop(path).values()
            self.assertEqual(operation["x-required-permission"], "budget.payslips.manage")
        payslip_schemas = sorted(name for name in schemas if name.startswith("BudgetPayslip"))
        self.assertEqual(payslip_schemas, sorted(model.__name__ for model in api_contract._PAYSLIP_MODELS
                                                 if model.__name__ not in (*link_schemas,
                                                                           "BudgetPayslipParsePdfRequest")))
        for name in payslip_schemas:
            schemas.pop(name)
        document["info"]["version"] = "0.82.0"
        canonical_0_82 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_82).hexdigest(),
                         "779636523bf1054c422ae1c1b24bdc00b856f244697c02116951864be4a96790")

        candidate = schemas["BudgetReceiptCandidate"]
        self.assertNotIn("account_label", candidate["required"])
        account_label = candidate["properties"].pop("account_label")
        self.assertNotIn("default", account_label)
        self.assertIn("0.82.0", account_label["description"])
        document["info"]["version"] = "0.81.0"
        canonical_0_81 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_81).hexdigest(),
                         "107932551b977496b937388319b63162c8e77a962cbfe7b74994135cd4935047")

        features = schemas["AuthFeatures"]
        capability = "receipt_device_group_detail"
        self.assertNotIn(capability, features["required"])
        self.assertIn("0.81.0", features["properties"].pop(capability)["description"])
        features_header, = paths["/api/auth/features"]["get"]["parameters"]
        features_header["description"] = features_header["description"].removesuffix(
            " Request receipt_device_group_detail from 0.81.0 with the same negotiation."
        )
        device_group = paths.pop("/api/budget/receipts/device-token/group-detail")["get"]
        self.assertIn("0.81.0", device_group["parameters"][1]["description"])
        self.assertEqual(
            device_group["responses"]["200"]["content"]["application/json"]["schema"],
            {"$ref": "#/components/schemas/BudgetReceiptDeviceGroupDetailResult"},
        )
        for name in ("BudgetReceiptDeviceGroupMember", "BudgetReceiptDeviceGroupDetailResult"):
            schemas.pop(name)
        document["info"]["version"] = "0.80.0"
        canonical_0_80 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_80).hexdigest(),
                         "5ef0fb0ba4575af1fc9f529e3d29f0f4582b1809e037c65d27d12f5c0e5116c3")

        recurring_hint = schemas["BudgetAnalyticsRecurringHint"]
        for field in ("last_report_date", "last_evidence_key"):
            self.assertNotIn(field, recurring_hint["required"])
            self.assertIn("0.80.0", recurring_hint["properties"].pop(field)["description"])
        deduplication = schemas["BudgetAnalyticsForecastDeduplication"]
        self.assertNotIn("matched_evidence_key", deduplication["required"])
        self.assertIn("0.80.0", deduplication["properties"].pop("matched_evidence_key")["description"])
        self.assertEqual(deduplication["properties"]["day_distance"]["maximum"], 30)
        deduplication["properties"]["day_distance"]["maximum"] = 5
        recurring_parameters = paths["/api/budget/analytics/recurring"]["get"]["parameters"]
        recurring_header = recurring_parameters.pop()
        self.assertEqual(recurring_header["name"], "X-Hestia-Contract-Version")
        self.assertIn("0.80.0", recurring_header["description"])
        pass_through = schemas["BudgetAnalyticsMonthlyBudgetPassThrough"]
        self.assertNotIn("mortgage_debit_keys", pass_through["required"])
        self.assertIn("0.80.0", pass_through["properties"].pop("mortgage_debit_keys")["description"])
        for endpoint in ("monthly-budget", "monthly-budget/charts"):
            parameters = paths[f"/api/budget/analytics/{endpoint}"]["get"]["parameters"]
            header = parameters.pop()
            self.assertEqual(header["name"], "X-Hestia-Contract-Version")
            self.assertIn("0.80.0", header["description"])
        receipt_detail = schemas["BudgetReceiptDetail"]
        self.assertNotIn("review_reason", receipt_detail["required"])
        self.assertIn("0.79.0", receipt_detail["properties"].pop("review_reason")["description"])
        for schema, fields in (("Item", ("match_references",)), ("Deduplication", ("match_references", "reason"))):
            forecast_row = schemas["BudgetAnalyticsForecast" + schema]
            for field in fields:
                self.assertNotIn(field, forecast_row["required"])
                self.assertIn("0.78.0", forecast_row["properties"].pop(field)["description"])
        forecast_parameters = paths["/api/budget/analytics/forecast"]["get"]["parameters"]
        forecast_header = next(parameter for parameter in forecast_parameters if parameter["in"] == "header")
        self.assertIn("0.78.0", forecast_header["description"])
        forecast_header["description"] = forecast_header["description"].partition(" Opt in to schedule")[0]
        picker_request = schemas["BudgetReceiptTransactionSearchRequest"]
        self.assertNotIn("fx", picker_request["required"])
        self.assertIn("0.77.0", picker_request["properties"].pop("fx")["description"])
        for field in ("amount_min", "amount_max"):
            bound = picker_request["properties"][field]
            self.assertIn("0.77.0", bound["description"])
            bound["description"] = bound["description"].partition(" From 0.77.0")[0]
        picker_item = schemas["BudgetReceiptTransactionSearchItem"]
        for field in ("pln_estimate", "delta_pct"):
            self.assertNotIn(field, picker_item["required"])
            self.assertIn("0.77.0", picker_item["properties"].pop(field)["description"])
        picker_result = schemas["BudgetReceiptTransactionSearchResult"]
        self.assertNotIn("fx_unavailable", picker_result["required"])
        self.assertIn("0.77.0", picker_result["properties"].pop("fx_unavailable")["description"])
        browser_picker = paths["/api/budget/receipts/transaction-search"]["post"]
        browser_picker["summary"] = "Find booked outflows in the owned receipt's currency for manual linking."
        device_picker = paths["/api/budget/receipts/device-token/transaction-search"]["post"]
        for picker in (browser_picker, device_picker):
            self.assertIn("From 0.77.0", picker["description"])
            picker["description"] = picker["description"].partition(" From 0.77.0")[0]
        document["info"]["version"] = "0.76.0"
        canonical_0_76 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_76).hexdigest(),
                         "0d58deecbed3e6f1f41364e3ac8fd71ce5a165e85dc99feb589733d304fa5947")

        for field in ("sort", "include_linked"):
            self.assertNotIn(field, picker_request["required"])
            self.assertIn("0.76.0", picker_request["properties"].pop(field)["description"])
        for field in ("date_delta_days", "linked_to"):
            self.assertNotIn(field, picker_item["required"])
            self.assertIn("0.76.0", picker_item["properties"].pop(field)["description"])
        for schema in ("BudgetReceiptTransactionEvidenceAction", "BudgetReceiptTransactionReceiptLink",
                       "BudgetReceiptTransactionReservation"):
            schemas.pop(schema)
        browser_picker["description"] = browser_picker["description"].partition("Before 0.76.0")[0] + (
            "Results sort by absolute amount difference, then by distance from the receipt date "
            "(most recent first without a receipt date). Confirm with link.transaction_id to link a result."
        )
        device_picker["description"] = device_picker["description"].partition(" From 0.76.0")[0]
        document["info"]["version"] = "0.75.0"
        canonical_0_75 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_75).hexdigest(),
                         "993938bf0567abd33f93108277739b420a75f0cb04c704b89af4ed16d96d41d8")

        candidate_properties = schemas["BudgetReceiptCandidate"]["properties"]
        amount_delta = candidate_properties.pop("amount_delta")
        self.assertNotIn("default", amount_delta)
        self.assertIn("0.75.0", amount_delta["description"])
        match_rule = candidate_properties["match_rule"]
        self.assertIn("0.75.0", match_rule["description"])
        self.assertEqual(match_rule["anyOf"][0].pop("enum"), ["rounded_up", "similar_amount"])
        match_rule["anyOf"][0]["const"] = "rounded_up"
        match_rule["description"] = "Card round-up candidate, from 0.68.0."
        document["info"]["version"] = "0.74.0"
        canonical_0_74 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_74).hexdigest(),
                         "a29e0de0b106bfdcbb84292330ac7091cdf877d66852185c4571626cf8e38ab6")

        schemas["AuthFeatures"]["properties"].pop("receipt_device_evidence")
        feature_header, = paths["/api/auth/features"]["get"]["parameters"]
        feature_header["description"] = feature_header["description"].removesuffix(
            " Request receipt_device_evidence from 0.74.0 with the same negotiation."
        )
        target = schemas["BudgetReceiptDetailResult"]["properties"]["evidence_target"]
        target["description"] = "Unique eligible confirmed target. Omitted before contract 0.69.0 or when ineligible."
        detail = paths["/api/budget/receipts/detail"]["get"]
        detail["description"] = detail["description"].removesuffix(
            " Receipt-review device tokens require the owner's budget.receipts.match grant from 0.74.0."
        )
        attach = paths["/api/budget/receipts/attach-evidence"]["post"]
        attach["description"] = attach["description"].replace(
            " From 0.74.0, a receipt-review device bearer can attach evidence on its own ledger "
            "with the same owner-scoped grants.", "",
        )
        attach["parameters"][0]["description"] = "Evidence attachment is available from 0.69.0."
        attach["responses"]["403"]["description"] = (
            "admin owner or browser-origin requirement failed; middleware may return an empty body"
        )
        attach["responses"]["404"]["description"] = "Receipts disabled or contract version below 0.69.0."
        attach["responses"].pop("429")
        search = paths["/api/budget/receipts/device-token/transaction-search"]["post"]
        for operation in (detail, search):
            limit = operation["responses"]["429"]
            limit["description"] = limit["description"].removesuffix(" Evidence attachment shares this limit from 0.74.0.")

        pairing = paths["/api/budget/receipts/device-token/pair-code"]["post"]
        pairing["description"] = pairing["description"].removesuffix(
            " From 0.74.0, attach-evidence also accepts device tokens with the owner's receipt match and edit grants."
        )
        document["info"]["version"] = "0.73.0"
        canonical_0_73 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_73).hexdigest(),
                         "61a7b007438e51d8cd673542afb70f96637915b498d71a43998429bcd8dce855")

        preview = paths.pop("/api/budget/receipts/bulk-preview")["post"]
        confirm = paths["/api/budget/receipts/confirm"]["post"]
        self.assertEqual(preview["x-required-permission"], confirm["x-required-permission"])
        header, = preview["parameters"]
        self.assertEqual((header["name"], header["in"], header["required"]),
                         ("X-Hestia-Contract-Version", "header", True))
        for schema in ("BudgetReceiptBulkPreviewRequest", "BudgetReceiptBulkPreviewRow", "BudgetReceiptBulkPreviewResult"):
            schemas.pop(schema)
        self.assertIn("group/candidates and device-token/transaction-search", pairing["description"])
        self.assertIn("device-token/revoke for itself", pairing["description"])
        self.assertIn("budget.view grant can also use GET", pairing["description"])
        self.assertIn("/api/budget/status", pairing["description"])
        self.assertIn("monthly-budget, monthly-budget/charts, transactions, overview and categories",
                      pairing["description"])
        pairing["description"] = pairing["description"].partition("A receipts-scoped ")[0] + (
            "A receipts-scoped device token obtained through browser pairing or password login is accepted only on "
            "receipts parse-text, confirm, list, search, delete, detail and image, plus device-token/revoke for itself. "
            "Household access is browser-only."
        )
        document["info"]["version"] = "0.72.0"
        canonical_0_72 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_72).hexdigest(),
                         "06769c8033303f59193ece7317e6e054cf4ac1add19755779c2099955942ed27")

        uncategorised = document["paths"].pop("/api/budget/analytics/uncategorised")["get"]
        self.assertEqual(uncategorised["x-required-permission"], "budget.view")
        period, header = uncategorised["parameters"]
        self.assertEqual((period["name"], period["in"], period["required"], period["deprecated"]),
                         ("period", "query", False, True))
        self.assertEqual((header["name"], header["in"], header["required"]),
                         ("X-Hestia-Contract-Version", "header", True))
        self.assertIn("0.72.0", uncategorised["responses"]["404"]["description"])
        for schema in ("BudgetAnalyticsUncategorisedAmount", "BudgetAnalyticsUncategorisedSuggestion",
                       "BudgetAnalyticsUncategorisedGroup", "BudgetAnalyticsUncategorisedGroups"):
            schemas.pop(schema)
        document["info"]["version"] = "0.71.0"
        canonical_0_71 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_71).hexdigest(),
                         "32d541feddb9aeac1b6736d6d97b734aa4004c2b9eaba6903d6bf551fa0cdddc")

        document["paths"].pop("/api/budget/receipts/device-token/transaction-search")
        document["paths"]["/api/auth/features"]["get"].pop("parameters")
        schemas["AuthFeatures"]["properties"].pop("receipt_device_transaction_search")
        document["paths"]["/api/budget/receipts/detail"]["get"]["responses"].pop("429")
        confirm_post = document["paths"]["/api/budget/receipts/confirm"]["post"]
        parse_post = document["paths"]["/api/budget/receipts/parse-text"]["post"]
        confirm_post["parameters"] = parse_post["parameters"]
        document["info"]["version"] = "0.70.0"
        canonical_0_70 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_70).hexdigest(),
                         "6a33e167a421b85ff0318ed59b3c81c2288ddb6ea903e5e996da99d4ea04bc0e")

        # Unwind the cross-currency matching surface.
        schemas["BudgetReceiptDetail"]["properties"].pop("fx_link")
        candidate = schemas["BudgetReceiptCandidate"]["properties"]
        candidate.pop("fx")
        candidate["match_strength"]["enum"].remove("ambiguous")
        for schema in ("BudgetReceiptFx", "BudgetReceiptFxFee", "BudgetReceiptFxQuote", "BudgetReceiptFxStatedRate"):
            schemas.pop(schema)
        document["info"]["version"] = "0.69.0"
        canonical_0_69 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_69).hexdigest(), "9045c6c0f62525d1ef9514906458aa08942244aaae721811daa1036c0f422e1c")

        # Unwind the evidence attachment surface to the previous contract.
        attach = document["paths"].pop("/api/budget/receipts/attach-evidence")["post"]
        self.assertEqual(attach["x-required-permission"], "legacy_receipts")
        header, = attach["parameters"]
        self.assertEqual((header["name"], header["in"], header["required"]),
                         ("X-Hestia-Contract-Version", "header", True))
        detail = schemas["BudgetReceiptDetailResult"]
        self.assertNotIn("evidence_target", detail["required"])
        self.assertNotIn("default", detail["properties"].pop("evidence_target"))
        schemas.pop("BudgetReceiptAttachEvidenceRequest")
        schemas.pop("BudgetReceiptEvidenceTarget")
        document["info"]["version"] = "0.68.0"
        canonical_0_68 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_68).hexdigest(),
                         "2dca3ab95a3049a4c0fc69d5dd02d4ec8e6653441c2e3e77ebf19f4a4066f778")

        # 0.68.0 additive receipt match rules.
        schemas["BudgetReceiptDetail"]["properties"].pop("rounding_delta")
        receipt_candidate = schemas["BudgetReceiptCandidate"]["properties"]
        receipt_candidate.pop("match_rule")
        receipt_candidate.pop("rounding_delta")
        for strength in ("weak", "medium", "strong"):
            receipt_candidate["match_strength"]["enum"].remove(strength)
        document["info"]["version"] = "0.67.0"
        canonical_0_67 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_67).hexdigest(),
                         "4b7bdd193668cfcb8b83beb6c79cf32dcb2374cc194b182e83383fd9c69fac93")

        # 0.67.0 additive manual receipt transaction picker.
        picker = document["paths"].pop("/api/budget/receipts/transaction-search")["post"]
        self.assertEqual(picker["x-required-permission"], "budget.receipts.match")
        self.assertTrue(picker["parameters"][0]["required"])
        schemas["BudgetCapabilities"]["properties"].pop("receipt_transaction_search")
        schemas["BudgetReceiptConfirmRequest"]["properties"]["link"]["anyOf"].remove(
            {"$ref": "#/components/schemas/BudgetReceiptManualLinkRequest"}
        )
        schemas["BudgetReceiptConfirmRequest"]["properties"]["link"].pop("title")
        for schema in ("BudgetReceiptManualLinkRequest", "BudgetReceiptTransactionSearchRequest",
                       "BudgetReceiptTransactionSearchItem", "BudgetReceiptTransactionSearchResult"):
            schemas.pop(schema)
        document["info"]["version"] = "0.66.0"
        canonical_0_66 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_66).hexdigest(),
                         "5026f79eb6a390f9aa7a1483c1868da0a678ff6feda03ed41247b86b2897cdbd")

        # 0.66.0 additive Gmail parse failure reasons.
        status = document["paths"]["/api/budget/receipts/gmail-status"]["get"]
        gmail_header, = status["parameters"]
        self.assertIn("0.66.0", gmail_header["description"])
        gmail_header["description"] = (
            "Request Gmail PDF diagnostics starting at 0.56.0. Earlier versions or an omitted header "
            "receive those counts under other."
        )
        reasons = schemas["BudgetReceiptGmailStatus"]["properties"]["parse_failed_reasons"]["propertyNames"]["enum"]
        reasons.remove("worker_crash")
        reasons.remove("discovery_pdf_too_large")
        document["info"]["version"] = "0.65.0"
        canonical_0_65 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_65).hexdigest(),
                         "cf7c389c9b7e16cf0c14e9c3289b96e9b8d10afe6f8e90fb6471353e30e0dab6")

        # 0.65.0 additive multi-status receipt list filter.
        schemas["BudgetReceiptListRequest"]["properties"].pop("statuses")
        document["info"]["version"] = "0.64.0"
        canonical_0_64 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_64).hexdigest(),
                         "21dc7aa11934bd0a8c2e26c1730b10acbca7e050d9ff40240e5aac6eb8ba0517")

        # 0.64.0 additive mortgage references and forecast matching audit.
        analytics = "/api/budget/analytics/"
        candidates = document["paths"].pop(analytics + "mortgage-reference-candidates")["get"]
        self.assertEqual(candidates["x-required-permission"], "budget.view")
        self.assertTrue(candidates["parameters"][0]["required"])
        document["paths"][analytics + "mortgages"]["get"]["parameters"].pop()
        document["paths"][analytics + "forecast"]["get"]["parameters"].pop()
        document["paths"][analytics + "mortgage-save"]["post"].pop("parameters")
        for schema in ("BudgetAnalyticsMortgageSaveRequest", "BudgetAnalyticsMortgageSchedule",
                       "BudgetAnalyticsMortgageScheduleSaved"):
            schemas[schema]["properties"].pop("match_references")
        schemas["BudgetAnalyticsMortgages"]["properties"].pop("match_references_supported")
        schemas["BudgetAnalyticsForecastDeduplication"]["properties"].pop("match_type")
        schemas["BudgetAnalyticsForecastDeduplication"]["properties"].pop("amount_delta")
        for schema in ("BudgetAnalyticsMortgageMatchReference", "BudgetAnalyticsMortgageReferenceCandidate",
                       "BudgetAnalyticsMortgageReferenceCandidates"):
            schemas.pop(schema)
        document["info"]["version"] = "0.63.0"
        canonical_0_63 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_63).hexdigest(),
                         "bad13c2c6189d7ed404ba6955cdeed4d6f1af7ab3b04daba23e383effbb39f77")

        # 0.63.0 additive quarantine dismissals and per-batch dismissal metadata.
        quarantine_path = analytics + "quarantine"
        document["paths"][quarantine_path]["get"]["parameters"].pop()
        for suffix in ("-dismiss", "-dismiss-batch"):
            document["paths"].pop(quarantine_path + suffix)
        for suffix in ("BatchRequest", "ImportKey", "Dismissal", "DismissResult"):
            schemas.pop("BudgetAnalyticsQuarantine" + suffix)
        for field in ("import_key", "unresolved_count"):
            schemas["BudgetAnalyticsQuarantineItem"]["properties"].pop(field)
        document["info"]["version"] = "0.62.0"
        canonical_0_62 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_62).hexdigest(),
                         "c4c7ed9797ccee23330bcb69d89862c230d3a33dfabac6f2bb4b4b490ad966bc")

        # 0.62.0 additive crib_humidity and crib_battery_ok on Globals / GlobalsPatch with contract negotiation.
        disco_get = document["paths"]["/api/discovery"]["get"]
        disco_header, = disco_get.pop("parameters")
        self.assertEqual((disco_header["name"], disco_header["in"], disco_header["required"]),
                         ("X-Hestia-Contract-Version", "header", False))
        disco_get["responses"].pop("400")
        events_get = document["paths"]["/api/events"]["get"]
        self.assertEqual([(p["name"], p["in"], p["required"]) for p in events_get.pop("parameters")], [
            ("X-Hestia-Contract-Version", "header", False),
            ("contract_version", "query", False),
        ])
        events_get["responses"].pop("400")
        for schema in ("Globals", "GlobalsPatch"):
            for field in ("crib_humidity", "crib_battery_ok"):
                schemas[schema]["properties"].pop(field)
        ts_path = Path(__file__).resolve().parent.parent / "ui" / "src" / "api" / "openapi.ts"
        ts_text = ts_path.read_text(encoding="utf-8")
        globals_ts = ts_text.split("Globals: {", 1)[1].split("\n        };", 1)[0]
        self.assertIn("crib_humidity?: number | null;", globals_ts)
        self.assertIn("crib_battery_ok?: boolean | null;", globals_ts)
        discovery_ts = ts_text.split("    discovery: {", 1)[1].split("\n    events: {", 1)[0]
        self.assertIn('"X-Hestia-Contract-Version"?: string;', discovery_ts)
        events_ts = ts_text.split("    events: {", 1)[1].split("\n    ir: {", 1)[0]
        self.assertIn("contract_version?: string;", events_ts)
        self.assertIn('"X-Hestia-Contract-Version"?: string;', events_ts)
        document["info"]["version"] = "0.61.0"
        canonical_0_61 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_61).hexdigest(),
                         "c05f41b76492cf3f2ed47ecb3289bf96d21cc497ddf910c4dc0d3b273b811461")
        for schema in ("BudgetReceiptSummary", "BudgetReceiptDetail"):
            schemas[schema]["properties"].pop("display_shop_name")
        document["info"]["version"] = "0.60.0"
        canonical_0_60 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_60).hexdigest(),
                         "25ea81058b9e5d80854438a89a04c10d58b50fc06f6d4d1b422cd6ccf1f35b8d")
        # 0.60.0 additive receipt link indicators on analytics transactions and receipt list summaries.
        tx_get_params = document["paths"]["/api/budget/analytics/transactions"]["get"]["parameters"]
        tx_header = tx_get_params.pop()
        self.assertEqual((tx_header["name"], tx_header["in"], tx_header["required"]),
                         ("X-Hestia-Contract-Version", "header", False))
        tx_keys_header, = document["paths"]["/api/budget/analytics/transactions-by-keys"]["post"].pop("parameters")
        self.assertEqual((tx_keys_header["name"], tx_keys_header["in"], tx_keys_header["required"]),
                         ("X-Hestia-Contract-Version", "header", False))
        schemas["BudgetAnalyticsTransaction"]["properties"].pop("receipt")
        schemas.pop("BudgetAnalyticsTransactionReceipt")
        for schema in ("BudgetReceiptSummary", "BudgetReceiptDetail"):
            schemas[schema]["properties"].pop("linked_transaction")
        schemas.pop("BudgetReceiptLinkedTransaction")
        document["info"]["version"] = "0.59.0"
        # 0.59.0 additive receipt group detail, group controller routes, and receipt summary metadata.
        group_detail = document["paths"].pop("/api/budget/receipts/group/detail")["get"]
        self.assertEqual(group_detail["x-required-permission"], "legacy_receipts")
        self.assertEqual([(p["name"], p["in"], p["required"]) for p in group_detail["parameters"]], [
            ("group_id", "query", True), ("X-Hestia-Contract-Version", "header", True),
        ])
        for path_suffix in ("group/candidates", "group/link", "group/unlink"):
            group_op = document["paths"].pop("/api/budget/receipts/" + path_suffix)["post"]
            self.assertEqual(group_op["x-required-permission"], "legacy_receipts")
            self.assertEqual([(p["name"], p["in"], p["required"]) for p in group_op["parameters"]], [
                ("X-Hestia-Contract-Version", "header", True),
            ])
        for schema in ("BudgetReceiptSummary", "BudgetReceiptDetail"):
            schemas[schema]["properties"].pop("link_group")
        schemas["BudgetReceiptDetailResult"]["properties"].pop("group_candidates")
        for field in ("dissolve_group", "expected_group_version"):
            schemas["BudgetReceiptDeleteRequest"]["properties"].pop(field)
        for schema in (
            "BudgetReceiptLinkGroupRef",
            "BudgetReceiptGroupTransactionCandidate",
            "BudgetReceiptGroupCandidate",
            "BudgetReceiptGroupCandidatesRequest",
            "BudgetReceiptGroupCandidatesResult",
            "BudgetReceiptGroupMemberInput",
            "BudgetReceiptGroupLinkRequest",
            "BudgetReceiptGroupLinkResult",
            "BudgetReceiptGroupUnlinkRequest",
            "BudgetReceiptGroupUnlinkResult",
            "BudgetReceiptGroupDetailResult",
        ):
            schemas.pop(schema)
        document["info"]["version"] = "0.58.0"
        canonical_0_58 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_58).hexdigest(),
                         "01782d6569fa4812c657d8768533ea2de38f7d8e2af1ea35cae3f6523e4fe048")
        # 0.58.0 additive owner-private appointment_slot & appointment_attention inbox alerts.
        for name in (
            "BudgetAnalyticsInboxAppointmentRef",
            "BudgetAnalyticsInboxAppointmentSlotParams",
            "BudgetAnalyticsInboxAppointmentSlotItem",
            "BudgetAnalyticsInboxAppointmentAttentionParams",
            "BudgetAnalyticsInboxAppointmentAttentionItem",
        ):
            del schemas[name]
        inbox_items_57 = schemas["BudgetAnalyticsInbox"]["properties"]["items"]["items"]
        for kind, schema_name in (
            ("appointment_slot", "BudgetAnalyticsInboxAppointmentSlotItem"),
            ("appointment_attention", "BudgetAnalyticsInboxAppointmentAttentionItem"),
        ):
            del inbox_items_57["discriminator"]["mapping"][kind]
            inbox_items_57["oneOf"].remove({"$ref": f"#/components/schemas/{schema_name}"})
            schemas["BudgetAnalyticsInboxKeyRequest"]["properties"]["kind"]["enum"].remove(kind)
        document["paths"]["/api/budget/analytics/inbox"]["get"]["parameters"] = []
        document["paths"]["/api/budget/analytics/inbox-mark"]["post"].pop("parameters")
        document["info"]["version"] = "0.57.0"
        canonical_0_57 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_57).hexdigest(),
                         "d51b08bcb4621fd7f8cd1c2946891c37fcc9b64bbfe399c819c690980196b9d2")
        # 0.57.0 additive card_last4, no_bank_data, and "id" match_strength.
        for name in ("BudgetReceiptSummary", "BudgetReceiptDetail"):
            schemas[name]["properties"].pop("card_last4")
            if "card_last4" in schemas[name].get("required", []):
                schemas[name]["required"].remove("card_last4")
        for name in ("BudgetReceiptParseResult", "BudgetReceiptDetailResult"):
            schemas[name]["properties"].pop("no_bank_data")
        schemas["BudgetReceiptCandidate"]["properties"]["match_strength"]["enum"] = [
            "nip", "distinctive", "generic", "none",
        ]
        document["info"]["version"] = "0.56.0"
        # 0.56.0 additive PDF diagnostics and compatibility header.
        header, = status.pop("parameters")
        self.assertEqual((header["name"], header["in"], header["required"]),
                         ("X-Hestia-Contract-Version", "header", False))
        ts_path = Path(__file__).resolve().parent.parent / "ui" / "src" / "api" / "openapi.ts"
        status_ts = ts_path.read_text(encoding="utf-8").split("getBudgetReceiptGmailStatus: {", 1)[1]
        self.assertIn('"X-Hestia-Contract-Version"?: string;', status_ts.split("requestBody", 1)[0])
        reasons.remove("pdf_no_text")
        reasons.remove("multiple_documents")
        document["info"]["version"] = "0.55.0"
        # 0.55.0 additive candidate match_strength.
        schemas["BudgetReceiptCandidate"]["properties"].pop("match_strength")
        schemas["BudgetReceiptCandidate"]["required"].remove("match_strength")
        document["info"]["version"] = "0.54.0"
        for path in ("/api/auth/qr-code", "/api/auth/qr-redeem", "/api/auth/device-token", "/api/users/grants"):
            document["paths"].pop(path)
        for name in (
            "AuthErrorDetail", "AuthError", "QrCodeRequest", "QrCodeResult", "QrRedeemRequest",
            "QrRedeemSuccess", "AuthDeviceTokenRequest", "AuthDeviceTokenResult", "GrantSelection",
            "GrantCatalogEntry", "UserGrantsResult", "UpdateUserGrantsRequest", "UpdateUserGrantsResult",
        ):
            schemas.pop(name)
        document["info"]["version"] = "0.52.0"
        # 0.52.0 gateway payment evidence.
        for field in ("gateway", "gateway_status", "fee_amount", "payee_host", "evidence_for_receipt_id",
                      "has_document"):
            for name in ("BudgetReceiptSummary", "BudgetReceiptDetail"):
                schemas[name]["properties"].pop(field)
                if field in schemas[name].get("required", []):
                    schemas[name]["required"].remove(field)
        schemas["BudgetReceiptDetail"]["properties"].pop("payment_evidence")
        schemas.pop("BudgetReceiptPaymentEvidence")
        schemas["BudgetReceiptListRequest"]["properties"].pop("evidence")
        document["info"]["version"] = "0.51.0"
        confirm_schema = schemas["BudgetReceiptConfirmRequest"]
        for field_name, index in (("raw_shop_name", 2), ("raw_nip", 3)):
            self.assertNotIn(field_name, confirm_schema["required"])
            confirm_schema["properties"][field_name].pop("description")
            confirm_schema["required"].insert(index, field_name)
        confirm_lines = confirm_schema["properties"]["lines"]
        self.assertNotIn("lines", confirm_schema["required"])
        confirm_schema["properties"]["lines"] = {**confirm_lines["anyOf"][0], "title": "Lines"}
        confirm_schema["required"].insert(len(confirm_schema["required"]) - 1, "lines")
        document["info"]["version"] = "0.50.0"
        credit_limit_post = document["paths"]["/api/budget/account-credit-limit"]["post"]
        self.assertEqual(credit_limit_post["x-required-permission"], "owner_only")
        instances_get = document["paths"]["/api/calendars/instances"]["get"]
        self.assertEqual(instances_get["x-required-role"], "viewer")
        self.assertEqual(instances_get["x-required-permission"], "calendar.view")
        document["paths"].pop("/api/me/capabilities")
        document["paths"].pop("/api/auth/features")
        for name in (
            "OwnBudgetCapabilities", "DelegatedReceiptCapabilities", "MeCapabilities", "AuthFeatures",
        ):
            schemas.pop(name)
        for operations in document["paths"].values():
            for operation in operations.values():
                operation.pop("x-required-permission")
        document["info"]["version"] = "0.49.0"
        document["paths"].pop("/api/budget/account-credit-limit")
        schemas.pop("BudgetCreditLimitRequest")
        schemas.pop("BudgetCreditLimitValue")
        schemas.pop("BudgetAccountCreditLimit")
        schemas["BudgetAccount"]["properties"].pop("credit_limit")
        schemas["BudgetAccountChanged"]["properties"].pop("credit_limit")
        mb_props = schemas["BudgetAnalyticsMonthlyBudget"]["properties"]
        mb_props.pop("card_debt")
        schemas.pop("BudgetAnalyticsMonthlyBudgetCardDebt")
        schemas.pop("BudgetAnalyticsMonthlyBudgetCardDebtAccount")
        document["paths"]["/api/budget/analytics/monthly-budget"]["get"]["description"] = (
            "Pure read-only single-snapshot monthly budget dashboard evaluated in Europe/Warsaw from one UTC instant. "
            "Computes booked configured start budget, adjusted category spending and limits, rent/mortgage pass-through, "
            "unresolved transfer and repayment candidate provisional flags, previous-month expected income estimates "
            "(including cross-account salary matching), and spending pace. Card exposure is reported as unavailable in P1. "
            "Makes no bank requests and no database writes."
        )
        document["info"]["version"] = "0.48.0"
        del document["paths"]["/api/calendars/instances"]
        for name in ("CalendarInstances", "CalendarExpandedInstance"):
            del schemas[name]
        document["info"]["version"] = "0.47.0"
        schemas["BudgetReceiptGmailStatus"]["properties"].pop("parse_failed_reasons")
        schemas["BudgetReceiptGmailStatus"]["required"].remove("parse_failed_reasons")
        schemas["BudgetReceiptGmailSyncRequest"]["properties"].pop("retry_parse_failed")
        document["info"]["version"] = "0.46.0"
        login_responses = document["paths"]["/api/budget/receipts/device-token/login"]["post"]["responses"]
        self.assertIn("device_token_limit_reached", login_responses["409"]["description"])
        del login_responses["409"]
        document["info"]["version"] = "0.45.0"
        for operation in ("category-translation-set", "category-translation-delete", "label-translation-set",
                          "label-translation-delete", "translation-import"):
            document["paths"].pop("/api/budget/analytics/" + operation)
        for name in list(schemas):
            if name.startswith(("BudgetCategoryTranslation", "BudgetLabelTranslation", "BudgetTranslationImport")):
                schemas.pop(name)
        for schema, field in (
            ("Settings", "preferred_languages"), ("SettingsUpdate", "preferred_languages"),
            ("BudgetAnalyticsCategory", "display_name"), ("BudgetAnalyticsCategory", "translations"),
            ("BudgetAnalyticsCategorySaved", "display_name"), ("BudgetAnalyticsCategorySaved", "translations"),
            ("BudgetAnalyticsAnnotationSaved", "display_label"), ("BudgetAnalyticsAnnotation", "display_label"),
            ("BudgetAnalyticsCategoryTotal", "display_name"), ("BudgetAnalyticsCategoryTotal", "display_label"),
            ("BudgetAnalyticsSpendingLimitStatus", "display_name"),
            ("BudgetAnalyticsForecastItem", "display_name"),
            ("BudgetAnalyticsMonthlyBudgetCategorySpend", "display_name"),
            ("BudgetAnalyticsMonthlyBudgetCategorySpend", "display_label"),
            ("BudgetAnalyticsMonthlyBudgetSeriesCategory", "display_name"),
            ("BudgetAnalyticsMonthlyBudgetSeriesCategory", "display_label"),
            ("BudgetAnalyticsMonthlyBudgetCategoryLabel", "display_name"),
        ):
            schemas[schema]["properties"].pop(field)
            if field in schemas[schema].get("required", []):
                schemas[schema]["required"].remove(field)
        document["info"]["version"] = "0.44.0"
        schemas["Settings"]["description"] = (
            "GET /api/settings — the logged-in user's UI prefs. All three keys are ALWAYS present, null when\n"
            "unset (an unauthenticated / no-row request returns all-null, never an error)."
        )
        schemas["SettingsUpdate"]["description"] = (
            "POST /api/settings — a PARTIAL update: only the keys present are persisted (absent keys are left\n"
            "untouched). null clears a field. temp_scale ∈ {C,F,K}. locale ≤ 35 chars."
        )
        # 0.44.0 device login and alerts precede the translation surface.
        del document["paths"]["/api/login"]["post"]["responses"]["429"]
        for name in ("BudgetAnalyticsInboxDeviceItem", "BudgetAnalyticsInboxDeviceParams", "BudgetAnalyticsInboxDeviceRef"):
            del schemas[name]
        inbox_items = schemas["BudgetAnalyticsInbox"]["properties"]["items"]["items"]
        del inbox_items["discriminator"]["mapping"]["device_added"]
        inbox_items["oneOf"].remove({"$ref": "#/components/schemas/BudgetAnalyticsInboxDeviceItem"})
        schemas["BudgetAnalyticsInboxKeyRequest"]["properties"]["kind"]["enum"].remove("device_added")
        document["info"]["version"] = "0.42.0"
        # 0.42.0 Gmail queue/review metadata precedes the 0.41.0 category hues.
        for name, field in (
            ("BudgetReceiptSummary", "forwarded_manually"),
            ("BudgetReceiptSummary", "forwarded_sender_domain"),
            ("BudgetReceiptDetail", "forwarded_manually"),
            ("BudgetReceiptDetail", "forwarded_sender_domain"),
            ("BudgetReceiptGmailStatus", "batch_processed_count"),
            ("BudgetReceiptGmailSyncResult", "version"),
        ):
            schemas[name]["properties"].pop(field)
            if field in schemas[name].get("required", []):
                schemas[name]["required"].remove(field)
        document["info"]["version"] = "0.41.0"
        # 0.41.0 category hues.
        del document["paths"]["/api/budget/analytics/category-colors-spread"]
        for name in ("BudgetAnalyticsCategoryColorSpreadRequest", "BudgetAnalyticsCategoryColorSpreadResult"):
            del document["components"]["schemas"][name]
        for name in ("BudgetAnalyticsCategory", "BudgetAnalyticsCategorySaved",
                     "BudgetAnalyticsCategoryUpdateRequest", "BudgetAnalyticsMonthlyBudgetCategorySpend"):
            schema = document["components"]["schemas"][name]
            schema["properties"].pop("color_hue")
            if "required" in schema and "color_hue" in schema["required"]:
                schema["required"].remove("color_hue")
        for name in ("BudgetAnalyticsRule", "BudgetAnalyticsRuleSaved"):
            schema = document["components"]["schemas"][name]
            self.assertNotIn("inactive_reason", schema["required"])
            reason = schema["properties"].pop("inactive_reason")
            enums = [item for arm in reason.get("anyOf", [reason]) for item in arm.get("enum", [])]
            self.assertEqual(enums, ["rule_key_unavailable", "rule_key_rotated"])
        for schema, field in (
            ("BudgetAnalyticsRulePreviewRequest", "counterparty_account_key"),
            ("BudgetAnalyticsRule", "counterparty_account_key"),
            ("BudgetAnalyticsRuleSaved", "counterparty_account_key"),
            ("BudgetAnalyticsTransaction", "counterparty_account_key"),
            ("BudgetAnalyticsTransaction", "counterparty_account"),
        ):
            document["components"]["schemas"][schema]["properties"].pop(field)
        rule_schema = document["components"]["schemas"]["BudgetAnalyticsRulePreviewRequest"]
        rule_fields = rule_schema["properties"]["field"]
        rule_fields["enum"].remove("counterparty_account")
        rule_schema["required"].insert(4, "value")
        rule_schema["properties"]["value"]["minLength"] = 1
        document["info"]["version"] = "0.37.0"
        for path in [key for key in document["paths"] if key.startswith("/api/budget/household/")]:
            del document["paths"][path]
        for name in [key for key in document["components"]["schemas"] if key.startswith("BudgetHousehold")]:
            del document["components"]["schemas"][name]
        for path in [path for path in document["paths"] if path.startswith("/api/budget/receipts/")]:
            del document["paths"][path]
        for name in [name for name in document["components"]["schemas"] if name.startswith("BudgetReceipt")]:
            del document["components"]["schemas"][name]
        document["info"]["version"] = "0.35.0"
        # 0.35.0 one-off label is additive over 0.34.0. Remove it before that digest.
        for schema, field in (
            ("BudgetAnalyticsAnnotationRequest", "label"),
            ("BudgetAnalyticsAnnotationSaved", "label"),
            ("BudgetAnalyticsAnnotation", "label"),
            ("BudgetAnalyticsCategoryTotal", "one_off"),
            ("BudgetAnalyticsCategoryTotal", "one_off_key"),
            ("BudgetAnalyticsMonthlyBudgetSeriesCategory", "name"),
            ("BudgetAnalyticsMonthlyBudgetSeriesCategory", "one_off"),
            ("BudgetAnalyticsMonthlyBudgetSeriesCategory", "one_off_key"),
            ("BudgetAnalyticsMonthlyBudgetCategorySpend", "one_off"),
            ("BudgetAnalyticsMonthlyBudgetCategorySpend", "one_off_key"),
        ):
            properties = document["components"]["schemas"][schema]["properties"]
            properties.pop(field, None)
            required = document["components"]["schemas"][schema].get("required")
            if isinstance(required, list) and field in required:
                required.remove(field)
        document["info"]["version"] = "0.34.0"
        canonical_0_34 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_34).hexdigest(),
                         "90e6cb2e1dbf653df3b59bdaa0590740a738cb25c77f1334d3a5415662a3c6ca")
        self.assertEqual(document["info"]["version"], "0.34.0")
        # Strip the 0.34.0 category parent and compare with the published 0.33.0 document.
        for name in ("BudgetAnalyticsCategory", "BudgetAnalyticsCategorySaved",
                     "BudgetAnalyticsCategoryCreateRequest", "BudgetAnalyticsCategoryUpdateRequest"):
            schema = document["components"]["schemas"][name]
            schema.get("properties", {}).pop("parent_id", None)
            if "required" in schema:
                schema["required"] = [item for item in schema["required"] if item != "parent_id"]
                if not schema["required"]:
                    del schema["required"]
        document["info"]["version"] = "0.33.0"
        canonical_0_33 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_33).hexdigest(),
                         "bc46ebfdcb8f5d49cfa751f369b786b045a8b013e89212680b2eb6fefa2fa8e6")
        self.assertEqual(document["info"]["version"], "0.33.0")
        forecast_get = document["paths"]["/api/budget/analytics/forecast"]["get"]
        withdrawn = (
            "budget_forecast_config_conflict (0.31–0.32) wycofany w 0.33; "
            "konflikt to teraz 200 + summary.baseline_conflicts"
        )
        description_503 = forecast_get["responses"]["503"]["description"]
        self.assertIn(withdrawn, description_503)
        self.assertEqual(description_503.count("budget_forecast_config_conflict"), 1)
        self.assertNotIn("`budget_forecast_config_conflict`", description_503)
        self.assertIn("summary.baseline_conflicts", forecast_get["description"])
        self.assertNotIn("is rejected", forecast_get["description"])
        # Optional note: absent from required, unlike a strictly additive required field.
        summary = document["components"]["schemas"]["BudgetAnalyticsForecastSummary"]
        self.assertIn("baseline_conflicts", summary["properties"])
        self.assertNotIn("baseline_conflicts", summary["required"])
        del summary["properties"]["baseline_conflicts"]
        del document["components"]["schemas"]["BudgetAnalyticsForecastBaselineConflict"]
        # Restore the 0.32.0 forecast description and the withdrawn 503 wording so the
        # predecessor hash can be checked. This restoration states the removal; it does
        # not treat 0.33.0 as strictly additive.
        forecast_get["description"] = (
            "Read-only evaluation of unmarked mortgage instalments and active recurring charges from one local "
            "snapshot using the server UTC date. Matches recurring hints to individual scheduled instalments to "
            "suppress duplicate estimates. When HESTIA_BUDGET_FORECAST_CONFIG names categories, each month also "
            "includes a category_baseline estimate (confidence estimated, schedule_id null, label is the category "
            "name): the median or trimmed mean of net spending over prior complete months inside each account's "
            "coverage window, including months with no spend. The current month subtracts net spending already "
            "booked, floored at zero. A configured category already represented by an active recurring hint or an "
            "enabled mortgage schedule is rejected. An optional currency filter scopes commitments, deduplications "
            "and their summary counts. Snapshot metadata and account freshness cover all selected accounts. "
            "The estimate excludes spending limits and makes no bank requests or stored changes."
        )
        forecast_get["responses"]["503"]["description"] = (
            "Analytics storage or budget configuration unavailable (`budget_analytics_unavailable`, "
            "`budget_unavailable`, or `budget_forecast_config_conflict`)."
        )
        document["info"]["version"] = "0.32.0"
        canonical_0_32 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_32).hexdigest(),
                         "1d45cf2d6b502b8ccaaedd4cdda8f88d085724918b9b7979785cffea58cc1428")
        # Strip the pending_row_keys / pending_row_keys_truncated / transactions-by-keys additions
        # and compare with the 0.31.0 forecast contract published by master.
        coverage_props = document["components"]["schemas"]["BudgetAnalyticsMonthlyBudgetCoverage"]["properties"]
        del coverage_props["pending_row_keys"]
        del coverage_props["pending_row_keys_truncated"]
        del document["paths"]["/api/budget/analytics/transactions-by-keys"]
        del document["components"]["schemas"]["BudgetAnalyticsTransactionsByKeysRequest"]
        document["info"]["version"] = "0.31.0"
        canonical_0_31 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_31).hexdigest(),
                         "9180a43e2a4e00edeece98e9adc5f1689bf440a52e5612e90bed68400de3c782")
        # Strip the category-baseline addition and compare with the 0.30.0 forecast contract.
        forecast_get = document["paths"]["/api/budget/analytics/forecast"]["get"]
        forecast_get["description"] = (
            "Read-only evaluation of unmarked mortgage instalments and active recurring charges from one local "
            "snapshot using the server UTC date. Matches recurring hints to individual scheduled instalments to "
            "suppress duplicate estimates. An optional currency filter scopes commitments, deduplications and "
            "their summary counts. Snapshot metadata and account freshness cover all selected accounts. "
            "The estimate excludes spending limits and makes no bank requests or stored changes."
        )
        forecast_get["responses"]["413"]["description"] = (
            "Forecast limit exceeded (>100,000 selected rows, >100 schedules, >1,200 paid marks per schedule, "
            ">200 active currency-filtered hints, >3,600 projected items, or >4 MiB UTF-8 JSON payload); "
            "zero partial totals returned."
        )
        forecast_get["responses"]["503"]["description"] = (
            "Analytics storage or budget configuration unavailable (`budget_analytics_unavailable` or "
            "`budget_unavailable`)."
        )
        item_properties = document["components"]["schemas"]["BudgetAnalyticsForecastItem"]["properties"]
        item_properties["source"]["enum"] = ["mortgage", "recurring"]
        item_properties["confidence"]["enum"] = ["scheduled", "high", "medium"]
        document["info"]["version"] = "0.30.0"
        canonical_0_30 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_30).hexdigest(),
                         "896148e8965fdf4d10e9433f4b0145d2b440db22f3e98ae6a6f2f685d78d4e9b")
        # Strip the batch addition and compare with the 0.29.0 monthly-budget contract.
        for path in ("/api/budget/analytics/rule-batch-preview", "/api/budget/analytics/rule-batch-save"):
            del document["paths"][path]
        for name in ("BudgetAnalyticsRuleBatchPreviewRequest", "BudgetAnalyticsRuleBatchSaveRequest",
                     "BudgetAnalyticsBatchPreview", "BudgetAnalyticsBatchPreviewResult",
                     "BudgetAnalyticsRuleBatch", "BudgetAnalyticsRuleBatchResult"):
            del document["components"]["schemas"][name]
        document["info"]["version"] = "0.29.0"
        canonical_0_29 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_29).hexdigest(),
                         "a4cbedec9290daf19844d81638d2b26aaba3a58b93e74584bf0d29c5f5191b4a")
        del document["paths"]["/api/budget/analytics/monthly-budget/charts"]
        for suffix in ("DailyPoint", "SeriesCategory", "SeriesMonth", "CategoryLabel", "Series", "Charts"):
            del document["components"]["schemas"]["BudgetAnalyticsMonthlyBudget" + suffix]
        document["info"]["version"] = "0.28.0"
        canonical_0_28 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_28).hexdigest(),
                         "c5bcae67df899fd1ad3a8527b17244aef0251a65e7b7e4d115b7a6e4e6e832fd")

        del document["components"]["schemas"]["BudgetAnalyticsMonthlyBudgetConfiguration"]["properties"]["income_window"]
        del document["components"]["schemas"]["BudgetAnalyticsMonthlyBudgetIncomeWindow"]
        document["info"]["version"] = "0.27.0"
        canonical_0_27 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_27).hexdigest(),
                         "dc5ab818460475a849a90f91b9b312a7ca5fcf68f5ad8286318b149462f0aab0")

        document["info"]["version"] = "0.26.0"
        del document["paths"]["/api/budget/analytics/monthly-budget"]
        for suffix in ("", "Configuration", "Coverage", "Summary", "ExpectedIncome", "ExpectedIncomeItem",
                       "Ratio", "Pace", "CategoryLimit", "CategorySpend", "PassThrough", "CardExposure"):
            del document["components"]["schemas"]["BudgetAnalyticsMonthlyBudget" + suffix]

        # SHA-256 of canonical JSON parsed from 1808d5d:docs/api/openapi.json.
        # Canonicalization ignores object key order and whitespace while preserving operation and schema content.
        canonical_0_26 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_26).hexdigest(),
                         "cae094d3d4ba1fd5d4b56bef41997c85ced29d927f9d4d7fd44b51b91cbc37a6")

        document["info"]["version"] = "0.25.0"
        del document["paths"]["/api/budget/analytics/forecast"]
        for suffix in ("", "Summary", "CurrencyTotal", "Deduplication", "Month", "Item"):
            del document["components"]["schemas"]["BudgetAnalyticsForecast" + suffix]
        canonical_0_25 = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical_0_25).hexdigest(),
                         "80a427bb64b7d1eb9f7f84138e14ea97c78b0b2ab5b5c0e0165a61d6453db4b5")

    def test_openapi_is_well_formed_3_1(self):
        doc = api_contract.build_openapi()
        self.assertEqual(doc["openapi"], "3.1.0")
        self.assertEqual(doc["info"]["version"], api_contract.CONTRACT_VERSION)
        schemas = doc["components"]["schemas"]
        for name in ("ControlSwitch", "ControlLevel", "ControlCover", "ControlThermostat",
                     "ControlThermostatPower", "ControlSuccess", "ControlError"):
            self.assertIn(name, schemas)
        # every oneOf branch resolves to a defined schema
        for ref in schemas["ControlRequest"]["oneOf"]:
            self.assertIn(ref["$ref"].rsplit("/", 1)[-1], schemas)

    def test_device_picker_openapi_reuses_browser_dtos_and_declares_negotiation(self):
        document = api_contract.build_openapi()
        paths = document["paths"]
        browser = paths["/api/budget/receipts/transaction-search"]["post"]
        operations = paths["/api/budget/receipts/device-token/transaction-search"]
        self.assertEqual(set(operations), {"post"})
        device = operations["post"]
        self.assertEqual(device["x-required-permission"], "budget.receipts.match")
        self.assertEqual(device["requestBody"], browser["requestBody"])
        self.assertEqual(device["responses"]["200"], browser["responses"]["200"])
        header, = device["parameters"]
        self.assertEqual((header["name"], header["in"], header["required"]),
                         ("X-Hestia-Contract-Version", "header", True))
        self.assertIn("0.71.0", header["description"])
        shared_limit = paths["/api/budget/receipts/detail"]["get"]["responses"]["429"]
        self.assertEqual(device["responses"]["429"], shared_limit)
        self.assertIn("Retry-After", shared_limit["headers"])
        confirm_header, = paths["/api/budget/receipts/confirm"]["post"]["parameters"]
        self.assertIn("link.transaction_id from 0.71.0", confirm_header["description"])
        feature_header, = paths["/api/auth/features"]["get"]["parameters"]
        self.assertEqual((feature_header["name"], feature_header["in"], feature_header["required"]),
                         ("X-Hestia-Contract-Version", "header", False))
        features = document["components"]["schemas"]["AuthFeatures"]
        self.assertEqual(features["properties"]["receipt_device_transaction_search"]["type"], "boolean")
        self.assertNotIn("receipt_device_transaction_search", features["required"])
        ts_path = Path(__file__).resolve().parent.parent / "ui" / "src" / "api" / "openapi.ts"
        ts_text = ts_path.read_text(encoding="utf-8")
        self.assertIn('"/api/budget/receipts/device-token/transaction-search":', ts_text)
        self.assertIn("receipt_device_transaction_search?: boolean;", ts_text)

    def test_device_evidence_openapi_declares_negotiation_and_shared_limit(self):
        document = api_contract.build_openapi()
        paths = document["paths"]
        attach = paths["/api/budget/receipts/attach-evidence"]["post"]
        detail = paths["/api/budget/receipts/detail"]["get"]
        header, = attach["parameters"]
        self.assertEqual((header["name"], header["in"], header["required"]),
                         ("X-Hestia-Contract-Version", "header", True))
        self.assertIn("0.69.0", header["description"])
        self.assertIn("0.74.0", header["description"])
        self.assertIn("budget.receipts.match", attach["responses"]["403"]["description"])
        self.assertIn("budget.receipts.match", detail["description"])
        self.assertEqual(attach["responses"]["429"], detail["responses"]["429"])
        feature_header, = paths["/api/auth/features"]["get"]["parameters"]
        self.assertIn("receipt_device_evidence from 0.74.0", feature_header["description"])
        capabilities = document["components"]["schemas"]["AuthFeatures"]
        self.assertEqual(capabilities["properties"]["receipt_device_evidence"]["type"], "boolean")
        self.assertNotIn("receipt_device_evidence", capabilities["required"])
        ts_path = Path(__file__).resolve().parent.parent / "ui" / "src" / "api" / "openapi.ts"
        self.assertIn("receipt_device_evidence?: boolean;", ts_path.read_text(encoding="utf-8"))

    def test_control_op_paths_and_responses_match_the_handler(self):
        post = api_contract.build_openapi()["paths"]["/api/control"]["post"]
        # the handler returns {ok, sent}/200 on success and {ok, error} on 400 (malformed) / 503 (device)
        self.assertEqual(post["responses"]["200"]["content"]["application/json"]["schema"],
                         {"$ref": "#/components/schemas/ControlSuccess"})
        for code in ("400", "503"):
            self.assertEqual(post["responses"][code]["content"]["application/json"]["schema"],
                             {"$ref": "#/components/schemas/ControlError"})
        self.assertEqual(set(post["responses"]), {"200", "400", "503"})

    def test_discriminator_mapping_covers_every_op(self):
        disc = api_contract.build_openapi()["components"]["schemas"]["ControlRequest"]["discriminator"]
        self.assertEqual(disc["propertyName"], "op")
        # each wire op value maps to a defined schema (tooling needs the explicit mapping)
        self.assertEqual(set(disc["mapping"]), {"switch", "level", "cover", "thermostat", "thermostat_power"})
        schemas = api_contract.build_openapi()["components"]["schemas"]
        for target in disc["mapping"].values():
            self.assertIn(target.rsplit("/", 1)[-1], schemas)

    def test_numeric_bounds_emit_standard_json_schema(self):
        schemas = api_contract.build_openapi()["components"]["schemas"]
        node = schemas["ControlSwitch"]["properties"]["node"]
        self.assertEqual((node["minimum"], node["maximum"]), (0, 255))
        # celsius is int|float; the bounds live on each anyOf arm as standard minimum/maximum (not ge/le)
        for arm in schemas["ControlThermostat"]["properties"]["celsius"]["anyOf"]:
            self.assertEqual((arm["minimum"], arm["maximum"]), (4, 28))

    def test_optional_endpoint_is_omittable_without_a_null_default(self):
        endpoint = api_contract.build_openapi()["components"]["schemas"]["ControlSwitch"]
        # optional (not in `required`) but NO leaked `default: null` (the server rejects explicit null)
        self.assertNotIn("endpoint", endpoint.get("required", []))
        self.assertNotIn("default", endpoint["properties"]["endpoint"])
        self.assertEqual(
            (endpoint["properties"]["endpoint"]["minimum"], endpoint["properties"]["endpoint"]["maximum"]),
            (1, 2),
        )

    def test_write_openapi_roundtrips(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "sub" / "openapi.json"  # parent created on demand
            api_contract.write_openapi(path)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), api_contract.build_openapi())
            self.assertTrue(path.read_text(encoding="utf-8").endswith("\n"))


class ControlContractBindingTests(unittest.TestCase):
    """The DTO and ``_validate_control_payload`` must agree on EVERY case — valid and invalid."""

    VALID = [
        {"op": "switch", "node": 0, "on": True},
        {"op": "switch", "node": 255, "on": False},
        {"op": "switch", "node": 14, "on": True, "endpoint": 1},
        {"op": "switch", "node": 14, "on": True, "endpoint": 2},
        {"op": "thermostat_power", "node": 9, "on": False},
        {"op": "level", "node": 1, "value": 0},
        {"op": "level", "node": 1, "value": 99},
        {"op": "cover", "node": 4, "value": 50},
        {"op": "thermostat", "node": 9, "celsius": 4},
        {"op": "thermostat", "node": 9, "celsius": 28},
        {"op": "thermostat", "node": 9, "celsius": 21.5},
    ]
    INVALID = [
        {"op": "switch", "node": 14, "on": "yes"},          # on not a bool
        {"op": "switch", "node": True, "on": True},          # bool node (True == 1, but rejected)
        {"op": "switch", "node": -1, "on": True},            # node below range
        {"op": "switch", "node": 256, "on": True},           # node above range
        {"op": "switch", "node": 14, "on": True, "endpoint": 3},   # endpoint not 1/2
        {"op": "switch", "node": 14, "on": True, "endpoint": None},  # present-but-null endpoint
        {"op": "switch", "node": 14, "on": True, "endpoint": 1.0},  # float, not int
        {"op": "switch", "node": 14, "on": True, "extra": 1},      # unknown field
        {"op": "level", "node": 1, "value": 100},            # value above range
        {"op": "level", "node": 1},                          # missing value
        {"op": "thermostat", "node": 9, "celsius": 3},       # below 4
        {"op": "thermostat", "node": 9, "celsius": 29},      # above 28
        {"op": "thermostat", "node": 9, "celsius": True},    # bool, not a number
        {"op": "raw", "node": 1},                            # not a control op
        {"op": "lights", "node": 1, "on": True},             # not a control op
        "not-an-object",                                     # not even a dict
    ]

    def test_valid_payloads_accepted_by_both(self):
        for payload in self.VALID:
            self.assertIsNone(_validate_control_payload(payload), f"validator rejected {payload}")
            self.assertTrue(_dto_accepts(payload), f"DTO rejected {payload}")

    def test_invalid_payloads_rejected_by_both(self):
        for payload in self.INVALID:
            self.assertIsNotNone(_validate_control_payload(payload), f"validator accepted {payload}")
            self.assertFalse(_dto_accepts(payload), f"DTO accepted {payload}")

    def test_response_envelope_shapes(self):
        self.assertEqual(api_contract.ControlSuccess(ok=True, sent="ab12").model_dump(),
                         {"ok": True, "sent": "ab12"})
        self.assertEqual(api_contract.ControlError(ok=False, error="no device connected").model_dump(),
                         {"ok": False, "error": "no device connected"})


if __name__ == "__main__":
    unittest.main()


class ReadShapeContractTests(unittest.TestCase):
    """Each read DTO must accept the REAL handler output (drift gate — extra=forbid fails on a new field)."""

    def test_globals_matches_real_output(self):
        _wire(api_contract.Globals, globals_snapshot(State()))  # all-null (pollers off, battery_warn off)
        _wire(api_contract.Globals, globals_snapshot(State(), battery_warn=True))  # battery_warn on
        _wire(api_contract.Globals, globals_snapshot(State(), include_crib_extras=False))  # pre-0.62 shape
        st = State()
        st.crib_temp, st.crib_humidity, st.crib_battery_ok = 21.0, 48.0, True
        st.outdoor_temp, st.outdoor_humidity = 14.5, 56.0
        g_no_batt = _wire(api_contract.Globals, globals_snapshot(st, battery_warn=False))
        self.assertEqual((g_no_batt.crib_temp, g_no_batt.crib_humidity, g_no_batt.crib_battery_ok),
                         (21.0, 48.0, None))
        g = _wire(api_contract.Globals, globals_snapshot(st, battery_warn=True))
        self.assertEqual((g.crib_temp, g.crib_humidity, g.crib_battery_ok, g.outdoor_temp, g.outdoor_humidity),
                         (21.0, 48.0, True, 14.5, 56.0))
        g_old = _wire(api_contract.Globals, globals_snapshot(st, include_crib_extras=False))
        self.assertIsNone(g_old.crib_humidity)
        self.assertIsNone(g_old.crib_battery_ok)

    def test_summary_matches_real_output(self):
        s = _summary({"1": {"confidence": "confirmed", "type": "light"},
                      "2": {"confidence": "high", "type": "unknown"}})
        m = _wire(api_contract.Summary, s)
        self.assertEqual((m.total, m.confirmed, m.unknown), (2, 1, 1))

    def test_rule_vocab_matches_real_output(self):
        raw = rule_vocab()
        # Pin all 8 keys and types strictly decoded by released native clients (APIClient.swift).
        required_native_types = {
            "trigger_types": list,
            "state_fields": dict,
            "cmp_ops": list,
            "frame_action_ops": list,
            "modes": list,
            "sun_events": list,
            "presence_events": list,
            "condition_types": list,
        }
        for key, expected_type in required_native_types.items():
            self.assertIn(key, raw)
            self.assertIsInstance(raw[key], expected_type)
        rv = _wire(api_contract.RuleVocab, raw)
        self.assertIn("time_window", rv.condition_types)
        self.assertIn("household", rv.condition_types)
        self.assertIn("household", rv.trigger_types)
        self.assertEqual(rv.household_states, ["occupied", "empty"])
        self.assertEqual(rv.household_trigger_states, ["occupied", "empty", "any"])

    def test_device_info_matches_real_discovery_entry(self):
        # minimal: an unseen node with no registry labels — every live field null, no name/room
        _wire(api_contract.DeviceInfo, _discovery_entry(SimpleNamespace(state=State()), 5, {}, {}))
        # fully populated: live state + a multi-gang's int endpoint keys (→ strings on the wire) + labels
        st = State()
        st.levels[5], st.switches[5], st.temperature[5], st.plug_w[5] = 50, True, 21.5, 12.0
        st.gang[5] = {1: True, 2: False}
        cls = {"power": "mains", "type": "light", "confidence": "high", "battery": None}
        reg = {"last_seen": "2026-06-06T00:00:00Z", "name": "Lamp", "room": "Hall",
               "endpoint_names": {"1": "L", "2": "R"}}
        d = _wire(api_contract.DeviceInfo, _discovery_entry(SimpleNamespace(state=st), 5, cls, reg))
        self.assertEqual(d.endpoints, {"1": True, "2": False})  # int gang keys serialized to strings
        self.assertEqual((d.name, d.room, d.level, d.temperature), ("Lamp", "Hall", 50, 21.5))

    def test_device_info_admits_null_confidence_from_a_legacy_registry_node(self):
        # a hand-edited/legacy registry node with a `type` but no `confidence` surfaces confidence=null
        entry = _discovery_entry(SimpleNamespace(state=State()), 7, {}, {"type": "light"})
        self.assertIsNone(entry["confidence"])
        self.assertIsNone(_wire(api_contract.DeviceInfo, entry).confidence)

    def test_always_present_fields_are_required_not_optional(self):
        # the backend ALWAYS emits these keys (null when unseen) — a MISSING key is drift and must fail
        with self.assertRaises(ValueError):
            api_contract.Globals.model_validate({"crib_temp": None, "outdoor_temp": None})  # missing humidity
        with self.assertRaises(ValueError):
            api_contract.KlimaState.model_validate({"power": True, "mode": "cool"})          # missing temp

    def test_optional_labels_are_omittable_non_null_no_default(self):
        di = api_contract.build_openapi()["components"]["schemas"]["DeviceInfo"]
        for label in ("name", "room", "endpoint_names"):
            self.assertNotIn(label, di.get("required", []))              # optional (absent ok)
            self.assertNotIn("default", di["properties"][label])         # no leaked default:null
        # present-but-null is rejected (the type is non-nullable when present → generated `name?: string`)
        device = _min_device() | {"name": None}
        with self.assertRaises(ValueError):
            api_contract.DeviceInfo.model_validate(device)

    def test_klima_state_shape(self):
        _wire(api_contract.KlimaState, {"power": True, "mode": "cool", "temp": 22})
        _wire(api_contract.KlimaState, {"power": False, "mode": None, "temp": None})

    def test_klima_and_ir_buttons_match_real_constants(self):
        from hestia.proxy import IR_BUTTONS, KLIMA
        _wire(api_contract.Klima, KLIMA)             # the deployed klima.ir map (or {})
        _wire(api_contract.Klima, {})                # empty when no klima.ir — every field optional
        _wire(api_contract.Klima, {"file": "/x.ir", "modes": {"cool": [18, 22]},
                                   "power_on": {"cool": [22]}, "presets": ["off"]})
        for button in IR_BUTTONS:
            _wire(api_contract.IrButton, button)
        _wire(api_contract.IrButton, {"label": "TV", "file": "/tv.ir", "button": "power"})

    def test_discovery_envelope_matches_assembled_real_pieces(self):
        from hestia.proxy import IR_BUTTONS, KLIMA
        st = State()
        st.switches[5] = True
        cls = {"type": "light", "confidence": "high", "power": "mains", "battery": None}
        devices = {"5": _discovery_entry(SimpleNamespace(state=st), 5, cls, {})}
        payload = {
            "devices": devices, "summary": _summary(devices), "globals": globals_snapshot(State()),
            "ir_buttons": IR_BUTTONS, "klima": KLIMA, "klima_state": None, "rule_vocab": rule_vocab(),
            "mode": "standalone", "target_mode": "standalone", "env_override": None,
        }
        d = _wire(api_contract.Discovery, payload)
        self.assertEqual(list(d.devices), ["5"])
        legacy_vocab = rule_vocab(include_household=False)
        self.assertEqual(len(legacy_vocab), 8)
        self.assertNotIn("household", legacy_vocab["trigger_types"])
        self.assertNotIn("household", legacy_vocab["condition_types"])
        _wire(api_contract.RuleVocab, legacy_vocab)
        # a missing envelope key is drift → must fail (every key is required)
        missing_mode = {k: v for k, v in payload.items() if k != "mode"}
        with self.assertRaises(ValueError):
            api_contract.Discovery.model_validate(missing_mode)

    def test_read_models_forbid_unknown_fields(self):
        # extra=forbid is the drift sentinel: a new backend field must fail until the DTO adds it
        with self.assertRaises(ValueError):
            api_contract.Globals.model_validate({"crib_temp": None, "surprise": 1})

    def test_read_schemas_present_in_openapi(self):
        schemas = api_contract.build_openapi()["components"]["schemas"]
        for name in ("DeviceInfo", "Globals", "Summary", "RuleVocab", "KlimaState"):
            self.assertIn(name, schemas)
            # Tolerant reader (#89): no additionalProperties:false on anything a client DECODES —
            # the PYTHON models still forbid unknowns, which is what the binding tests lean on.
            self.assertNotIn("additionalProperties", schemas[name])


class AuthContractTests(unittest.TestCase):
    def test_auth_request_response_shapes_validate(self):
        api_contract.LoginRequest.model_validate({"user": "x", "password": "y"})
        api_contract.LoginRequest.model_validate({"user": "x", "password": "y", "bearer": True})
        api_contract.LoginSuccess.model_validate({"ok": True, "user": "x"})              # token optional
        api_contract.LoginSuccess.model_validate({"ok": True, "user": "x", "token": "t"})
        api_contract.WhoAmI.model_validate({"user": None, "role": None})                 # auth off → nulls
        api_contract.WhoAmI.model_validate({"user": "x", "role": "admin"})
        api_contract.OkResult.model_validate({"ok": True})

    def test_login_token_is_optional_no_default(self):
        ls = api_contract.build_openapi()["components"]["schemas"]["LoginSuccess"]
        self.assertNotIn("token", ls.get("required", []))   # present only when bearer requested
        self.assertNotIn("default", ls["properties"]["token"])

    def test_whoami_fields_required_even_when_null(self):
        with self.assertRaises(ValueError):
            api_contract.WhoAmI.model_validate({"user": "x"})   # role is required (nullable), not optional

    def test_auth_paths_present(self):
        paths = api_contract.build_openapi()["paths"]
        for p in ("/api/login", "/api/logout", "/api/whoami"):
            self.assertIn(p, paths)


class CommandContractTests(unittest.TestCase):
    def test_ir_request(self):
        api_contract.IrRequest.model_validate({"file": "/x.ir", "button": "power"})
        for bad in ({"file": "", "button": "p"}, {"file": "/x.ir"}, {"file": "/x.ir", "button": "p", "x": 1}):
            with self.assertRaises(ValueError):
                api_contract.IrRequest.model_validate(bad)

    def test_scene_request_literals_match_the_handler(self):
        from hestia.web import _SCENE_NAMES
        from typing import get_args
        lit = api_contract.SceneRequest.model_fields["op"].annotation
        self.assertEqual(set(get_args(lit)), set(_SCENE_NAMES))   # contract ≡ handler allowlist
        for op in _SCENE_NAMES:
            api_contract.SceneRequest.model_validate({"op": op})
        with self.assertRaises(ValueError):
            api_contract.SceneRequest.model_validate({"op": "nope"})

    def test_scene_request_blinds_set_value_bounds(self):
        # `value` is the wire `cover` position 0-99 for blinds_set; optional (absent for the on/off scenes).
        api_contract.SceneRequest.model_validate({"op": "blinds_set", "value": 0})
        api_contract.SceneRequest.model_validate({"op": "blinds_set", "value": 99})
        api_contract.SceneRequest.model_validate({"op": "blinds_up"})            # no value → fine
        for bad in (-1, 100):                                                    # 100 is now out of range
            with self.assertRaises(ValueError):
                api_contract.SceneRequest.model_validate({"op": "blinds_set", "value": bad})

    def test_scene_result(self):
        api_contract.SceneResult.model_validate({"ok": True, "sent": 3, "total": 4})

    def test_command_paths_present(self):
        doc = api_contract.build_openapi()
        paths = doc["paths"]
        self.assertIn("/api/ir", paths)
        self.assertIn("/api/scene", paths)
        # IR success is {ok:true} (OkResult), NOT control's {ok,sent} (ControlSuccess)
        self.assertEqual(paths["/api/ir"]["post"]["responses"]["200"]["content"]["application/json"]["schema"],
                         {"$ref": "#/components/schemas/OkResult"})


class RegistrySettingsContractTests(unittest.TestCase):
    def test_settings_matches_real_empty_default(self):
        from hestia.web import _EMPTY_SETTINGS
        api_contract.Settings.model_validate(_EMPTY_SETTINGS)                 # the real all-null default
        api_contract.Settings.model_validate({"locale": "pl", "temp_scale": "C", "theme": "warm"})
        api_contract.Settings.model_validate({"locale": "pl", "temp_scale": "C", "theme": "warm",
                                              "preferred_languages": ["pl", "en"]})
        with self.assertRaises(ValueError):                                   # required UI keys remain required
            api_contract.Settings.model_validate({"locale": None, "temp_scale": None})

    def test_settings_update_is_partial_with_scale_enum(self):
        api_contract.SettingsUpdate.model_validate({})                        # empty partial is valid
        api_contract.SettingsUpdate.model_validate({"theme": "dark"})
        api_contract.SettingsUpdate.model_validate({"locale": None, "temp_scale": "F"})
        with self.assertRaises(ValueError):
            api_contract.SettingsUpdate.model_validate({"temp_scale": "X"})   # not C/F/K

    def test_name_request(self):
        api_contract.NameRequest.model_validate({"node": 14, "name": "Lamp", "room": "Hall"})
        api_contract.NameRequest.model_validate({"node": 1, "room": None})    # null clears
        api_contract.NameRequest.model_validate({"node": 1, "type": "thermostat"})
        for bad in ({"node": 1, "type": "nope"}, {"node": 1, "name": "x", "zzz": 1}, {"name": "x"}):
            with self.assertRaises(ValueError):
                api_contract.NameRequest.model_validate(bad)                  # bad type / unknown field / node missing

    def test_room_icon_request(self):
        api_contract.RoomIconRequest.model_validate({"room": "Salon", "icon": "\U0001f6cb"})
        api_contract.RoomIconRequest.model_validate({"room": "Salon", "icon": ""})   # "" clears
        with self.assertRaises(ValueError):
            api_contract.RoomIconRequest.model_validate({"room": "Salon"})           # icon required

    def test_command_paths_present(self):
        paths = api_contract.build_openapi()["paths"]
        for p in ("/api/name", "/api/settings", "/api/rooms/icons"):
            self.assertIn(p, paths)
        # name's save-failure is 500, not 503 (it omits fail_status)
        self.assertIn("500", paths["/api/name"]["post"]["responses"])
        # room-icons GET is a bare string→string map (no envelope)
        self.assertEqual(
            paths["/api/rooms/icons"]["get"]["responses"]["200"]["content"]["application/json"]["schema"],
            {"type": "object", "additionalProperties": {"type": "string"}})


class RoleAndBindingContractTests(unittest.TestCase):
    """x-required-role on every operation must match the real server floor; the request DTOs must agree
    with the authoritative validators on the field rules."""

    def test_x_required_role_matches_the_server(self):
        from hestia import web
        for path, ops in api_contract.build_openapi()["paths"].items():
            for method, op in ops.items():
                m = method.upper()
                # symmetric: derive the truth from the server, compare to the contract's claim — so a
                # public route mislabelled with a role (or vice-versa) fails, not just a wrong floor.
                expected = "public" if web._is_public_route(m, path) else web._required_role(m, path)
                self.assertEqual(op["x-required-role"], expected, f"{m} {path}")

    def test_x_required_permission_matches_the_server_catalog(self):
        from hestia import web
        for path, ops in api_contract.build_openapi()["paths"].items():
            for method, op in ops.items():
                upper = method.upper()
                expected = "public" if web._is_public_route(upper, path) else web._required_permission(upper, path)
                self.assertEqual(op["x-required-permission"], expected, f"{upper} {path}")

    def test_pr2_discovery_contract_shapes(self):
        paths = api_contract.build_openapi()["paths"]
        self.assertEqual(paths["/api/auth/features"]["get"]["x-required-permission"], "public")
        self.assertEqual(
            paths["/api/me/capabilities"]["get"]["x-required-permission"], "authenticated",
        )
        self.assertGreaterEqual(
            tuple(int(part) for part in api_contract.CONTRACT_VERSION.split(".")), (0, 50, 0),
        )
        self.assertEqual(paths["/api/auth/qr-redeem"]["post"]["x-required-role"], "public")
        self.assertEqual(paths["/api/auth/device-token"]["post"]["x-required-permission"], "authenticated")
        self.assertEqual(paths["/api/users/grants"]["post"]["x-required-permission"], "system.manage_users")
        capabilities = api_contract.MeCapabilities.model_validate({
            "user": "viewer", "actor_tag": "A" * 43, "installation_permissions": ["ioc.view"], "own_budget": None,
            "delegated_receipts": None, "household_available": True,
        })
        self.assertEqual(capabilities.actor_tag, "A" * 43)
        self.assertIsNone(capabilities.own_budget)
        features = api_contract.AuthFeatures.model_validate({
            "auth_contract": 2, "features": ["capabilities"], "qr_origin": None,
        })
        self.assertEqual(features.features, ["capabilities"])

    def test_settings_update_agrees_with_validator(self):
        from hestia.web import _settings_error
        for body in ({}, {"theme": "dark"}, {"temp_scale": "C"}, {"locale": None}, {"locale": "pl-PL"},
                     {"temp_scale": "X"}, {"locale": "x" * 36}, {"theme": 123}, {"temp_scale": 1}):
            backend_ok = _settings_error(body) is None
            try:
                api_contract.SettingsUpdate.model_validate(body)
                dto_ok = True
            except ValueError:
                dto_ok = False
            self.assertEqual(backend_ok, dto_ok, f"settings disagree on {body}")

    def test_room_icon_agrees_with_validator(self):
        from hestia.web import _room_icon_error
        for body in ({"room": "S", "icon": "x"}, {"room": "S", "icon": ""}, {"room": "S"},
                     {"room": "x" * 65, "icon": "a"}, {"room": "S", "icon": "x" * 17}, {"icon": "a"},
                     {"room": 1, "icon": "a"}):
            backend_ok = _room_icon_error(body) is None
            try:
                api_contract.RoomIconRequest.model_validate(body)
                dto_ok = True
            except ValueError:
                dto_ok = False
            self.assertEqual(backend_ok, dto_ok, f"room-icon disagree on {body}")

    def test_name_type_literals_match_device_types(self):
        from hestia.web import _TYPES
        for t in _TYPES:
            api_contract.NameRequest.model_validate({"node": 1, "type": t})
        with self.assertRaises(ValueError):
            api_contract.NameRequest.model_validate({"node": 1, "type": "bogus"})

    def test_whole_home_request_agrees_with_validator(self):
        from hestia.web import _whole_home_error
        for body in ({"node": 1, "exclude": True}, {"node": 1, "exclude": False},
                     {"node": 1, "exclude": 1}, {"node": 1}, {"exclude": True},
                     {"node": 300, "exclude": True}, {"node": 1, "exclude": True, "zzz": 1},
                     # per-gang: ep 1/2 (or explicit null) ok; 0/3/str/bool rejected
                     {"node": 1, "exclude": True, "ep": 1}, {"node": 1, "exclude": True, "ep": 2},
                     {"node": 1, "exclude": True, "ep": None}, {"node": 1, "exclude": True, "ep": 0},
                     {"node": 1, "exclude": True, "ep": 3}, {"node": 1, "exclude": True, "ep": "x"},
                     {"node": 1, "exclude": True, "ep": True}):
            backend_ok = _whole_home_error(body) is None
            try:
                api_contract.WholeHomeRequest.model_validate(body)
                dto_ok = True
            except ValueError:
                dto_ok = False
            self.assertEqual(backend_ok, dto_ok, f"whole-home disagree on {body}")

    def test_whole_home_config_shape(self):
        api_contract.WholeHomeConfig.model_validate({"excluded_nodes": [], "excluded_endpoints": {}})
        api_contract.WholeHomeConfig.model_validate(
            {"excluded_nodes": [2, 14], "excluded_endpoints": {"7": [2]}})
        for bad in ({"excluded_nodes": [2]},                                   # endpoints key required
                    {"excluded_nodes": [2], "excluded_endpoints": {}, "extra": 1}):
            with self.assertRaises(ValueError):
                api_contract.WholeHomeConfig.model_validate(bad)

    def test_assistant_device_request_agrees_with_validator(self):
        from hestia.web import _assistant_set_error
        cases = (
            {"target": 5, "allowed": True},
            {"target": "klima", "allowed": False},
            {"target": 5, "multi_channel": True},
            {"target": 5, "allowed": False, "multi_channel": False},
            {"target": 5, "channel_mode": "one"},
            {"target": 5, "channel_mode": "two"},
            {"target": 5, "channel_mode": "unknown"},
            {"target": 5, "allowed": True, "channel_mode": "one"},
            {"target": 5, "channel_mode": "three"},
            {"target": 5, "channel_mode": None},
            {"target": 5, "allowed": None, "channel_mode": "one"},
            {"target": 5, "multi_channel": True, "channel_mode": "two"},
            {"target": "klima", "channel_mode": "one"},
            {"target": 5},
            {"target": "klima", "multi_channel": True},
            {"target": "klima", "multi_channel": False},
            {"target": 5, "allowed": None},
            {"target": 5, "multi_channel": None},
            {"target": 5, "allowed": None, "multi_channel": True},
            {"target": 5, "allowed": 1},
            {"target": 5, "multi_channel": 1},
            {"target": 256, "allowed": True},
            {"target": "tv", "allowed": True},
            {"target": 5, "allowed": True, "extra": 1},
        )
        for body in cases:
            backend_ok = _assistant_set_error(body, allow_multi_channel=True) is None
            try:
                api_contract.AssistantDeviceRequest.model_validate(body)
                dto_ok = True
            except ValueError:
                dto_ok = False
            self.assertEqual(backend_ok, dto_ok, f"assistant-devices disagree on {body}")


class TolerantResponseContractTests(unittest.TestCase):
    """Response schemas must be TOLERANT READERS (the #122 Vesta lesson: a strict generated decoder
    turns an additive response field into a client crash). additionalProperties:false may appear in
    the emitted artifact ONLY on request-side schemas, never on anything a client decodes."""

    REQUEST_ONLY = {
        "InactiveRequest",
        "AssistantDeviceRequest",
        "BudgetAnalyticsCategoryCreateRequest", "BudgetAnalyticsCategoryUpdateRequest",
        "BudgetCategoryTranslationSetRequest", "BudgetCategoryTranslationDeleteRequest",
        "BudgetLabelTranslationSetRequest", "BudgetLabelTranslationDeleteRequest",
        "BudgetCategoryTranslationImportEntry", "BudgetLabelTranslationImportEntry", "BudgetTranslationImportRequest",
        "BudgetAnalyticsAnnotationRequest", "BudgetAnalyticsRulePreviewRequest", "BudgetAnalyticsRuleSaveRequest",
        "BudgetAnalyticsCategoryColorSpreadRequest",
        "BudgetAnalyticsRuleBatchPreviewRequest", "BudgetAnalyticsRuleBatchSaveRequest",
        "BudgetAnalyticsTransferDecisionRequest", "BudgetAnalyticsLegRequest",
        "BudgetAnalyticsSpendingLimitSaveRequest", "BudgetAnalyticsMortgageSaveRequest",
        "BudgetAnalyticsMortgagePaymentSetRequest", "BudgetAnalyticsMonthSettledRequest",
        "BudgetAnalyticsMonthSettledExpected",
        "BudgetAnalyticsInboxKeyRequest",
        "BudgetAnalyticsInboxMarkRequest", "BudgetAnalyticsTransactionsByKeysRequest",
        "BudgetAnalyticsQuarantineBatchRequest",
        "BudgetReceiptParseTextRequest", "BudgetReceiptConfirmRequest", "BudgetReceiptBulkPreviewRequest",
        "BudgetReceiptLineInput", "BudgetReceiptLinkRequest", "BudgetReceiptListRequest",
        "BudgetReceiptSearchRequest", "BudgetReceiptDeleteRequest",
        "BudgetReceiptManualLinkRequest", "BudgetReceiptTransactionSearchRequest",
        "BudgetReceiptGroupCandidatesRequest", "BudgetReceiptGroupMemberInput", "BudgetReceiptAttachEvidenceRequest",
        "BudgetReceiptGroupLinkRequest", "BudgetReceiptGroupUnlinkRequest",
        "BudgetReceiptDeviceBrowserRequest", "BudgetReceiptDeviceRedeemRequest",
        "BudgetReceiptDeviceRevokeRequest", "BudgetReceiptDeviceCancelRequest", "BudgetReceiptDeviceLoginRequest",
        "BudgetReceiptGmailGrantRequest", "BudgetReceiptGmailRevokeRequest", "BudgetReceiptGmailSyncRequest",
        "BudgetPayslipParseTextRequest", "BudgetPayslipParsePdfRequest", "BudgetPayslipComponentInput",
        "BudgetPayslipConfirmRequest",
        "BudgetPayslipListRequest", "BudgetPayslipDeleteRequest", "BudgetPayslipLinkCandidatesRequest",
        "BudgetPayslipLinkRequest", "BudgetPayslipUnlinkRequest",
        "AddUserRequest", "ChangePasswordRequest", "QrCodeRequest", "QrRedeemRequest",
        "AuthDeviceTokenRequest", "UpdateUserGrantsRequest", "ControlCover", "ControlLevel", "ControlRequest",
        "ControlSwitch", "ControlThermostat", "ControlThermostatPower", "IrRequest", "LoginRequest",
        "NameRequest", "ResetPasswordRequest", "RoomIconRequest", "RuleInput", "SceneRequest",
        "SetDisabledRequest", "SetRoleRequest", "SettingsUpdate", "WholeHomeRequest",
        "CalendarCreateRequest", "CalendarUpdateRequest", "CalendarDeleteRequest",
        "AlarmPresenceRequest", "AlarmModeRequest", "AlarmSettingsRequest", "AlarmAckRequest", "AlarmAckAllRequest",
        "McpConsentDecisionRequest", "McpClientCreateRequest", "McpClientRevokeRequest", "McpGrantRevokeRequest",
        "AlarmApnsRegistration", "AlarmFcmRegistration", "AlarmPushUnregisterRequest",
        "AlarmDeviceUnenrollRequest", "AlarmMemberLeaveOutRequest",
        "BudgetSelectionRequest", "BudgetKindRequest", "BudgetCreditLimitRequest", "BudgetCreditLimitValue",
        "BudgetAccountHolderRequest", "BudgetAccountHolderValue",
        "BudgetConnectionStateRequest",
        "BudgetBackgroundSelectionRequest", "BudgetRefreshRequest", "BudgetConsentStartRequest", "BudgetConsentFlowRequest",
    }

    def test_strictness_lives_only_on_request_schemas(self):
        schemas = api_contract.build_openapi()["components"]["schemas"]
        strict = {name for name, schema in schemas.items()
                  if '"additionalProperties": false' in json.dumps(schema)}
        self.assertEqual(strict - self.REQUEST_ONLY, set(),
                         "a response-reachable schema with additionalProperties:false would crash a "
                         "strict generated decoder on the next additive field")
        for canary in ("ControlSwitch", "NameRequest", "LoginRequest", "WholeHomeRequest"):
            self.assertIs(schemas[canary].get("additionalProperties"), False, canary)

    def test_no_strict_schema_is_response_reachable(self):
        # Closure-derived (not allowlist-derived): even after future endpoint/schema moves, nothing a
        # client can ever DECODE may carry additionalProperties:false. If a request DTO starts being
        # echoed in a response, this fails until that schema goes tolerant.
        doc = api_contract.build_openapi()
        schemas = doc["components"]["schemas"]
        response_roots = set()
        for ops in doc["paths"].values():
            for op in ops.values():
                response_roots |= api_contract._schema_refs(op.get("responses", {}))
        reachable = api_contract._ref_closure(schemas, response_roots)
        strict = {name for name, schema in schemas.items()
                  if '"additionalProperties": false' in json.dumps(schema)}
        self.assertEqual(strict & reachable, set())

    def test_decoded_shapes_are_tolerant(self):
        # The shapes a pinned native client decodes: the snapshot, live events, command results.
        schemas = api_contract.build_openapi()["components"]["schemas"]
        for name in ("DeviceInfo", "Discovery", "Globals", "Summary", "WhoAmI", "LoginSuccess",
                     "ControlSuccess", "ControlError", "SceneResult", "OkResult", "Settings",
                     "WholeHomeConfig", "StateEvent", "DeviceStatePatch", "GlobalsEvent",
                     "GlobalsPatch", "ActivityEvent", "KlimaEvent", "DiscoveryChangedEvent",
                     "AuditFeed", "AuditEvent", "Rule", "AutomationsList", "UsersList", "UserRow",
                     "Rf433Feed", "Rf433Device", "DbStats", "Klima", "KlimaState", "RuleVocab",
                     "IrButton"):
            self.assertNotIn('"additionalProperties": false', json.dumps(schemas[name]), name)


class AutomationsContractTests(unittest.TestCase):
    """The Rule DTO must accept the real Rule.to_dict() output for EVERY trigger/condition/action variant."""

    SWITCH = [{"op": "switch", "node": 14, "on": True}]
    TRIGGERS = {
        "scene": {"type": "scene", "node": 2, "scene_id": 3},
        "state-node": {"type": "state", "node": 7, "field": "temperature", "op": "lt", "value": 18},
        "state-global": {"type": "state", "field": "crib_temp", "op": "gt", "value": 24},  # no node
        "time-days": {"type": "time", "at": "07:30", "days": [0, 4]},
        "time-nodays": {"type": "time", "at": "07:30"},
        "sun": {"type": "sun", "event": "sunset", "offset_min": 15, "days": [5, 6]},
        "presence": {"type": "presence", "mac": "AA:BB:CC:DD:EE:FF", "event": "arrive"},
        "cron": {"type": "cron", "expr": "30 7 * * 1"},
        "household-occupied": {"type": "household", "state": "occupied"},
        "household-empty": {"type": "household", "state": "empty"},
    }

    def _real_rule(self, **spec):
        from hestia.automations import Rule as BackendRule
        return BackendRule.from_dict({"id": "r", "actions": self.SWITCH, **spec}).to_dict()

    def test_every_trigger_variant_round_trips(self):
        for name, tg in self.TRIGGERS.items():
            api_contract.Rule.model_validate(self._real_rule(trigger=tg))  # raises → fails with the variant name
            self.assertTrue(name)
        any_rule = self._real_rule(
            trigger={"type": "household", "state": "any"},
            conditions=[{"type": "time_window", "start": "20:00", "end": "08:00"}],
        )
        api_contract.Rule.model_validate(any_rule)

    def test_condition_variants_round_trip(self):
        rule = self._real_rule(trigger=self.TRIGGERS["scene"], conditions=[
            {"node": 9, "field": "switch", "op": "eq", "value": True},          # state predicate (no type)
            {"type": "time_window", "start": "06:00", "end": "22:00", "days": [0, 1]},
            {"type": "time_window", "start": "22:00", "end": "06:00"},           # wrap, no days
            {"type": "household", "state": "occupied"},
            {"type": "household", "state": "empty"},
        ])
        m = api_contract.Rule.model_validate(rule)
        self.assertEqual(len(m.conditions), 5)

    def test_all_action_ops_round_trip(self):
        acts = [{"op": "switch", "node": 14, "on": True, "endpoint": 2}, {"op": "ir", "file": "/x.ir", "button": "p"},
                {"op": "thermostat", "node": 9, "celsius": 21}, {"op": "cover", "node": 4, "value": 0},
                {"op": "level", "node": 5, "value": 50}, {"op": "thermostat_power", "node": 9, "on": False},
                {"op": "lights", "channels": [[1, 0], [2, 1]]}, {"op": "raw", "hex": "5aa5"}]
        from hestia.automations import Rule as BackendRule
        rule = BackendRule.from_dict({"id": "r", "trigger": self.TRIGGERS["scene"], "actions": acts}).to_dict()
        m = api_contract.Rule.model_validate(rule)
        self.assertEqual(m.actions[0].op, "switch")
        self.assertEqual(getattr(m.actions[0], "endpoint", None), 2)  # author field passed through (extra=allow)

    def test_automations_list_wraps_real_rules(self):
        rules = [self._real_rule(trigger=tg) for tg in self.TRIGGERS.values()]
        api_contract.AutomationsList.model_validate({"ok": True, "automations": rules})

    def test_rule_input_minimal_and_responses(self):
        api_contract.RuleInput.model_validate({"id": "r", "trigger": self.TRIGGERS["scene"], "actions": self.SWITCH})
        api_contract.RuleInput.model_validate(  # with the optional defaults
            {"id": "r", "trigger": self.TRIGGERS["cron"], "actions": self.SWITCH,
             "enabled": False, "modes": ["standalone"], "debounce": 2.0, "conditions": [], "expected_version": "0"})
        with self.assertRaises(ValueError):
            api_contract.RuleInput.model_validate({"id": "r", "trigger": self.TRIGGERS["scene"]})  # actions required
        api_contract.AutomationSaved.model_validate({"ok": True, "id": "r"})
        api_contract.AutomationDeleted.model_validate({"ok": True, "deleted": False})

    def test_automations_paths_present(self):
        paths = api_contract.build_openapi()["paths"]
        for p in ("/api/automations", "/api/automations/delete"):
            self.assertIn(p, paths)


class AuditEventsContractTests(unittest.TestCase):
    def test_audit_event_and_feed(self):
        # recent_audit emits exactly these 7 keys; the 5 strings are nullable at the DB layer
        api_contract.AuditEvent.model_validate(
            {"id": 1, "ts": 1749200000.1, "actor": "tata", "action": "login", "target": None,
             "detail": None, "result": "ok"})
        api_contract.AuditEvent.model_validate(
            {"id": 2, "ts": 1.0, "actor": None, "action": None, "target": None, "detail": None, "result": None})
        api_contract.AuditFeed.model_validate({"events": []})        # the audit-off / empty case
        with self.assertRaises(ValueError):
            api_contract.AuditEvent.model_validate({"id": 1, "ts": 1.0, "actor": "x"})  # missing keys (required)

    def test_live_event_variants(self):
        from pydantic import TypeAdapter
        le = TypeAdapter(api_contract.LiveEvent)
        for ev in (
            {"type": "discovery_changed"},
            {"type": "state", "node": 7, "fields": {"switch": True, "level": 50}},
            {"type": "state", "node": 7, "fields": {"temperature": None, "endpoints": {"1": True}}},  # nullable + int-key map
            {"type": "activity", "node": 2, "ts": 1749200000.1},
            {"type": "activity", "node": 2, "ts": 1749200000.1, "scene": {"id": 3, "kind": "scene"}},
            {"type": "activity", "node": 2, "ts": 1749200000.1, "scene": {"id": 5, "kind": "central"}},
            {"type": "globals", "fields": {"crib_temp": 21.5}},
            {"type": "globals", "fields": {"crib_temp": 21.3, "crib_humidity": 48.0, "crib_battery_ok": True}},
            {"type": "globals", "fields": {"outdoor_temp": 14.0, "outdoor_humidity": 56}},  # 433 two-key
            {"type": "klima", "klima": {"power": True, "mode": "cool", "temp": 22}},
            {"type": "alarm", "id": "a1", "kind": "door", "node": 18, "ts": 1.0, "state": "fired"},
        ):
            le.validate_python(ev)
        with self.assertRaises(ValueError):
            le.validate_python({"type": "conn"})       # `conn` is a UI-derived indicator, NOT a server event

    def test_live_event_discriminator_covers_the_five_published_types(self):
        mapping = api_contract.build_openapi()["components"]["schemas"]["LiveEvent"]["discriminator"]["mapping"]
        self.assertEqual(set(mapping),
                         {"discovery_changed", "state", "activity", "globals", "klima", "alarm"})

    def test_audit_and_events_paths_present(self):
        paths = api_contract.build_openapi()["paths"]
        self.assertIn("/api/audit", paths)
        self.assertEqual(  # /api/events is an SSE stream, not JSON
            list(paths["/api/events"]["get"]["responses"]["200"]["content"]), ["text/event-stream"])


class UserManagementContractTests(unittest.TestCase):
    """User-mgmt + observability DTOs: requests pinned to the real validators, reads to real output."""

    def test_add_user_agrees_with_validators(self):
        from hestia.store_sql import ROLE_RANK
        from hestia.web import _password_error, _username_error
        cases = [
            {"username": "tata", "password": "longenough", "role": "admin"},      # valid
            {"username": "", "password": "longenough", "role": "admin"},           # empty username
            {"username": "a|b", "password": "longenough", "role": "viewer"},       # forbidden '|'
            {"username": "a/b", "password": "longenough", "role": "viewer"},       # forbidden '/'
            {"username": "x" * 65, "password": "longenough", "role": "operator"},  # username too long
            {"username": "ok", "password": "short", "role": "viewer"},             # password too short
            {"username": "ok", "password": "longenough", "role": "root"},          # role not in ROLE_RANK
            # edge cases where the `^[^|/]+$` pattern must track _username_error exactly: a username is
            # rejected ONLY for '|' / '/' / empty / >64 — newlines, tabs, unicode are all allowed (the
            # Rust-regex `$` does NOT special-case a trailing newline, so "abc\n" still validates).
            {"username": "abc\n", "password": "longenough", "role": "viewer"},     # trailing newline (allowed)
            {"username": "ab\ncd", "password": "longenough", "role": "viewer"},    # embedded newline (allowed)
            {"username": "café", "password": "longenough", "role": "viewer"},      # unicode (allowed)
            {"username": "ab\tcd", "password": "longenough", "role": "viewer"},    # tab (allowed)
            {"username": "\n|", "password": "longenough", "role": "viewer"},       # newline + '|' (rejected)
        ]
        for c in cases:
            backend_ok = (_username_error(c["username"]) is None
                          and _password_error(c["password"]) is None
                          and c["role"] in ROLE_RANK)
            try:
                api_contract.AddUserRequest.model_validate(c)
                dto_ok = True
            except ValueError:
                dto_ok = False
            self.assertEqual(backend_ok, dto_ok, f"add-user disagrees on {c}")

    def test_role_literal_matches_role_rank(self):
        from typing import get_args
        from hestia.store_sql import ROLE_RANK
        self.assertEqual(set(get_args(api_contract.Role)), set(ROLE_RANK))

    def test_password_fields_agree_with_password_error(self):
        from hestia.web import _password_error
        for pw in ("", "short", "x" * 7, "x" * 8, "x" * 1024, "x" * 1025, "exactly8"):
            backend_ok = _password_error(pw) is None
            for model, body in ((api_contract.ChangePasswordRequest, {"current": "whatever", "new": pw}),
                                (api_contract.ResetPasswordRequest, {"username": "u", "new": pw})):
                try:
                    model.model_validate(body)
                    dto_ok = True
                except ValueError:
                    dto_ok = False
                self.assertEqual(backend_ok, dto_ok, f"{model.__name__} `new` disagrees on len {len(pw)}")

    def test_change_password_requires_both_fields(self):
        api_contract.ChangePasswordRequest.model_validate({"current": "", "new": "longenough"})  # empty current ok
        for bad in ({"new": "longenough"}, {"current": "x"}, {"current": "x", "new": "longenough", "z": 1}):
            with self.assertRaises(ValueError):
                api_contract.ChangePasswordRequest.model_validate(bad)

    def test_set_disabled_requires_strict_bool(self):
        api_contract.SetDisabledRequest.model_validate({"username": "u", "disabled": True})
        for bad in ({"username": "u", "disabled": 1}, {"username": "u"}, {"username": "", "disabled": True}):
            with self.assertRaises(ValueError):
                api_contract.SetDisabledRequest.model_validate(bad)   # strict bool / missing / empty username

    def test_users_list_and_db_stats_match_real_output(self):
        import shutil

        from hestia import store_sql
        d = Path(tempfile.mkdtemp())
        try:
            dbp = d / "hestia.db"
            self.assertEqual(store_sql.add_user("mama", "scrypt$h", "admin", path=dbp), "ok")
            self.assertEqual(store_sql.add_user("kid", "scrypt$h2", "viewer", path=dbp), "ok")
            rows = store_sql.list_users(path=dbp)
            api_contract.UsersList.model_validate({"users": rows})       # the real list shape
            for r in rows:
                api_contract.UserRow.model_validate(r)
            m = api_contract.DbStats.model_validate(store_sql.db_stats(path=dbp))
            self.assertIn("users", m.tables)
            self.assertGreaterEqual(m.file_bytes, 0)
        finally:
            shutil.rmtree(d)

    def test_rf433_feed_matches_real_snapshot(self):
        from hestia.rf433 import Rf433Registry
        reg = Rf433Registry()
        reg.record({"model": "Prologue-TH", "id": 204, "channel": 1, "temperature_C": 14.5,
                    "humidity": 56, "battery_ok": 1, "time": "2026-06-06 00:00:00", "mic": "CRC"}, 1749200000.0)
        reg.record({"model": "Acurite-Rain", "id": 9, "rain_mm": 0.0, "button": True}, 1749200100.0)
        snap = reg.snapshot()
        self.assertEqual(len(snap), 2)
        _wire(api_contract.Rf433Feed, {"devices": snap})                # real snapshot validates
        for dev in snap:
            _wire(api_contract.Rf433Device, dev)
        api_contract.Rf433Feed.model_validate({"devices": []})          # empty until the feeder runs

    def test_required_read_fields_fail_when_missing(self):
        with self.assertRaises(ValueError):
            api_contract.UserRow.model_validate({"username": "u", "role": "admin"})        # missing disabled
        with self.assertRaises(ValueError):
            api_contract.DbStats.model_validate({"file_bytes": 0})                          # missing tables
        with self.assertRaises(ValueError):
            api_contract.Rf433Device.model_validate({"key": "k", "first_seen": 1.0})        # missing keys

    def test_user_paths_present_and_floored(self):
        paths = api_contract.build_openapi()["paths"]
        for p in ("/api/users", "/api/users/role", "/api/users/disabled",
                  "/api/users/reset-password", "/api/me/password", "/api/rf433", "/api/db/stats"):
            self.assertIn(p, paths)
        self.assertEqual(paths["/api/me/password"]["post"]["x-required-role"], "viewer")  # any signed-in user
        self.assertEqual(paths["/api/users"]["get"]["x-required-role"], "admin")


class BudgetAnalyticsCompatibilityTests(unittest.TestCase):
    def test_missing_analytics_capability_defaults_off_and_remains_optional_in_generated_schema(self):
        older = {key: False for key in ("stored_reads", "account_controls", "refresh", "background_selection",
                                       "background_polling", "consent")}
        self.assertFalse(api_contract.BudgetCapabilities.model_validate(older).analytics)
        self.assertTrue(api_contract.BudgetCapabilities.model_validate({**older, "analytics": True}).analytics)
        schema = api_contract.build_openapi()["components"]["schemas"]["BudgetCapabilities"]
        self.assertNotIn("analytics", schema["required"])
        self.assertNotIn("default", schema["properties"]["analytics"])
        self.assertEqual(schema["properties"]["analytics"]["type"], "boolean")
        with self.assertRaises(ValueError):
            api_contract.BudgetCapabilities.model_validate({**older, "analytics": None})
