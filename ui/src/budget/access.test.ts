import { describe, expect, it } from "vitest";
import { assistantAccess } from "./access";
import type { AuthorizationCapabilities } from "./api";

const add = "budget.receipts.add";

function capabilities(changes: Partial<AuthorizationCapabilities>): AuthorizationCapabilities {
  return {
    user: "fixture-member", actor_tag: null, household_available: false, installation_permissions: ["mcp.connect"],
    own_budget: null, delegated_receipts: null, ...changes,
  };
}

describe("assistantAccess", () => {
  it("is null without the permission to connect", () => {
    expect(assistantAccess(capabilities({ installation_permissions: ["ioc.view"] }))).toBeNull();
  });

  it.each<[string, Partial<AuthorizationCapabilities>, boolean]>([
    ["no ledger", {}, false],
    ["a shared budget without receipts",
      { delegated_budget: { can_view: true, can_use_receipts: false, permissions: ["budget.view"] } }, false],
    ["receipts of a shared budget", { delegated_receipts: { can_use: true, permissions: [add] } }, true],
    ["a shared budget with receipts",
      { delegated_budget: { can_view: true, can_use_receipts: true, permissions: ["budget.view", add] } }, true],
  ])("knows whether the member may add receipts: %s", (_case, changes, receipts) => {
    expect(assistantAccess(capabilities(changes))).toEqual({ receipts });
  });
});
