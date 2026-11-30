import { useCallback, useEffect, useEffectEvent, useId, useLayoutEffect, useRef, useState } from "react";
import { t } from "../i18n";
import type { MessageKey } from "../i18n/locales/en";
import type { BudgetResult } from "./api";
import { formatAmount } from "./model";
import type { ReceiptsApi } from "./receipts_api";
import { buildPlainBulkConfirmRequest, candidateDisplayDate, isReceiptGrouped, isRedactedValue,
  receiptShopName } from "./receipts_model";
import type { PendingReceiptStore, ReceiptBulkPreviewResult, ReceiptBulkPreviewRow, ReceiptConfirmRequest,
  ReceiptSummary } from "./receipts_model";

type OutcomeKind = "confirmed" | "changed" | "unverified" | "not_selected" | "linked" | "busy"
  | "not_found" | "invalid" | "total_mismatch" | "failed" | "cancelled";
type SkipKind = Exclude<OutcomeKind, "confirmed">;
type Outcome = OutcomeKind | { kind: SkipKind; code: string };

const SKIP_REASON: Record<SkipKind, MessageKey> = {
  changed: "budget.receipts.certainMatchesChanged",
  unverified: "budget.receipts.certainMatchesUnverified",
  not_selected: "budget.receipts.certainMatchesNotSelected",
  linked: "budget.receipts.txAlreadyLinked",
  busy: "budget.receipts.groupBusyError",
  not_found: "budget.receipts.notFound",
  invalid: "budget.receipts.invalidForm",
  total_mismatch: "budget.receipts.totalMismatch",
  failed: "budget.receipts.confirmError",
  cancelled: "budget.receipts.certainMatchesCancelled",
};

export type ReceiptBulkScope = { kind: "all" } | { kind: "selected"; receipts: readonly ReceiptSummary[] };

type ConfirmableRow = ({ kind: "linked" } & ReceiptBulkPreviewRow)
  | { kind: "unlinked"; receipt: ReceiptSummary; request: ReceiptConfirmRequest };
type BulkRow = ConfirmableRow | { kind: "review"; receipt: ReceiptSummary; errorCode?: string };

const MAX_SELECTED_ROWS = 100;
const DETAIL_READ_CONCURRENCY = 6;

interface Plan {
  rows: BulkRow[];
  truncated: boolean;
  selected: ReadonlySet<string>;
}

type PreviewState =
  | { kind: "loading" | "error" }
  | ({ kind: "ready" } & Plan)
  | ({ kind: "confirming" | "complete"; outcomes: ReadonlyMap<string, Outcome> } & Plan);

type Failure = Extract<BudgetResult<unknown>, { ok: false }>;

function interrupted(result: Failure): boolean {
  return result.status === 401 || result.status === 403 || result.error === "budget_forbidden"
    || result.error === "budget_stale_epoch" || result.error === "budget_actor_changed"
    || result.error === "budget_server_changed";
}

function confirmationFailure(result: Failure): SkipKind {
  switch (result.error) {
    case "budget_receipt_tx_already_linked": return "linked";
    case "budget_receipt_stale_source":
    case "budget_receipt_conflict":
    case "budget_receipt_in_group": return "changed";
    case "budget_receipt_total_mismatch": return "total_mismatch";
    case "budget_receipt_invalid_request": return "invalid";
    default: return result.status === 404 ? "not_found" : "failed";
  }
}

function errorBucket({ status, error }: Failure): string {
  const code = /^[a-z][a-z0-9_]{0,79}$/.test(error) ? error : "budget_error";
  return status > 0 ? `${String(status)} ${code}` : code;
}

function failedRow(kind: SkipKind, result: Failure): Outcome {
  return { kind, code: errorBucket(result) };
}

function settledWrite(result: BudgetResult<unknown> | undefined) {
  if (result === undefined) return undefined;
  if (result.ok) return "confirmed";
  if (result.status === 404) return "not_found";
  if (result.status === 409) return "conflict";
  return "error";
}

function skipReason(outcome: Exclude<Outcome, "confirmed">): string {
  return typeof outcome === "string" ? t(SKIP_REASON[outcome])
    : `${t(SKIP_REASON[outcome.kind])} (${outcome.code})`;
}

function confirmRequest({ receipt, candidate }: ReceiptBulkPreviewRow): ReceiptConfirmRequest | null {
  const { receipt_date, total_amount, currency, payment_method } = receipt;
  if (receipt_date === null || total_amount === null || currency === null
    || (payment_method !== null && payment_method !== "unknown" && payment_method !== "card" && payment_method !== "blik")) {
    return null;
  }
  return {
    receipt_id: receipt.receipt_id,
    expected_version: receipt.version,
    receipt_kind: receipt.receipt_kind,
    receipt_date,
    receipt_time: receipt.receipt_time,
    total_amount,
    currency,
    payment_method: payment_method ?? "unknown",
    lines: null,
    link: {
      account_id: candidate.account_id,
      entry_reference: candidate.entry_reference,
      candidate_token: candidate.candidate_token,
    },
  };
}

async function requestResult<T>(call: () => Promise<BudgetResult<T>>): Promise<BudgetResult<T>> {
  try {
    return await call();
  } catch {
    return { ok: false, status: 0, error: "budget_network" };
  }
}

function sameConfirmedLink(row: ConfirmableRow, current: ReceiptSummary): boolean {
  if (current.receipt_id !== row.receipt.receipt_id || current.status !== "confirmed") return false;
  return row.kind === "linked"
    ? current.linked_account_id === row.candidate.account_id && current.linked_entry_ref === row.candidate.entry_reference
    : !current.linked && current.linked_account_id === null && current.linked_entry_ref === null
      && current.evidence_for_receipt_id === null && !isReceiptGrouped(current);
}

function samePreviewMatch(shown: ReceiptBulkPreviewRow, current: ReceiptBulkPreviewRow): boolean {
  return current.receipt.version === shown.receipt.version
    && current.candidate.account_id === shown.candidate.account_id
    && current.candidate.entry_reference === shown.candidate.entry_reference
    && current.candidate.amount === shown.candidate.amount && current.counterparty === shown.counterparty
    && current.candidate.transaction_date === shown.candidate.transaction_date
    && candidateDisplayDate(current.candidate) === candidateDisplayDate(shown.candidate);
}

export function ReceiptCertainMatches({
  api, scope, trigger, locale, store, onAccessLoss, onClose, onOpenDetails, onRunningChange, onComplete,
}: {
  api: ReceiptsApi;
  scope: ReceiptBulkScope;
  trigger: HTMLButtonElement;
  locale: string;
  store: PendingReceiptStore;
  onAccessLoss: (result: BudgetResult<unknown>, options: { explicitDisabledOnly: boolean }) => boolean;
  onClose: () => void;
  onOpenDetails: (receiptId: string) => void;
  onRunningChange: (running: boolean) => void;
  onComplete: (confirmedIds: string[]) => void;
}) {
  const [state, setState] = useState<PreviewState>({ kind: "loading" });
  const [cancelRequested, setCancelRequested] = useState(false);
  const generation = useRef(0);
  const submission = useRef<"idle" | "running" | "finished">("idle");
  const cancelled = useRef(false);
  const dialog = useRef<HTMLDivElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const titleId = useId();
  const close = useCallback(() => {
    if (submission.current === "running") return;
    generation.current += 1;
    onClose();
  }, [onClose]);

  useLayoutEffect(() => {
    closeButton.current?.focus();
    return () => {
      generation.current += 1;
      if (trigger.isConnected) trigger.focus({ preventScroll: true });
    };
  }, [trigger]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        close();
      } else if (event.key === "Tab" && dialog.current !== null) {
        const controls = [...dialog.current.querySelectorAll<HTMLElement>("button:not(:disabled), input:not(:disabled)")];
        const first = controls[0];
        const last = controls.at(-1);
        const active = document.activeElement;
        if (!dialog.current.contains(active) || first === undefined || active === (event.shiftKey ? first : last)) {
          event.preventDefault();
          (event.shiftKey ? last ?? dialog.current : first ?? dialog.current).focus();
        }
      }
    };
    document.addEventListener("keydown", onKeyDown, true);
    return () => { document.removeEventListener("keydown", onKeyDown, true); };
  }, [close]);

  useLayoutEffect(() => {
    if (state.kind === "complete") closeButton.current?.focus();
  }, [state.kind]);

  const preview = (): Promise<BudgetResult<ReceiptBulkPreviewResult>> => api.receiptsBulkPreview?.()
    ?? Promise.resolve({ ok: false, status: 404, error: "budget_receipt_not_found" });
  const locked = () => api.isAuthorizationLocked?.() === true;
  const hitBarrier = (result: BudgetResult<unknown>) => onAccessLoss(result, { explicitDisabledOnly: true });

  const loadPreview = async () => {
    const run = ++generation.current;
    const isCurrent = () => run === generation.current;
    setState({ kind: "loading" });
    const result = await requestResult(preview);
    if (!isCurrent()) return;
    if (hitBarrier(result)) {
      onClose();
      return;
    }
    if (!result.ok) {
      setState({ kind: "error" });
      return;
    }
    const linkedRows = result.data.rows.map((row) => ({ ...row, kind: "linked" as const }));
    if (scope.kind === "all") {
      setState({
        kind: "ready", rows: linkedRows, truncated: result.data.truncated,
        selected: new Set(linkedRows.map((row) => row.receipt.receipt_id)),
      });
      return;
    }
    const linkedById = new Map(linkedRows.map((row) => [row.receipt.receipt_id, row]));
    const selectedReceipts = scope.receipts.slice(0, MAX_SELECTED_ROWS);
    const rows: BulkRow[] = [];
    for (let index = 0; index < selectedReceipts.length; index += DETAIL_READ_CONCURRENCY) {
      const chunk = await Promise.all(selectedReceipts.slice(index, index + DETAIL_READ_CONCURRENCY).map(async (receipt) => {
        const linked = linkedById.get(receipt.receipt_id);
        if (linked !== undefined) return linked;
        const detail = await requestResult(() => api.receiptDetail(receipt.receipt_id));
        if (!isCurrent()) return null;
        if (hitBarrier(detail)) {
          generation.current += 1;
          onClose();
          return null;
        }
        if (!detail.ok) return interrupted(detail) ? null : { kind: "review" as const, receipt, errorCode: errorBucket(detail) };
        if (detail.data.receipt.receipt_id !== receipt.receipt_id) return { kind: "review" as const, receipt };
        const built = buildPlainBulkConfirmRequest(detail.data, t("budget.receipts.summaryLineDefault"));
        return built.ok
          ? { kind: "unlinked" as const, receipt: detail.data.receipt, request: built.request }
          : { kind: "review" as const, receipt: detail.data.receipt };
      }));
      if (!isCurrent()) return;
      for (const row of chunk) {
        if (row === null) {
          setState({ kind: "error" });
          return;
        }
        rows.push(row);
      }
    }
    setState({
      kind: "ready", rows, truncated: scope.receipts.length > selectedReceipts.length,
      selected: new Set(rows.filter((row) => row.kind === "linked").map((row) => row.receipt.receipt_id)),
    });
  };

  const loadOnOpen = useEffectEvent(() => { void loadPreview(); });
  useEffect(() => { loadOnOpen(); }, []);

  const cancel = () => {
    cancelled.current = true;
    setCancelRequested(true);
  };

  const confirm = async (plan: Plan) => {
    if (submission.current !== "idle" || plan.selected.size === 0) return;
    submission.current = "running";
    onRunningChange(true);
    const run = ++generation.current;
    const isCurrent = () => run === generation.current;
    const targets = plan.rows.filter((row): row is ConfirmableRow =>
      row.kind !== "review" && plan.selected.has(row.receipt.receipt_id));
    const outcomes = new Map<string, Outcome>();
    for (const row of plan.rows) {
      if (row.kind !== "review" && !plan.selected.has(row.receipt.receipt_id)) {
        outcomes.set(row.receipt.receipt_id, "not_selected");
      }
    }
    let stopWrites = false;
    const canWrite = () => !stopWrites && !locked();
    const wasCancelled = () => cancelled.current;
    const acceptResult = (result: BudgetResult<unknown>) => {
      if (!isCurrent()) return false;
      if (hitBarrier(result)) {
        generation.current += 1;
        onRunningChange(false);
        onClose();
        return false;
      }
      if (!result.ok && interrupted(result)) stopWrites = true;
      return true;
    };
    const publish = (kind: "confirming" | "complete") => {
      setState({ ...plan, kind, outcomes: new Map(outcomes) });
    };
    const verifyExistingLink = async (row: ConfirmableRow): Promise<Outcome> => {
      const detail = await requestResult(() => api.receiptDetail(row.receipt.receipt_id));
      if (!acceptResult(detail)) return "unverified";
      if (!detail.ok) return failedRow(detail.status === 404 ? "not_found" : "unverified", detail);
      return sameConfirmedLink(row, detail.data.receipt) ? "confirmed" : "changed";
    };
    const prepare = async (
      row: ConfirmableRow,
      current: ReceiptBulkPreviewRow | undefined,
    ): Promise<ReceiptConfirmRequest | Outcome> => {
      if (row.kind === "linked") {
        if (current === undefined) return verifyExistingLink(row);
        if (!samePreviewMatch(row, current)) return "changed";
        return confirmRequest(row) ?? "invalid";
      }
      if (current !== undefined) return "changed";
      const detail = await requestResult(() => api.receiptDetail(row.receipt.receipt_id));
      if (!acceptResult(detail)) return "unverified";
      if (wasCancelled()) return "cancelled";
      if (!detail.ok) return failedRow(detail.status === 404 ? "not_found" : "unverified", detail);
      if (!canWrite()) return "unverified";
      if (sameConfirmedLink(row, detail.data.receipt)) return "confirmed";
      if (detail.data.receipt.receipt_id !== row.receipt.receipt_id || detail.data.receipt.version !== row.receipt.version
        || !buildPlainBulkConfirmRequest(detail.data, t("budget.receipts.summaryLineDefault")).ok) return "changed";
      return row.request;
    };
    publish("confirming");
    dialog.current?.focus();
    try {
      // Check the same linked choices against a fresh owner preview before applying any writes.
      const fresh = canWrite() ? await requestResult(preview) : null;
      if (fresh !== null && !acceptResult(fresh)) return;
      const currentRows = fresh?.ok === true ? new Map(fresh.data.rows.map((row) => [row.receipt.receipt_id, row])) : null;
      for (const row of targets) {
        if (!isCurrent()) return;
        const id = row.receipt.receipt_id;
        let outcome: Outcome;
        if (wasCancelled()) {
          outcome = "cancelled";
        } else if (fresh?.ok === false) {
          outcome = failedRow("unverified", fresh);
        } else if (currentRows === null || !canWrite()) {
          outcome = "unverified";
        } else {
          const token = store.tryAcquire(id, "confirm");
          if (token === null) {
            outcome = "busy";
          } else {
            let result: BudgetResult<unknown> | undefined;
            try {
              const request = await prepare(row, currentRows.get(id));
              if (!isCurrent()) return;
              if (typeof request === "string" || "code" in request) {
                outcome = request;
              } else if (wasCancelled() || !canWrite()) {
                outcome = wasCancelled() ? "cancelled" : "unverified";
              } else {
                result = await requestResult(() => api.confirmReceipt(request));
                if (!acceptResult(result)) return;
                if (result.ok) {
                  outcome = "confirmed";
                } else {
                  const failure = canWrite() ? confirmationFailure(result) : "unverified";
                  outcome = failedRow(failure, result);
                  if (canWrite() && failure === "changed") {
                    const verified = await verifyExistingLink(row);
                    if (verified === "confirmed") outcome = verified;
                  } else if (canWrite() && (result.status === 0 || result.status >= 500 || result.error === "budget_uncertain")) {
                    const verified = await verifyExistingLink(row);
                    outcome = verified === "changed" ? failedRow("unverified", result) : verified;
                  }
                }
              }
            } finally {
              store.release(id, token, isCurrent() ? undefined : settledWrite(result));
            }
          }
        }
        if (!isCurrent()) return;
        outcomes.set(id, outcome);
        publish("confirming");
      }
      publish("complete");
      onComplete([...outcomes].filter(([, outcome]) => outcome === "confirmed").map(([id]) => id));
    } finally {
      submission.current = "finished";
      if (isCurrent()) onRunningChange(false);
    }
  };

  const limitedPreviewNotice = "rows" in state && state.truncated
    ? t("budget.receipts.certainMatchesTruncated", { count: state.rows.length })
    : null;
  const title = t(scope.kind === "all" ? "budget.receipts.certainMatchesTitle" : "budget.receipts.confirmSelectedZero");

  return (
    <div className="modal-overlay">
      <div ref={dialog} className="modal-card budget-receipt-matches" role="dialog" aria-modal="true"
        aria-labelledby={titleId} tabIndex={-1}>
        <header className="budget-receipt-drawer-head">
          <h3 id={titleId}>{title}</h3>
          <button ref={closeButton} type="button" disabled={state.kind === "confirming"} onClick={close}>
            {t("budget.main.close")}
          </button>
        </header>
        {state.kind === "loading" ? (
          <p className="budget-muted" role="status">{t("budget.receipts.detailLoading")}</p>
        ) : state.kind === "error" ? (
          <div className="budget-notice budget-entries-action" role="alert">
            <span>{t("budget.receipts.certainMatchesLoadError")}</span>
            <button type="button" onClick={() => { void loadPreview(); }}>{t("budget.receipts.retry")}</button>
          </div>
        ) : "rows" in state && (state.rows.length === 0 ? (
          <p className="budget-muted" role="status">{limitedPreviewNotice ?? t("budget.receipts.certainMatchesEmpty")}</p>
        ) : (
          <>
            <div className="budget-receipt-matches-scroll">
              {limitedPreviewNotice === null ? null : <p className="budget-muted" role="status">{limitedPreviewNotice}</p>}
              <table>
                <thead>
                  <tr>
                    <td />
                    <th scope="col">{t("budget.receipts.documentKind.receipt")}</th>
                    <th scope="col">{t("budget.receipts.groupTransactionLabel")}</th>
                    <th scope="col" aria-label={t("budget.receipts.certainMatchesDelta")}>∆</th>
                    {state.kind === "ready" ? null : <th scope="col">{t("budget.receipts.status")}</th>}
                  </tr>
                </thead>
                <tbody>
                  {state.rows.map((row) => {
                    const { receipt } = row;
                    const id = receipt.receipt_id;
                    const shopName = receiptShopName(receipt);
                    const merchant = isRedactedValue(shopName) ? t("budget.receipts.redactedLabel")
                      : shopName ?? t("budget.receipts.unknownMerchant");
                    const outcome = "outcomes" in state ? state.outcomes.get(id) : undefined;
                    const checkbox = row.kind === "review" ? null : (
                      <input type="checkbox"
                        aria-label={row.kind === "linked" ? t("budget.receipts.selectRow", { merchant }) : undefined}
                        aria-describedby={`${titleId}-${id}`}
                        checked={state.selected.has(id)} disabled={state.kind !== "ready"} onChange={(event) => {
                          const checked = event.currentTarget.checked;
                          setState((current) => {
                            if (current.kind !== "ready") return current;
                            const selected = new Set(current.selected);
                            if (checked) selected.add(id);
                            else selected.delete(id);
                            return { ...current, selected };
                          });
                        }} />
                    );
                    return (
                      <tr key={id} data-receipt-id={id}>
                        <td>{row.kind === "linked" ? checkbox : null}</td>
                        <td id={`${titleId}-${id}`}>
                          <strong>{merchant}</strong>
                          <span>{receipt.receipt_date ?? "—"}</span>
                          <span className="budget-receipt-match-amount">{receipt.total_amount === null || receipt.currency === null
                            ? "—" : formatAmount(receipt.total_amount, receipt.currency, locale)}</span>
                        </td>
                        <td>
                          {row.kind === "linked" ? (
                            <>
                              <strong>{isRedactedValue(row.counterparty)
                                ? t("budget.receipts.redactedLabel") : row.counterparty ?? "—"}</strong>
                              <span>{row.candidate.transaction_date ?? candidateDisplayDate(row.candidate) ?? "—"}</span>
                              <span className="budget-receipt-match-amount">
                                {formatAmount(row.candidate.amount, row.candidate.currency, locale, row.candidate.credit_debit_indicator)}
                              </span>
                            </>
                          ) : row.kind === "unlinked" ? (
                            <label className="budget-toggle">
                              {checkbox}
                              <span>{t("budget.receipts.linkChoiceNone")}</span>
                            </label>
                          ) : (
                            <>
                              <button type="button" disabled={state.kind === "confirming"}
                                onClick={() => { onOpenDetails(id); }}>{t("budget.receipts.certainMatchesOpenDetails")}</button>
                              {row.errorCode === undefined ? null : (
                                <span>{t("budget.receipts.detailError")} ({row.errorCode})</span>
                              )}
                            </>
                          )}
                        </td>
                        <td className="budget-receipt-match-amount">
                          {row.kind === "linked" ? formatAmount(row.amount_delta, row.candidate.currency, locale) : "—"}
                        </td>
                        {state.kind === "ready" ? null : (
                          <td>{outcome === undefined ? "—" : outcome === "confirmed"
                            ? t("budget.receipts.statuses.confirmed")
                            : t("budget.receipts.certainMatchesSkipped", { reason: skipReason(outcome) })}</td>
                        )}
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            {state.kind === "ready" ? (
              <div className="budget-actions">
                <button type="button" className="budget-primary" disabled={state.selected.size === 0}
                  onClick={() => { void confirm(state); }}>
                  {t("budget.receipts.certainMatchesAction")}
                </button>
              </div>
            ) : state.kind === "confirming" ? (
              <div className="budget-actions">
                <p role="status" className="budget-muted">
                  {t("budget.receipts.bulkProgress", {
                    done: [...state.selected].filter((id) => state.outcomes.has(id)).length,
                    total: state.selected.size,
                  })}
                </p>
                <button type="button" disabled={cancelRequested} onClick={cancel}>{t("budget.main.cancel")}</button>
              </div>
            ) : null}
          </>
        ))}
      </div>
    </div>
  );
}
