// Spending analytics (2D) helpers. Server totals arrive as decimal STRINGs. UI projections use exact BigInt
// arithmetic. A category tree adds a parent's own amount to its descendants. Nothing is converted or mixed
// across currencies. Periods are "YYYY-MM" or "YYYY".
import type { components } from "../../api/openapi";
import { t } from "../../i18n";
import type { MessageKey } from "../../i18n/locales/en";
import type { BudgetAccount, BudgetCapabilities, BudgetConnection } from "../model";
import { accountLabel } from "../model";

type Schemas = components["schemas"];

// Generated contract types. Server enums arrive as plain strings, so every label lookup has a fallback.

export type AnalyticsTotals = Schemas["BudgetAnalyticsCurrency"];

export type AnalyticsCategoryTotal = Schemas["BudgetAnalyticsCategoryTotal"];

export type AnalyticsFreshness = Schemas["BudgetAnalyticsFreshness"];

export type AnalyticsScope = Schemas["BudgetAnalyticsScope"];

export type AnalyticsTransferSummary = Schemas["BudgetAnalyticsTransferSummary"];

export type AnalyticsOverview = Schemas["BudgetAnalyticsOverview"];

export type UncategorisedGroup = Schemas["BudgetAnalyticsUncategorisedGroup"];
export type UncategorisedGroups = Schemas["BudgetAnalyticsUncategorisedGroups"];

export type AnalyticsRecurring = Schemas["BudgetAnalyticsRecurring"];
export type AnalyticsRecurringHint = Schemas["BudgetAnalyticsRecurringHint"];
export type AnalyticsRecurringOccurrence = Schemas["BudgetAnalyticsRecurringOccurrence"];

export type AnalyticsQuarantine = Schemas["BudgetAnalyticsQuarantine"];
export type AnalyticsQuarantineAccount = Schemas["BudgetAnalyticsQuarantineAccount"];
export type AnalyticsQuarantineItem = Schemas["BudgetAnalyticsQuarantineItem"];

export type AnalyticsSpendingLimit = Schemas["BudgetAnalyticsSpendingLimit"];
export type AnalyticsSpendingLimitStatus = Schemas["BudgetAnalyticsSpendingLimitStatus"];
export type AnalyticsSpendingLimits = Schemas["BudgetAnalyticsSpendingLimits"];
export type SpendingLimitSaveRequest = Schemas["BudgetAnalyticsSpendingLimitSaveRequest"];
export type SpendingLimitSaved = Schemas["BudgetAnalyticsSpendingLimitSaved"];

export type MortgageDestination = "owner_inbox" | "owner_push" | "owner_email";
export const MORTGAGE_DESTINATIONS: readonly MortgageDestination[] = ["owner_inbox", "owner_push", "owner_email"];
export type AnalyticsMortgageSchedule = Schemas["BudgetAnalyticsMortgageSchedule"];
export type AnalyticsMortgageReminder = Schemas["BudgetAnalyticsMortgageReminder"];
export type AnalyticsMortgages = Schemas["BudgetAnalyticsMortgages"];
export type MortgageMatchReference = Schemas["BudgetAnalyticsMortgageMatchReference"];
export type MortgageReferenceCandidates = Schemas["BudgetAnalyticsMortgageReferenceCandidates"];
export type MortgageSaveRequest = Schemas["BudgetAnalyticsMortgageSaveRequest"];
export type MortgageScheduleSaved = Schemas["BudgetAnalyticsMortgageScheduleSaved"];
export type MortgagePaymentSetRequest = Schemas["BudgetAnalyticsMortgagePaymentSetRequest"];
export type MortgagePaymentSaved = Schemas["BudgetAnalyticsMortgagePaymentSaved"];

export type AnalyticsForecast = Schemas["BudgetAnalyticsForecast"];
export type AnalyticsForecastSummary = Schemas["BudgetAnalyticsForecastSummary"];
export type AnalyticsForecastCurrencyTotal = Schemas["BudgetAnalyticsForecastCurrencyTotal"];
export type AnalyticsForecastDeduplication = Schemas["BudgetAnalyticsForecastDeduplication"];
export type AnalyticsForecastMonth = Schemas["BudgetAnalyticsForecastMonth"];
export type AnalyticsForecastItem = Schemas["BudgetAnalyticsForecastItem"];

export type AnalyticsInboxConsentItem = Schemas["BudgetAnalyticsInboxConsentItem"];
export type AnalyticsInboxMortgageItem = Schemas["BudgetAnalyticsInboxMortgageItem"];
export type AnalyticsInboxSpendingLimitItem = Schemas["BudgetAnalyticsInboxSpendingLimitItem"];
// Browser inbox calls omit the contract version header and use the four legacy alert kinds.
export type AnalyticsInboxItem =
  | AnalyticsInboxConsentItem
  | AnalyticsInboxMortgageItem
  | AnalyticsInboxSpendingLimitItem
  | Schemas["BudgetAnalyticsInboxDeviceItem"];
export type AnalyticsInbox = Omit<Schemas["BudgetAnalyticsInbox"], "items"> & { items: AnalyticsInboxItem[] };
export type AnalyticsInboxKey = Omit<Schemas["BudgetAnalyticsInboxKeyRequest"], "kind"> & {
  kind: AnalyticsInboxItem["kind"];
};
export type AnalyticsInboxMarkRequest = Omit<Schemas["BudgetAnalyticsInboxMarkRequest"], "items"> & {
  items: AnalyticsInboxKey[];
};
export type AnalyticsInboxMarkSaved = Schemas["BudgetAnalyticsInboxMarkSaved"];

export type AnalyticsMoney = Schemas["BudgetAnalyticsMoney"];
export type AnalyticsMoneyAccount = Schemas["BudgetAnalyticsMoneyAccount"];
export type AnalyticsMoneyFlow = Schemas["BudgetAnalyticsMoneyFlow"];
export type AnalyticsMoneyFlowAccount = Schemas["BudgetAnalyticsMoneyFlowAccount"];
export type AnalyticsMoneyFlowChange = Schemas["BudgetAnalyticsMoneyFlowChange"];
export type AnalyticsMoneyFlowLine = Schemas["BudgetAnalyticsMoneyFlowLine"];
export type AnalyticsMoneyFlowTotal = Schemas["BudgetAnalyticsMoneyFlowTotal"];
export type AnalyticsMoneyHolder = Schemas["BudgetAnalyticsMoneyHolder"];
export type AnalyticsMoneyTotal = Schemas["BudgetAnalyticsMoneyTotal"];
export type AnalyticsMonthlyBudget = Schemas["BudgetAnalyticsMonthlyBudget"];
export type AnalyticsMonthlyBudgetConfiguration = Schemas["BudgetAnalyticsMonthlyBudgetConfiguration"];
export type AnalyticsMonthlyBudgetIncomeWindow = Schemas["BudgetAnalyticsMonthlyBudgetIncomeWindow"];
export type AnalyticsMonthlyBudgetCoverage = Schemas["BudgetAnalyticsMonthlyBudgetCoverage"];
export type AnalyticsMonthlyBudgetSummary = Schemas["BudgetAnalyticsMonthlyBudgetSummary"];
export type AnalyticsMonthlyBudgetExpectedIncome = Schemas["BudgetAnalyticsMonthlyBudgetExpectedIncome"];
export type AnalyticsMonthlyBudgetExpectedIncomeItem = Schemas["BudgetAnalyticsMonthlyBudgetExpectedIncomeItem"];
export type AnalyticsMonthlyBudgetPace = Schemas["BudgetAnalyticsMonthlyBudgetPace"];
export type AnalyticsMonthForecast = Schemas["BudgetAnalyticsMonthForecast"];
export type AnalyticsMonthForecastPayment = Schemas["BudgetAnalyticsMonthForecastPayment"];
export type AnalyticsMonthForecastAllowance = Schemas["BudgetAnalyticsMonthForecastAllowance"];
export type AnalyticsMonthForecastLeftOut = Schemas["BudgetAnalyticsMonthForecastLeftOut"];
export type AnalyticsMonthForecastLeftOutItem = Schemas["BudgetAnalyticsMonthForecastLeftOutItem"];
export type AnalyticsMonthForecastSavings = Schemas["BudgetAnalyticsMonthForecastSavings"];
export type AnalyticsIncomeSuggestion = Schemas["BudgetAnalyticsIncomeSuggestion"];
export type AnalyticsMonthResult = Schemas["BudgetAnalyticsMonthResult"];
export type AnalyticsMonthResultMove = NonNullable<AnalyticsMonthResult["move"]>;
export type AnalyticsMonthSettlement = Schemas["BudgetAnalyticsMonthSettlement"];
export type AnalyticsSavingsTransfers = Schemas["BudgetAnalyticsSavingsTransfers"];
export type AnalyticsSavingsRunway = Schemas["BudgetAnalyticsSavingsRunway"];
export type MonthSettledRequest = Schemas["BudgetAnalyticsMonthSettledRequest"];
export type AnalyticsMonthlyBudgetCategorySpend = Schemas["BudgetAnalyticsMonthlyBudgetCategorySpend"];
export type AnalyticsMonthlyBudgetCategoryLimit = Schemas["BudgetAnalyticsMonthlyBudgetCategoryLimit"];
export type AnalyticsMonthlyBudgetPassThrough = Schemas["BudgetAnalyticsMonthlyBudgetPassThrough"];
export type AnalyticsMonthlyBudgetCardExposure = Schemas["BudgetAnalyticsMonthlyBudgetCardExposure"];
export type AnalyticsMonthlyBudgetCardDebt = Schemas["BudgetAnalyticsMonthlyBudgetCardDebt"];
export type AnalyticsMonthlyBudgetCardDebtAccount = Schemas["BudgetAnalyticsMonthlyBudgetCardDebtAccount"];
export type AnalyticsMonthlyBudgetCharts = Schemas["BudgetAnalyticsMonthlyBudgetCharts"];
export type AnalyticsMonthlyBudgetSeries = Schemas["BudgetAnalyticsMonthlyBudgetSeries"];
export type AnalyticsMonthlyBudgetDailyPoint = Schemas["BudgetAnalyticsMonthlyBudgetDailyPoint"];
export type AnalyticsMonthlyBudgetSeriesMonth = Schemas["BudgetAnalyticsMonthlyBudgetSeriesMonth"];
export type AnalyticsMonthlyBudgetSeriesCategory = Schemas["BudgetAnalyticsMonthlyBudgetSeriesCategory"];
export type AnalyticsMonthlyBudgetCategoryLabel = Schemas["BudgetAnalyticsMonthlyBudgetCategoryLabel"];

export const INBOX_MARK_BATCH_MAX = 100;

export function inboxItemKey(item: AnalyticsInboxItem): AnalyticsInboxKey {
  return { kind: item.kind, subject_id: item.subject_id, milestone: item.milestone };
}

export function inboxRowKey(item: AnalyticsInboxItem): string {
  return `${item.kind}:${item.subject_id}:${item.milestone}`;
}

/** The owner's explicit kind choice; "auto" returns the entry to rules and defaults. */
export type KindChoice = "auto" | "expense" | "income" | "refund" | "excluded";
export const KIND_CHOICES: readonly KindChoice[] = ["auto", "expense", "income", "refund", "excluded"];
/** Effective kinds the server reports and filters by. */
export const EFFECTIVE_KINDS = ["expense", "income", "refund", "unclassified_credit", "transfer", "excluded"] as const;

/** Every entry carries one: mode "auto" with version 0 until the owner decides. */
export type AnalyticsAnnotation = Schemas["BudgetAnalyticsAnnotation"];

export type AnnotationSaved = Schemas["BudgetAnalyticsAnnotationSaved"];

export type TransferStatus = "suggested" | "accepted" | "review" | "boundary" | "rejected" | "undone";

export type AnalyticsTransaction = Schemas["BudgetAnalyticsTransaction"];
export type AnalyticsCountsTowards = Schemas["BudgetAnalyticsCountsTowards"];
export type AnalyticsTransactionReceipt = Schemas["BudgetAnalyticsTransactionReceipt"];

export type AnalyticsTransactions = Schemas["BudgetAnalyticsTransactions"];
type RawTransactionsByKeysRequest = Schemas["BudgetAnalyticsTransactionsByKeysRequest"];
export type AnalyticsTransactionsByKeysRequest =
  Pick<RawTransactionsByKeysRequest, "row_keys"> & Partial<Omit<RawTransactionsByKeysRequest, "row_keys">>;

export type AnalyticsCategory = Schemas["BudgetAnalyticsCategory"];
export type CategorySaved = Schemas["BudgetAnalyticsCategorySaved"];

export interface TransactionFilter { currency: string; category: string; kind: string; query: string }
export const NO_FILTER: TransactionFilter = { currency: "", category: "", kind: "", query: "" };
/** Filter value for entries without a category (the server's explicit uncategorised bucket). */
export const UNCATEGORISED = "uncategorised";

export type AnnotationRequest = Schemas["BudgetAnalyticsAnnotationRequest"];

/** React key for one category row. A one-off uses one_off_key. The label text is never part of the key. */
export function oneOffRowKey(
  row: { one_off?: boolean; one_off_key?: string | null; category_id: string | null },
  index: number,
): string {
  if (row.one_off === true) {
    return row.one_off_key != null && row.one_off_key !== ""
      ? row.one_off_key
      : `one-off:${row.category_id ?? ""}:${String(index)}`;
  }
  return row.category_id ?? `uncategorised-${String(index)}`;
}

/** The owner's category choice in the editor: automatic (rules), explicitly none, or a category id. */
export type CategoryChoice = { mode: "auto" } | { mode: "manual"; category_id: string | null };

/** "auto" resets both category and type to rules and defaults; any explicit type is part of a manual decision. The month
 *  of an income is only sent if one is given: null returns to the month of its date. */
export function annotationRequest(row: AnalyticsTransaction, category: CategoryChoice, kind: KindChoice,
  label?: string | null, month?: string | null): AnnotationRequest {
  const trimmed = typeof label === "string" ? label.trim() : "";
  return {
    account_id: row.account_id, entry_reference: row.entry_reference, mode: category.mode,
    category_id: category.mode === "manual" ? category.category_id : null, kind: category.mode === "manual" ? kind : "auto",
    expected_fingerprint: row.fingerprint, expected_version: row.annotation.version,
    label: trimmed === "" ? null : trimmed,
    ...(month === undefined ? {} : { budget_period: month }),
  };
}

/** Answers a suggestion with a month. The rest of the annotation stays: an omitted label isn't changed. */
export function incomeMonthRequest(income: AnalyticsIncomeSuggestion, month: string): AnnotationRequest {
  const { annotation } = income;
  return {
    account_id: income.account_id, entry_reference: income.entry_reference,
    mode: annotation.mode === "manual" ? "manual" : "auto", category_id: annotation.category_id,
    kind: kindChoice(annotation.kind), expected_fingerprint: income.fingerprint, expected_version: annotation.version,
    budget_period: month,
  };
}

/** The editor's starting choice: what the owner set before, or automatic. */
export function currentChoice(row: AnalyticsTransaction): CategoryChoice {
  const annotation = row.annotation;
  return annotation.mode === "manual" ? { mode: "manual", category_id: annotation.category_id } : { mode: "auto" };
}

export const CONSENT_ATTENTION_KEYS: Readonly<Record<string, MessageKey>> = {
  authorization: "budget.consent.attentions.authorization",
  invalid_session: "budget.consent.attentions.invalid_session",
  expired_session: "budget.consent.attentions.expired_session",
  consent_expired: "budget.consent.attentions.consent_expired",
  session_mismatch: "budget.consent.attentions.session_mismatch",
  configuration: "budget.consent.attentions.configuration",
};

export const CONSENT_STATUS_KEYS: Readonly<Record<string, MessageKey>> = {
  attention_required: "budget.consent.statuses.attention_required",
  expired: "budget.consent.statuses.expired",
  due_soon: "budget.consent.statuses.due_soon",
  healthy: "budget.consent.statuses.healthy",
  unknown_expiry: "budget.consent.statuses.unknown_expiry",
};

export const CONSENT_PROVENANCE_KEYS: Readonly<Record<string, MessageKey>> = {
  hestia_created: "budget.consent.provenances.hestia_created",
  external_file: "budget.consent.provenances.external_file",
  poc_retired: "budget.consent.provenances.poc_retired",
};

export const CONSENT_CLASSIFICATION_KEYS: Readonly<Record<string, MessageKey>> = {
  external_read_only: "budget.consent.classifications.external_read_only",
  active_pointer_mismatch: "budget.consent.classifications.active_pointer_mismatch",
  uncertain_flow_evidence: "budget.consent.classifications.uncertain_flow_evidence",
  stale_flow_evidence: "budget.consent.classifications.stale_flow_evidence",
  active_current: "budget.consent.classifications.active_current",
  active_expired: "budget.consent.classifications.active_expired",
  unadopted_in_progress: "budget.consent.classifications.unadopted_in_progress",
  unadopted_orphan: "budget.consent.classifications.unadopted_orphan",
  unadopted_expired_retained: "budget.consent.classifications.unadopted_expired_retained",
  unadopted_expired_prunable: "budget.consent.classifications.unadopted_expired_prunable",
  retired_still_valid: "budget.consent.classifications.retired_still_valid",
  retired_retained: "budget.consent.classifications.retired_retained",
  retired_prunable: "budget.consent.classifications.retired_prunable",
  uncertain_exchange_review: "budget.consent.classifications.uncertain_exchange_review",
  stale_active_flow: "budget.consent.classifications.stale_active_flow",
  flow_in_progress: "budget.consent.classifications.flow_in_progress",
  terminal_retained: "budget.consent.classifications.terminal_retained",
  terminal_prunable: "budget.consent.classifications.terminal_prunable",
};

export const INBOX_KIND_KEYS: Readonly<Record<string, MessageKey>> = {
  consent_renewal: "budget.inbox.kinds.consent_renewal",
  mortgage_due: "budget.inbox.kinds.mortgage_due",
  spending_limit: "budget.inbox.kinds.spending_limit",
  device_added: "budget.inbox.kinds.device_added",
};

export const INBOX_CONSENT_STATUS_KEYS: Readonly<Record<string, MessageKey>> = {
  attention_required: "budget.inbox.consentStatuses.attention_required",
  expired: "budget.inbox.consentStatuses.expired",
  due_soon: "budget.inbox.consentStatuses.due_soon",
};

export const INBOX_MORTGAGE_STATUS_KEYS: Readonly<Record<string, MessageKey>> = {
  overdue: "budget.inbox.mortgageStatuses.overdue",
  due_today: "budget.inbox.mortgageStatuses.due_today",
  due_soon: "budget.inbox.mortgageStatuses.due_soon",
};

export const INBOX_LIMIT_STATUS_KEYS: Readonly<Record<string, MessageKey>> = {
  exceeded: "budget.inbox.limitStatuses.exceeded",
  at_limit: "budget.inbox.limitStatuses.at_limit",
  approaching: "budget.inbox.limitStatuses.approaching",
};

export const MORTGAGE_DESTINATION_KEYS: Readonly<Record<string, MessageKey>> = {
  owner_inbox: "budget.mortgages.destinations.owner_inbox",
  owner_push: "budget.mortgages.destinations.owner_push",
  owner_email: "budget.mortgages.destinations.owner_email",
};

export const MORTGAGE_STATUS_KEYS: Readonly<Record<string, MessageKey>> = {
  overdue: "budget.mortgages.statuses.overdue",
  due_today: "budget.mortgages.statuses.due_today",
  due_soon: "budget.mortgages.statuses.due_soon",
  upcoming: "budget.mortgages.statuses.upcoming",
  completed: "budget.mortgages.statuses.completed",
};

export const FORECAST_CONFIDENCE_KEYS: Readonly<Record<string, MessageKey>> = {
  scheduled: "budget.forecast.confidence.scheduled",
  high: "budget.forecast.confidence.high",
  medium: "budget.forecast.confidence.medium",
  estimated: "budget.forecast.confidence.estimated",
};

export const QUARANTINE_BUCKET_KEYS: Readonly<Record<string, MessageKey>> = {
  uncertain: "budget.quarantine.buckets.uncertain",
  unresolved: "budget.quarantine.buckets.unresolved",
  import_unresolved: "budget.quarantine.buckets.import_unresolved",
};

export const QUARANTINE_STATUS_KEYS: Readonly<Record<string, MessageKey>> = {
  BOOK: "budget.quarantine.statuses.BOOK",
  PDNG: "budget.quarantine.statuses.PDNG",
  HOLD: "budget.quarantine.statuses.HOLD",
  CNCL: "budget.quarantine.statuses.CNCL",
  RJCT: "budget.quarantine.statuses.RJCT",
  SCHD: "budget.quarantine.statuses.SCHD",
  OTHR: "budget.quarantine.statuses.OTHR",
};

export const QUARANTINE_REASON_KEYS: Readonly<Record<string, MessageKey>> = {
  non_booked_status: "budget.quarantine.reasons.non_booked_status",
  missing_reference: "budget.quarantine.reasons.missing_reference",
  missing_date: "budget.quarantine.reasons.missing_date",
  reference_conflict: "budget.quarantine.reasons.reference_conflict",
  non_canonical: "budget.quarantine.reasons.non_canonical",
  api_preserved: "budget.quarantine.reasons.api_preserved",
  stale_conflict: "budget.quarantine.reasons.stale_conflict",
  same_time_conflict: "budget.quarantine.reasons.same_time_conflict",
};

export const RECURRING_CADENCE_KEYS: Readonly<Record<string, MessageKey>> = {
  monthly: "budget.recurring.cadences.monthly",
};

export const RECURRING_LABEL_SOURCE_KEYS: Readonly<Record<string, MessageKey>> = {
  counterparty_name: "budget.recurring.sources.counterparty_name",
  description: "budget.recurring.sources.description",
};

export const RULE_FIELD_KEYS: Readonly<Record<string, MessageKey>> = {
  description: "budget.rules.fields.description",
  counterparty_name: "budget.rules.fields.counterparty_name",
  counterparty_account: "budget.rules.fields.counterparty_account",
  mcc: "budget.rules.fields.mcc",
};

export const RULE_OPERATOR_KEYS: Readonly<Record<string, MessageKey>> = {
  contains: "budget.rules.operators.contains",
  equals: "budget.rules.operators.equals",
};

export const RULE_KIND_KEYS: Readonly<Record<string, MessageKey>> = {
  auto: "budget.rules.kinds.auto",
  expense: "budget.rules.kinds.expense",
  income: "budget.rules.kinds.income",
  refund: "budget.rules.kinds.refund",
  excluded: "budget.rules.kinds.excluded",
};

export const LIMIT_STATUS_KEYS: Readonly<Record<string, MessageKey>> = {
  within: "budget.limits.statuses.within",
  approaching: "budget.limits.statuses.approaching",
  at_limit: "budget.limits.statuses.at_limit",
  exceeded: "budget.limits.statuses.exceeded",
};

export const MONTH_BUDGET_LIMIT_STATUS_KEYS: Readonly<Record<string, MessageKey>> = {
  within: "budget.monthBudget.limitStatuses.within",
  approaching: "budget.monthBudget.limitStatuses.approaching",
  at_limit: "budget.monthBudget.limitStatuses.at_limit",
  exceeded: "budget.monthBudget.limitStatuses.exceeded",
};

export const MONTH_BUDGET_CARD_STATUS_KEYS: Readonly<Record<string, MessageKey>> = {
  available: "budget.monthBudget.cardStatuses.available",
  partial: "budget.monthBudget.cardStatuses.partial",
  unavailable: "budget.monthBudget.cardStatuses.unavailable",
};

export const TRANSACTION_KIND_KEYS: Readonly<Record<string, MessageKey>> = {
  auto: "budget.transactions.kinds.auto",
  expense: "budget.transactions.kinds.expense",
  income: "budget.transactions.kinds.income",
  refund: "budget.transactions.kinds.refund",
  excluded: "budget.transactions.kinds.excluded",
  unclassified_credit: "budget.transactions.kinds.unclassified_credit",
  transfer: "budget.transactions.kinds.transfer",
};

export const TRANSACTION_TRANSFER_STATUS_KEYS: Readonly<Record<string, MessageKey>> = {
  suggested: "budget.transactions.transfer.suggested",
  accepted: "budget.transactions.transfer.accepted",
  review: "budget.transactions.transfer.review",
  boundary: "budget.transactions.transfer.boundary",
};

export const TRANSFER_QUEUE_KEYS: Readonly<Record<string, MessageKey>> = {
  suggested: "budget.transfers.queues.suggested",
  review: "budget.transfers.queues.review",
  boundary: "budget.transfers.queues.boundary",
  accepted: "budget.transfers.queues.accepted",
  rejected: "budget.transfers.queues.rejected",
  undone: "budget.transfers.queues.undone",
};

export const TRANSFER_ACTION_KEYS: Readonly<Record<string, MessageKey>> = {
  accept: "budget.transfers.actions.accept",
  reject: "budget.transfers.actions.reject",
  undo: "budget.transfers.actions.undo",
};

export const TRANSFER_SOURCE_KEYS: Readonly<Record<string, MessageKey>> = {
  account_identity: "budget.transfers.sources.account_identity",
  heuristic: "budget.transfers.sources.heuristic",
  manual: "budget.transfers.sources.manual",
};

export const EXPORT_TYPE_KEYS: Readonly<Record<string, MessageKey>> = {
  expense: "budget.export.types.expense",
  income: "budget.export.types.income",
  excluded: "budget.export.types.excluded",
  refund: "budget.export.types.refund",
  transfer: "budget.export.types.transfer",
  unclassified: "budget.export.types.unclassified",
};

export const MAIN_VIEW_KEYS: Readonly<Record<string, MessageKey>> = {
  monthly_budget: "budget.main.views.monthly_budget",
  accounts: "budget.main.views.accounts",
  inbox: "budget.main.views.inbox",
  month: "budget.main.views.month",
  year: "budget.main.views.year",
  limits: "budget.main.views.limits",
  recurring: "budget.main.views.recurring",
  mortgages: "budget.main.views.mortgages",
  forecast: "budget.main.views.forecast",
  money_flow: "budget.flow.title",
  quarantine: "budget.main.views.quarantine",
  rules: "budget.main.views.rules",
  receipts: "budget.main.views.receipts",
  payslips: "budget.main.views.payslips",
};

export const MAIN_KIND_KEYS: Readonly<Record<string, MessageKey>> = {
  current: "budget.main.kinds.current",
  savings: "budget.main.kinds.savings",
  credit_card: "budget.main.kinds.credit_card",
  other: "budget.main.kinds.other",
};

export const MAIN_FRESHNESS_KEYS: Readonly<Record<string, MessageKey>> = {
  never: "budget.main.freshness.never",
  fresh: "budget.main.freshness.fresh",
  stale: "budget.main.freshness.stale",
  suspended: "budget.main.freshness.suspended",
};

export const MAIN_JOB_STATUS_KEYS: Readonly<Record<string, MessageKey>> = {
  queued: "budget.main.job.queued",
  running: "budget.main.job.running",
  updated: "budget.main.job.updated",
  partial: "budget.main.job.partial",
  failed: "budget.main.job.failed",
  deferred: "budget.main.job.deferred",
  interrupted: "budget.main.job.interrupted",
};

export const MAIN_SCOPE_KEYS: Readonly<Record<string, MessageKey>> = {
  application: "budget.main.scopes.application",
  provider: "budget.main.scopes.provider",
  connection: "budget.main.scopes.connection",
};

export const MAIN_BALANCE_TYPE_KEYS: Readonly<Record<string, MessageKey>> = {
  CLBD: "budget.main.balanceTypes.CLBD",
  ITBD: "budget.main.balanceTypes.ITBD",
  OPBD: "budget.main.balanceTypes.OPBD",
  ITAV: "budget.main.balanceTypes.ITAV",
  CLAV: "budget.main.balanceTypes.CLAV",
  OPAV: "budget.main.balanceTypes.OPAV",
  FWAV: "budget.main.balanceTypes.FWAV",
  XPCD: "budget.main.balanceTypes.XPCD",
  PRCD: "budget.main.balanceTypes.PRCD",
};

/** A label for a server enum value via catalog key map; an unknown value is shown as it came. */
export function labelOf(labels: Readonly<Record<string, MessageKey>>, value: string): string {
  const mapped = labels[value];
  return mapped === undefined ? value : t(mapped);
}

/** The kinds an entry can take by its direction: a payment out is never income or a refund, an incoming one never
 *  an expense. The server rejects the others; rules may name any kind because they skip incompatible entries. */
export function kindChoicesFor(indicator: "CRDT" | "DBIT"): readonly KindChoice[] {
  return indicator === "DBIT" ? ["auto", "expense", "excluded"] : ["auto", "income", "refund", "excluded"];
}

/** A server kind string as an editor choice; anything unknown, or incompatible with the direction, is automatic. */
export function kindChoice(kind: string, indicator?: "CRDT" | "DBIT"): KindChoice {
  const allowed: readonly string[] = indicator === undefined ? KIND_CHOICES : kindChoicesFor(indicator);
  return allowed.includes(kind) ? kind as KindChoice : "auto";
}

/** The other party's name as the bank reported it: the creditor of a payment, the debtor of an incoming one. */
export function counterparty(row: AnalyticsTransaction): string | null {
  const metadata = row.metadata;
  if (metadata === null) return null;
  return row.credit_debit_indicator === "DBIT" ? metadata.creditor_name : metadata.debtor_name;
}

/** Accounts whose stored transactions are outdated or never downloaded, so the period may be incomplete. */
export function staleAccounts(scope: AnalyticsScope): string[] {
  return scope.freshness.filter((item) => item.transactions.stale || item.transactions.suspended).map((item) => item.account_id);
}

export type TransferLeg = Schemas["BudgetAnalyticsLeg"];

export type TransferSource = "account_identity" | "heuristic" | "manual";
const TRANSFER_SOURCES: readonly string[] = ["account_identity", "heuristic", "manual"];

export type TransferPair = Schemas["BudgetAnalyticsTransfer"];

export type TransferList = Schemas["BudgetAnalyticsTransfers"];

export type TransferAction = "accept" | "reject" | "undo";
/** The queues the owner reviews. Rejected and undone pairs never return as suggestions; the owner may re-accept them. */
export const TRANSFER_QUEUES = ["suggested", "review", "boundary", "accepted", "rejected", "undone"] as const;
export type TransferQueue = (typeof TRANSFER_QUEUES)[number];

/** Every field is always sent; legs and fingerprints are null for undo, which names the decision instead. */
export type TransferDecisionRequest = Schemas["BudgetAnalyticsTransferDecisionRequest"];

/** A non-negative decimal with insignificant zeroes removed, or null when it is not a decimal string. */
export function canonicalAmount(value: string): string | null {
  if (!/^\d+(\.\d+)?$/.test(value)) return null;
  const [integer = "", fraction = ""] = value.split(".");
  const whole = integer.replace(/^0+(?=\d)/, "");
  const decimal = fraction.replace(/0+$/, "");
  return decimal === "" ? whole : `${whole}.${decimal}`;
}

/** Compare canonical non-negative decimals without converting them to binary floating point. */
export function compareCanonical(a: string, b: string): number {
  const [aw = "0", af = ""] = a.split(".");
  const [bw = "0", bf = ""] = b.split(".");
  if (aw.length !== bw.length) return aw.length < bw.length ? -1 : 1;
  if (aw !== bw) return aw < bw ? -1 : 1;
  const length = Math.max(af.length, bf.length);
  const as = af.padEnd(length, "0");
  const bs = bf.padEnd(length, "0");
  if (as === bs) return 0;
  return as < bs ? -1 : 1;
}

/** The date used by transfer matching: the booking date, falling back to the value date. */
export function pairDate(row: AnalyticsTransaction): string | null {
  return row.booking_date ?? row.value_date;
}

/** The absolute whole-day distance between two YYYY-MM-DD dates. */
export function daysBetween(a: string, b: string): number {
  const day = (value: string) => Date.UTC(Number(value.slice(0, 4)), Number(value.slice(5, 7)) - 1, Number(value.slice(8, 10)));
  return Math.abs(day(a) - day(b)) / 86_400_000;
}

/** The ordered YYYY-MM keys touched by the three days either side of a YYYY-MM-DD date. */
export function pairPeriods(date: string): string[] {
  const time = Date.UTC(Number(date.slice(0, 4)), Number(date.slice(5, 7)) - 1, Number(date.slice(8, 10)));
  const first = new Date(time - 3 * 86_400_000).toISOString().slice(0, 7);
  const last = new Date(time + 3 * 86_400_000).toISOString().slice(0, 7);
  return first === last ? [first] : [first, last];
}

/** Credit rows the server could pair with this debit, deduplicated and nearest first. */
export function pairCandidates(debit: AnalyticsTransaction, rows: readonly AnalyticsTransaction[]): AnalyticsTransaction[] {
  const amount = canonicalAmount(debit.amount);
  const date = pairDate(debit);
  if (amount === null || date === null) return [];
  const unique = new Map<string, AnalyticsTransaction>();
  for (const row of rows) {
    const candidateDate = pairDate(row);
    if (row.credit_debit_indicator !== "CRDT" || row.account_id === debit.account_id || row.currency !== debit.currency
      || canonicalAmount(row.amount) !== amount || candidateDate === null || daysBetween(date, candidateDate) > 3
      || row.effective.kind === "transfer" || ["accepted", "review", "boundary"].includes(row.transfer.status)) continue;
    const key = `${row.account_id}/${row.entry_reference}`;
    if (!unique.has(key)) unique.set(key, row);
  }
  return [...unique.values()].sort((a, b) => {
    const aDate = pairDate(a) ?? "";
    const bDate = pairDate(b) ?? "";
    return daysBetween(date, aDate) - daysBetween(date, bDate) || aDate.localeCompare(bDate)
      || a.account_id.localeCompare(b.account_id) || a.entry_reference.localeCompare(b.entry_reference);
  });
}

/** Whether an entry is an eligible debit for an explicit manual own-transfer pair. */
export function canPair(row: AnalyticsTransaction): boolean {
  const amount = canonicalAmount(row.amount);
  return row.credit_debit_indicator === "DBIT" && amount !== null && amount !== "0" && pairDate(row) !== null
    && row.effective.kind !== "transfer" && ["none", "suggested", "rejected", "undone"].includes(row.transfer.status);
}

/** A first, explicit manual acceptance of two entries with their currently shown transfer fingerprints. */
export function manualPairRequest(debit: AnalyticsTransaction, credit: AnalyticsTransaction): TransferDecisionRequest {
  return {
    action: "accept", source: "manual", decision_id: null, expected_version: 0,
    debit: { account_id: debit.account_id, entry_reference: debit.entry_reference },
    credit: { account_id: credit.account_id, entry_reference: credit.entry_reference },
    expected_debit_fingerprint: debit.transfer_fingerprint, expected_credit_fingerprint: credit.transfer_fingerprint,
  };
}

export function transferDecision(pair: TransferPair, action: TransferAction): TransferDecisionRequest | null {
  const source: TransferSource = TRANSFER_SOURCES.includes(pair.source) ? pair.source as TransferSource : "manual";
  if (action === "undo") {
    if (pair.id === null) return null;
    return { action, source, decision_id: pair.id, debit: null, credit: null, expected_debit_fingerprint: null,
      expected_credit_fingerprint: null, expected_version: pair.version };
  }
  // Confirming a pair again (to re-check after the bank data changed, or rejected or undone) is the owner's explicit
  // reconfirmation with the current fingerprints: it is recorded as manual, because the pair's shown source is
  // historical and the current evidence may differ. Only a fresh suggestion is sent with its verified source.
  const reaccept = action === "accept" && (pair.status === "review" || pair.status === "rejected" || pair.status === "undone");
  return {
    action, source: reaccept ? "manual" : source, decision_id: pair.id, expected_version: pair.version,
    debit: { account_id: pair.debit.account_id, entry_reference: pair.debit.entry_reference },
    credit: { account_id: pair.credit.account_id, entry_reference: pair.credit.entry_reference },
    expected_debit_fingerprint: pair.debit.fingerprint, expected_credit_fingerprint: pair.credit.fingerprint,
  };
}

/** The result of a decision; the view re-reads the period rather than patching rows from it. */
export type TransferDecisionResult = Schemas["BudgetAnalyticsDecisionSaved"];

/** Whether the two legs still form a valid own transfer as shown: both selected, same currency, equal amount (a textual
 *  comparison of the server's canonical decimals, never arithmetic) and at most three days apart. A bank correction
 *  can break this for a pair decided earlier; such a pair can only be undone. */
export function legsMatch(pair: TransferPair): boolean {
  const { debit, credit } = pair;
  return debit.selected && credit.selected && debit.amount !== null && debit.currency !== null
    && debit.amount === credit.amount && debit.currency === credit.currency
    && pair.date_distance !== null && pair.date_distance <= 3;
}

/** The actions the owner can take on a pair; a pair with a leg outside the selection, or legs that no longer match,
 *  cannot be accepted. */
export function transferActions(pair: TransferPair): TransferAction[] {
  const decided = pair.id !== null;
  const acceptable = !pair.boundary && legsMatch(pair);
  switch (pair.status) {
    case "suggested": return acceptable ? ["accept", "reject"] : ["reject"];
    case "review": return acceptable ? ["accept", "undo"] : ["undo"];
    case "boundary": return decided ? ["undo"] : ["reject"];
    case "accepted": return decided ? ["undo"] : [];
    case "rejected":
    case "undone": return acceptable ? ["accept"] : [];
    default: return [];
  }
}

/** Analytics refusal codes. A conflict or changed source reloads; a stale or expired preview must be redone. */
export const ANALYTICS_ERROR = {
  conflict: "budget_analytics_conflict",
  sourceChanged: "budget_analytics_source_changed",
  stalePreview: "budget_analytics_stale_preview",
  previewExpired: "budget_analytics_preview_expired",
  legReserved: "budget_analytics_leg_reserved",
  invalidRequest: "budget_analytics_invalid_request",
  staleCursor: "budget_analytics_stale_cursor",
  limit: "budget_analytics_limit",
} as const;
export const RELOAD_ERRORS: ReadonlySet<string> = new Set([ANALYTICS_ERROR.conflict, ANALYTICS_ERROR.sourceChanged,
  ANALYTICS_ERROR.legReserved, ANALYTICS_ERROR.staleCursor]);

export const CATEGORY_NAME_MAX = 80;
export const RULE_VALUE_MAX = 256;
export const RULE_PRIORITY_MAX = 10000;
export const SPENDING_LIMIT_AMOUNT_MAX = 80;
export const DEFAULT_WARNING_PERCENT = 80;
export const MORTGAGE_LABEL_MAX = 256;
export const MAX_MATCH_REFERENCES = 16;
export const DEFAULT_REMIND_DAYS_BEFORE = 5;

export type CategoryCreateRequest = Schemas["BudgetAnalyticsCategoryCreateRequest"];
export type CategoryUpdateRequest = Schemas["BudgetAnalyticsCategoryUpdateRequest"];

export type RuleField = "description" | "counterparty_name" | "counterparty_account" | "mcc";
export type RuleOperator = "contains" | "equals";
export const RULE_FIELDS: readonly RuleField[] = ["description", "counterparty_name", "counterparty_account", "mcc"];
export const RULE_OPERATORS: readonly RuleOperator[] = ["contains", "equals"];

export type AnalyticsRule = Schemas["BudgetAnalyticsRule"];
export type RuleSaved = Schemas["BudgetAnalyticsRuleSaved"];

/** A rule as proposed for preview; nothing changes until the previewed rule is saved. */
export type RuleCandidate = Schemas["BudgetAnalyticsRulePreviewRequest"] & { value: string };

/** Only the keys of an affected entry; the preview carries no amounts, dates or descriptions. */
export type RulePreviewExample = Schemas["BudgetAnalyticsPreviewExample"];

export type RulePreview = Schemas["BudgetAnalyticsPreview"];

export function ruleCandidate(rule: AnalyticsRule | null): RuleCandidate {
  if (rule === null) {
    return { rule_id: null, expected_version: 0, field: "description", operator: "contains", value: "", category_id: null,
      kind: "auto", priority: 100, enabled: true };
  }
  const field = (RULE_FIELDS as readonly string[]).includes(rule.field) ? rule.field as RuleField : "description";
  const operator = (RULE_OPERATORS as readonly string[]).includes(rule.operator) ? rule.operator as RuleOperator : "contains";
  const candidate: RuleCandidate = { rule_id: rule.id, expected_version: rule.version, field, operator, value: rule.value,
    category_id: rule.category_id, kind: kindChoice(rule.kind), priority: rule.priority, enabled: rule.enabled };
  if (field === "counterparty_account" && typeof rule.counterparty_account_key === "string") {
    candidate.counterparty_account_key = rule.counterparty_account_key;
  }
  return candidate;
}

/** A transaction action carries only the server's opaque account key and its masked display form. */
export function counterpartyRuleCandidate(row: AnalyticsTransaction): RuleCandidate | null {
  const key = row.counterparty_account_key;
  const masked = row.counterparty_account;
  if (typeof key !== "string" || !/^[0-9a-f]{64}$/.test(key) || typeof masked !== "string" || masked === "") return null;
  const categoryId = row.effective.category_id;
  return { rule_id: null, expected_version: 0, field: "counterparty_account", operator: "equals", value: masked,
    counterparty_account_key: key, category_id: categoryId,
    kind: categoryId !== null ? "auto" : row.credit_debit_indicator === "DBIT" ? "expense" : "income",
    priority: 100, enabled: true };
}

/** A candidate the server could accept: a trimmed non-empty value within limits and an integer priority in range. */
export function validCandidate(candidate: RuleCandidate): boolean {
  const value = candidate.value.trim();
  return value !== "" && value.length <= RULE_VALUE_MAX && Number.isInteger(candidate.priority)
    && candidate.priority >= 0 && candidate.priority <= RULE_PRIORITY_MAX
    && (candidate.field !== "counterparty_account" || candidate.operator === "equals")
    && (candidate.category_id !== null || candidate.kind !== "auto");
}

export function validCategoryName(name: string): boolean {
  const trimmed = name.trim();
  return trimmed !== "" && trimmed.length <= CATEGORY_NAME_MAX;
}

const MONTH = /^(\d{4})-(0[1-9]|1[0-2])$/;
const ZERO = /^-?0+(?:\.0+)?$/;

/** An account's name across banks: the bank first, then the account's own label (product and masked suffix, or a
 *  numbered fallback that is only unique within its bank). */
export function accountName(accounts: readonly BudgetAccount[], connections: readonly BudgetConnection[], id: string,
  fallback: string): string {
  const account = accounts.find((item) => item.id === id);
  if (account === undefined) return fallback;
  const label = accountLabel(account, accounts.filter((item) => item.connection === account.connection).indexOf(account), fallback);
  const bank = connections.find((item) => item.id === account.connection)?.bank_name;
  return bank === undefined ? label : `${bank} · ${label}`;
}

/** True only when the server explicitly offers the analytics views. */
export function hasAnalytics(capabilities: BudgetCapabilities | null): boolean {
  return capabilities?.analytics === true;
}

export function isMonth(value: string): boolean {
  return MONTH.test(value);
}

/** A decimal string equal to zero; a textual check, never a numeric conversion. */
export function isZero(amount: string): boolean {
  return ZERO.test(amount);
}

/** A YYYY-MM-DD date as a short day and month, such as "5 Dec". Other text is returned unchanged. */
export function formatShortDate(isoDate: string, locale: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(isoDate);
  if (match === null) return isoDate;
  const parsed = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])));
  if (Number.isNaN(parsed.getTime())) return isoDate;
  return new Intl.DateTimeFormat(locale, { day: "numeric", month: "short", timeZone: "UTC" }).format(parsed);
}

/** A YYYY-MM-DD date with its year, such as "5 Dec 2026" or "Dec 5, 2026". Other text is returned unchanged. */
export function formatDate(isoDate: string, locale: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(isoDate);
  if (match === null) return isoDate;
  const parsed = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])));
  if (Number.isNaN(parsed.getTime())) return isoDate;
  return new Intl.DateTimeFormat(locale, { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" }).format(parsed);
}

/** The owner's current calendar month. */
export function currentMonth(now: Date = new Date()): string {
  return `${String(now.getFullYear()).padStart(4, "0")}-${String(now.getMonth() + 1).padStart(2, "0")}`;
}

/** The month `delta` months away; an invalid key is returned unchanged. */
export function shiftMonth(month: string, delta: number): string {
  const match = MONTH.exec(month);
  if (match === null) return month;
  const index = Number(match[1]) * 12 + Number(match[2]) - 1 + delta;
  return `${String(Math.floor(index / 12)).padStart(4, "0")}-${String((index % 12) + 1).padStart(2, "0")}`;
}

/**
 * "listopad 2026" / "November 2026" in the page locale, or "lis 2026" / "Nov 2026" where the place is narrow.
 * An invalid key is shown as it is.
 */
export function monthLabel(month: string, locale: string, width: "long" | "short" = "long"): string {
  const match = MONTH.exec(month);
  if (match === null) return month;
  const date = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, 15));
  return new Intl.DateTimeFormat(locale, { calendar: "gregory", month: width, year: "numeric", timeZone: "UTC" }).format(date);
}

/** For sorting by currency. The household's budget is in PLN, so PLN comes first. */
export function compareCurrencies(a: string, b: string): number {
  return Number(b === "PLN") - Number(a === "PLN") || a.localeCompare(b);
}

/** Sorted distinct currencies observed in recurring-charge hints. */
export function recurringCurrencies(hints: readonly AnalyticsRecurringHint[]): string[] {
  return [...new Set(hints.map((hint) => hint.currency))].sort(compareCurrencies);
}

/** Sorted distinct currencies across saved spending limits and optionally known accounts. */
export function limitCurrencies(limits: readonly AnalyticsSpendingLimit[],
  accounts: readonly BudgetAccount[] = []): string[] {
  const codes = new Set<string>();
  for (const item of limits) codes.add(item.currency);
  for (const account of accounts) {
    const code = account.display?.currency ?? null;
    if (code !== null && validCurrency(code)) codes.add(code.trim().toUpperCase());
  }
  return [...codes].sort((a, b) => a.localeCompare(b));
}

const CURRENCY_CODE = /^[A-Z]{3}$/;
const WARNING_DIGITS = /^\d{1,2}$/;

/** Three ASCII letters (trimmed and uppercased) matching the server's ISO-4217 currency constraint. */
export function validCurrency(value: string): boolean {
  return CURRENCY_CODE.test(value.trim().toUpperCase());
}

/** Strictly positive exact decimal string within the server's 80-char limit (never uses parseFloat). */
export function validLimitAmount(value: string): boolean {
  const trimmed = value.trim();
  if (trimmed === "" || trimmed.length > SPENDING_LIMIT_AMOUNT_MAX) return false;
  const canonical = canonicalAmount(trimmed);
  return canonical !== null && canonical !== "0";
}

/** Integer warning threshold in [1, 99], validated textually so fractional strings are rejected. */
export function parseWarningPercent(value: string): number | null {
  const trimmed = value.trim();
  if (!WARNING_DIGITS.test(trimmed)) return null;
  const parsed = Number.parseInt(trimmed, 10);
  return parsed >= 1 && parsed <= 99 ? parsed : null;
}

const INTEGER_DIGITS = /^\d{1,3}$/;
const ISO_DATE = /^(\d{4})-(\d{2})-(\d{2})$/;

const FORBIDDEN_LABEL_CHAR = /\p{Cc}|\p{Cf}|\p{Cs}/u;

export function codePointLength(value: string): number {
  let count = 0;
  for (let index = 0; index < value.length; index += (value.codePointAt(index) ?? 0) > 0xffff ? 2 : 1) {
    count += 1;
  }
  return count;
}

/** Non-empty schedule label within 256 Unicode code points both before and after NFC, without Cc/Cf/Cs chars. */
export function validMortgageLabel(value: string): boolean {
  const trimmed = value.trim();
  if (trimmed === "" || codePointLength(trimmed) > MORTGAGE_LABEL_MAX || FORBIDDEN_LABEL_CHAR.test(trimmed)) return false;
  return codePointLength(trimmed.normalize("NFC")) <= MORTGAGE_LABEL_MAX;
}

export function mortgageScheduleUpdate(schedule: AnalyticsMortgageSchedule): MortgageSaveRequest {
  return {
    schedule_id: schedule.id,
    label: schedule.label,
    amount: schedule.amount,
    currency: schedule.currency,
    due_day: schedule.due_day,
    start_date: schedule.start_date,
    end_date: schedule.end_date,
    remind_days_before: schedule.remind_days_before,
    destination_kind: schedule.destination_kind,
    enabled: schedule.enabled,
    expected_version: schedule.version,
  };
}

/** Exact integer text in [min, max], rejecting decimals and non-digits. */
export function parseIntInRange(value: string, min: number, max: number): number | null {
  const trimmed = value.trim();
  if (!INTEGER_DIGITS.test(trimmed)) return null;
  const parsed = Number.parseInt(trimmed, 10);
  return parsed >= min && parsed <= max ? parsed : null;
}

/** Real calendar ISO date YYYY-MM-DD (rejects impossible dates such as 2026-02-30). */
export function validIsoDate(value: string): boolean {
  const match = ISO_DATE.exec(value.trim());
  if (match === null) return false;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  if (year < 1900 || year > 9999 || month < 1 || month > 12 || day < 1 || day > 31) return false;
  const check = new Date(Date.UTC(year, month - 1, day));
  return check.getUTCFullYear() === year && check.getUTCMonth() === month - 1 && check.getUTCDate() === day;
}

/** Sorted distinct currencies across saved mortgage schedules and optionally known accounts. */
export function mortgageCurrencies(schedules: readonly AnalyticsMortgageSchedule[],
  accounts: readonly BudgetAccount[] = []): string[] {
  const codes = new Set<string>();
  for (const item of schedules) codes.add(item.currency);
  for (const account of accounts) {
    const code = account.display?.currency ?? null;
    if (code !== null && validCurrency(code)) codes.add(code.trim().toUpperCase());
  }
  return [...codes].sort((a, b) => a.localeCompare(b));
}

/** Polish integer pluralization: 1 -> one, 2–4 (not 12–14) -> few, all others -> many. */
export function pluralPl(count: number, one: string, few: string, many: string): string {
  const n = Math.abs(Math.trunc(count));
  if (n === 1) return one;
  const mod10 = n % 10;
  const mod100 = n % 100;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
  return many;
}

export interface ScaledInt { negative: boolean; coeff: bigint; scale: number }

export function parseScaledInt(value: string): ScaledInt | null {
  const negative = value.startsWith("-");
  const body = negative ? value.slice(1) : value;
  if (!/^\d+(?:\.\d+)?$/.test(body)) return null;
  const dot = body.indexOf(".");
  const whole = dot === -1 ? body : body.slice(0, dot);
  const fraction = dot === -1 ? "" : body.slice(dot + 1);
  return { negative, coeff: BigInt(`${whole}${fraction}`), scale: fraction.length };
}

/** Format a signed BigInt scaled by 10^(-scale) as a canonical decimal string. */
export function formatScaledBigInt(value: bigint, scale: number): string {
  if (value === 0n) return "0";
  const neg = value < 0n;
  const digits = (neg ? -value : value).toString();
  if (scale === 0) return `${neg ? "-" : ""}${digits}`;
  const padded = digits.padStart(scale + 1, "0");
  const whole = padded.slice(0, -scale);
  const fraction = padded.slice(-scale).replace(/0+$/, "");
  return `${neg ? "-" : ""}${whole}${fraction === "" ? "" : `.${fraction}`}`;
}

/** True when a valid decimal string represents a strictly positive amount. */
export function isPositiveDecimal(amount: string): boolean {
  const parsed = parseScaledInt(amount);
  return parsed !== null && !parsed.negative && parsed.coeff > 0n;
}

/** Exact nonnegative integer floor percentage string from two decimal strings, unclamped, never parsing floats. */
export function ratioPercentFloor(numerator: string, denominator: string): string {
  const num = parseScaledInt(numerator);
  const den = parseScaledInt(denominator);
  if (num === null || den === null) return "0";
  const scale = Math.max(num.scale, den.scale);
  const numAligned = (num.negative ? -num.coeff : num.coeff) * (10n ** BigInt(scale - num.scale));
  const denAligned = (den.negative ? -den.coeff : den.coeff) * (10n ** BigInt(scale - den.scale));
  if (denAligned <= 0n || numAligned <= 0n) return "0";
  return String((numAligned * 100n) / denAligned);
}

/** Clamp a canonical nonnegative integer percentage string to [0, 100] for visual progress bars. */
export function clampPercentString(value: string): number {
  if (!/^\d+$/.test(value)) return 0;
  const parsed = BigInt(value);
  return parsed >= 100n ? 100 : Number(parsed);
}

/** Distinct 3-letter currency codes preserving server ordering, augmented with account currencies. */
export function monthlyBudgetCurrencies(available: readonly string[], accounts: readonly BudgetAccount[] = []): string[] {
  const ordered: string[] = [];
  const seen = new Set<string>();
  const add = (raw: string) => {
    const code = raw.trim().toUpperCase();
    if (validCurrency(code) && !seen.has(code)) {
      seen.add(code);
      ordered.push(code);
    }
  };
  for (const code of available) add(code);
  const extras = new Set<string>();
  for (const account of accounts) {
    const declared = account.display?.currency;
    if (typeof declared === "string" && validCurrency(declared)) extras.add(declared.trim().toUpperCase());
    for (const observed of account.observed_balance_currencies ?? []) {
      if (validCurrency(observed)) extras.add(observed.trim().toUpperCase());
    }
  }
  for (const code of [...extras].sort((a, b) => a.localeCompare(b))) add(code);
  if (ordered.length === 0) ordered.push("PLN");
  return ordered;
}

/** Stable identifier for an analytics transaction row, matching server `coverage.pending_row_keys`. */
export function transactionRowKey(row: Pick<AnalyticsTransaction, "account_id" | "entry_reference">): string {
  return `${row.account_id}/${row.entry_reference}`;
}

/** True when a forecast item represents a scheduled obligation rather than an estimate. */
export function isScheduledForecastItem(item: Pick<AnalyticsForecastItem, "source" | "confidence">): boolean {
  return item.source === "mortgage" || item.confidence === "scheduled";
}
