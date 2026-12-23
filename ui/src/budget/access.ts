// One place that turns /api/me/capabilities into what the Budget page may offer (#413). The server is the real
// boundary; this keeps the page from showing controls, or calling routes, that it would refuse anyway.
import type { AuthorizationCapabilities } from "./api";

export interface BudgetAccess {
  /** "owner" reads its own ledger; "delegate" reads the single ledger shared with it (never named). */
  mode: "owner" | "delegate";
  /** budget.edit on the shown ledger: annotations, categories, rules, transfers, limits, mortgages, quarantine. */
  canEdit: boolean;
  /** Owner-only panels and routes: connection controls, refresh, consent, jobs, request limits, inbox, Gmail. */
  ownerPanels: boolean;
  /** Receipts are offered at all (the server's own can_use flag for this actor). */
  canUseReceipts: boolean;
  /** The actor's effective budget.* permissions on the shown ledger. */
  permissions: readonly string[];
  /** Browser device admin (pair codes, device list, revocation) on the owner's own ledger. */
  canManageDevices: boolean;
}

/** What a member may do with clients for their own AI assistants. */
export interface AssistantAccess {
  /** The client may be allowed to add receipts as drafts. */
  receipts: boolean;
}

/** Owner access wins; a delegate edits only with a negotiated budget.edit; null when neither capability allows the page. */
export function budgetAccess(capabilities: AuthorizationCapabilities | null): BudgetAccess | null {
  const own = capabilities?.own_budget;
  if (own?.can_view === true) {
    return {
      mode: "owner",
      canEdit: own.permissions.includes("budget.edit"),
      ownerPanels: true,
      canUseReceipts: own.can_use_receipts,
      permissions: own.permissions,
      canManageDevices: own.can_manage_devices,
    };
  }
  const delegated = capabilities?.delegated_budget;
  if (delegated?.can_view === true) {
    return {
      mode: "delegate",
      // budget.edit is delegable from 0.95.0 (#432): only a server that negotiated it reports can_edit, so a
      // view-only delegate and any older server keep the read-only page.
      canEdit: delegated.can_edit === true && delegated.permissions.includes("budget.edit"),
      ownerPanels: false,
      canUseReceipts: delegated.can_use_receipts,
      permissions: delegated.permissions,
      canManageDevices: false,
    };
  }
  return null;
}

/** Whether the Budget tab should exist for these capabilities (own ledger or a delegated read). */
export function canOpenBudget(capabilities: AuthorizationCapabilities): boolean {
  return budgetAccess(capabilities) !== null;
}

/** Which clients for AI assistants a member may create, or null without `mcp.connect`. */
export function assistantAccess(capabilities: AuthorizationCapabilities): AssistantAccess | null {
  if (!capabilities.installation_permissions.includes("mcp.connect")) return null;
  const ledgers = [capabilities.own_budget, capabilities.delegated_budget, capabilities.delegated_receipts];
  return { receipts: ledgers.some((ledger) => ledger?.permissions.includes("budget.receipts.add") === true) };
}

export function hasPermission(access: BudgetAccess | null, permission: string): boolean {
  return access?.permissions.includes(permission) === true;
}
