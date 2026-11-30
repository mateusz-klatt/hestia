import { useCallback, useId, useLayoutEffect, useRef, useState } from "react";
import { t } from "../i18n";
import type { MessageKey } from "../i18n/locales/en";
import type { BudgetResult } from "./api";
import { formatAmount } from "./model";
import type { ReceiptsApi } from "./receipts_api";
import { candidateDisplayDate, isRedactedValue, receiptShopName } from "./receipts_model";
import type { PendingReceiptStore, ReceiptBulkPreviewRow, ReceiptConfirmRequest } from "./receipts_model";

type Outcome = "confirmed" | "changed" | "unverified" | "not_selected" | "linked" | "busy"
  | "not_found" | "invalid" | "total_mismatch" | "failed";

const SKIP_REASON: Record<Exclude<Outcome, "confirmed">, MessageKey> = {
  changed: "budget.receipts.certainMatchesChanged",
  unverified: "budget.receipts.certainMatchesUnverified",
  not_selected: "budget.receipts.certainMatchesNotSelected",
  linked: "budget.receipts.txAlreadyLinked",
  busy: "budget.receipts.groupBusyError",
  not_found: "budget.receipts.notFound",
  invalid: "budget.receipts.invalidForm",
  total_mismatch: "budget.receipts.totalMismatch",
  failed: "budget.receipts.confirmError",
};

interface Plan {
  rows: ReceiptBulkPreviewRow[];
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

function confirmationOutcome(result: BudgetResult<unknown>): Outcome {
  if (result.ok) return "confirmed";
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

export function ReceiptCertainMatches({ api, disabled, locale, store, onAccessLoss, onComplete }: {
  api: ReceiptsApi;
  disabled: boolean;
  locale: string;
  store: PendingReceiptStore;
  onAccessLoss: (result: BudgetResult<unknown>, options: { explicitDisabledOnly: boolean }) => boolean;
  onComplete: (confirmedIds: string[]) => void;
}) {
  const [state, setState] = useState<PreviewState | null>(null);
  const generation = useRef(0);
  const submission = useRef<"idle" | "running" | "finished">("idle");
  const opener = useRef<HTMLButtonElement>(null);
  const dialog = useRef<HTMLDivElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const titleId = useId();
  const dialogOpen = state !== null && api.receiptsBulkPreview !== undefined;
  const close = useCallback(() => {
    if (submission.current === "running") return;
    generation.current += 1;
    setState(null);
  }, []);

  useLayoutEffect(() => () => { generation.current += 1; }, []);

  useLayoutEffect(() => {
    if (!dialogOpen) return;
    const trigger = opener.current;
    closeButton.current?.focus();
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
    return () => {
      document.removeEventListener("keydown", onKeyDown, true);
      if (trigger?.isConnected === true) trigger.focus({ preventScroll: true });
    };
  }, [close, dialogOpen]);

  useLayoutEffect(() => {
    if (state?.kind === "complete") closeButton.current?.focus();
  }, [state?.kind]);

  if (api.receiptsBulkPreview === undefined) return null;
  const preview = api.receiptsBulkPreview;
  const locked = () => api.isAuthorizationLocked?.() === true;
  const hitBarrier = (result: BudgetResult<unknown>) => onAccessLoss(result, { explicitDisabledOnly: true });

  const loadPreview = async () => {
    submission.current = "idle";
    const run = ++generation.current;
    setState({ kind: "loading" });
    const result = await requestResult(preview);
    if (run !== generation.current) return;
    if (hitBarrier(result)) {
      setState(null);
      return;
    }
    if (!result.ok) {
      setState({ kind: "error" });
      return;
    }
    const { rows, truncated } = result.data;
    setState({ kind: "ready", rows, truncated, selected: new Set(rows.map((row) => row.receipt.receipt_id)) });
  };

  const confirm = async (plan: Plan) => {
    if (submission.current !== "idle" || plan.selected.size === 0) return;
    submission.current = "running";
    const run = ++generation.current;
    const isCurrent = () => run === generation.current;
    const targets = plan.rows.filter(({ receipt }) => plan.selected.has(receipt.receipt_id));
    const outcomes = new Map<string, Outcome>();
    for (const { receipt } of plan.rows) {
      if (!plan.selected.has(receipt.receipt_id)) outcomes.set(receipt.receipt_id, "not_selected");
    }
    let stopWrites = false;
    const canWrite = () => !stopWrites && !locked();
    const acceptResult = (result: BudgetResult<unknown>) => {
      if (!isCurrent()) return false;
      if (hitBarrier(result)) {
        generation.current += 1;
        setState(null);
        return false;
      }
      if (!result.ok && interrupted(result)) stopWrites = true;
      return true;
    };
    const publish = (kind: "confirming" | "complete") => {
      setState({ ...plan, kind, outcomes: new Map(outcomes) });
    };
    const verifyExistingLink = async ({ receipt, candidate }: ReceiptBulkPreviewRow): Promise<Outcome> => {
      const detail = await requestResult(() => api.receiptDetail(receipt.receipt_id));
      if (!acceptResult(detail)) return "unverified";
      if (!detail.ok) return detail.status === 404 ? "not_found" : "unverified";
      const current = detail.data.receipt;
      return current.receipt_id === receipt.receipt_id && current.status === "confirmed"
        && current.linked_account_id === candidate.account_id && current.linked_entry_ref === candidate.entry_reference
        ? "confirmed" : "changed";
    };
    publish("confirming");
    dialog.current?.focus();
    try {
      // Recheck contention and eligibility across the owner set before submitting the displayed tokens.
      const fresh = locked() ? null : await requestResult(preview);
      if (fresh !== null && !acceptResult(fresh)) return;
      const currentRows = fresh?.ok === true ? new Map(fresh.data.rows.map((row) => [row.receipt.receipt_id, row])) : null;
      for (const row of targets) {
        if (!isCurrent()) return;
        const id = row.receipt.receipt_id;
        const current = currentRows?.get(id);
        let outcome: Outcome;
        if (currentRows === null || !canWrite()) {
          outcome = "unverified";
        } else if (current === undefined) {
          outcome = await verifyExistingLink(row);
        } else if (current.receipt.version !== row.receipt.version
          || current.candidate.account_id !== row.candidate.account_id
          || current.candidate.entry_reference !== row.candidate.entry_reference
          || current.candidate.amount !== row.candidate.amount || current.counterparty !== row.counterparty
          || current.candidate.transaction_date !== row.candidate.transaction_date
          || candidateDisplayDate(current.candidate) !== candidateDisplayDate(row.candidate)) {
          outcome = "changed";
        } else {
          const request = confirmRequest(row);
          const token = request === null ? null : store.tryAcquire(id, "confirm");
          if (request === null || token === null) {
            outcome = request === null ? "invalid" : "busy";
          } else {
            let result: BudgetResult<unknown> | undefined;
            try {
              result = await requestResult(() => api.confirmReceipt(request));
              if (!acceptResult(result)) return;
              outcome = !result.ok && !canWrite() ? "unverified" : confirmationOutcome(result);
              if (!result.ok && canWrite()) {
                if (outcome === "changed") {
                  const verified = await verifyExistingLink(row);
                  if (verified === "confirmed") outcome = verified;
                } else if (result.status === 0 || result.status >= 500 || result.error === "budget_uncertain") {
                  const verified = await verifyExistingLink(row);
                  outcome = verified === "changed" ? "unverified" : verified;
                }
              }
            } finally {
              store.release(id, token, isCurrent() ? undefined : (result?.ok === true ? "confirmed" : "error"));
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
    }
  };

  const limitedPreviewNotice = state !== null && "rows" in state && state.truncated
    ? t("budget.receipts.certainMatchesTruncated", { count: state.rows.length })
    : null;

  return (
    <>
      <button ref={opener} type="button" className="budget-primary"
        disabled={disabled} onClick={() => { if (state === null) void loadPreview(); }}>
        {t("budget.receipts.certainMatchesTitle")}
      </button>
      {state === null ? null : (
        <div className="modal-overlay">
          <div ref={dialog} className="modal-card budget-receipt-matches" role="dialog" aria-modal="true"
            aria-labelledby={titleId} tabIndex={-1}>
            <header className="budget-receipt-drawer-head">
              <h3 id={titleId}>{t("budget.receipts.certainMatchesTitle")}</h3>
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
                      {state.rows.map(({ receipt, candidate, amount_delta, counterparty }) => {
                        const id = receipt.receipt_id;
                        const shopName = receiptShopName(receipt);
                        const merchant = isRedactedValue(shopName) ? t("budget.receipts.redactedLabel")
                          : shopName ?? t("budget.receipts.unknownMerchant");
                        const outcome = "outcomes" in state ? state.outcomes.get(id) : undefined;
                        return (
                          <tr key={id}>
                            <td>
                              <input type="checkbox" aria-label={t("budget.receipts.selectRow", { merchant })}
                                aria-describedby={`${titleId}-${id}`}
                                checked={state.selected.has(id)} disabled={state.kind !== "ready"} onChange={(event) => {
                                  const checked = event.currentTarget.checked;
                                  setState((current) => {
                                    if (current?.kind !== "ready") return current;
                                    const selected = new Set(current.selected);
                                    if (checked) selected.add(id);
                                    else selected.delete(id);
                                    return { ...current, selected };
                                  });
                                }} />
                            </td>
                            <td id={`${titleId}-${id}`}>
                              <strong>{merchant}</strong>
                              <span>{receipt.receipt_date ?? "—"}</span>
                              <span className="budget-receipt-match-amount">{receipt.total_amount === null || receipt.currency === null
                                ? "—" : formatAmount(receipt.total_amount, receipt.currency, locale)}</span>
                            </td>
                            <td>
                              <strong>{isRedactedValue(counterparty)
                                ? t("budget.receipts.redactedLabel") : counterparty ?? "—"}</strong>
                              <span>{candidate.transaction_date ?? candidateDisplayDate(candidate) ?? "—"}</span>
                              <span className="budget-receipt-match-amount">
                                {formatAmount(candidate.amount, candidate.currency, locale, candidate.credit_debit_indicator)}
                              </span>
                            </td>
                            <td className="budget-receipt-match-amount">{formatAmount(amount_delta, candidate.currency, locale)}</td>
                            {state.kind === "ready" ? null : (
                              <td>{outcome === undefined ? "—" : outcome === "confirmed"
                                ? t("budget.receipts.statuses.confirmed")
                                : t("budget.receipts.certainMatchesSkipped", { reason: t(SKIP_REASON[outcome]) })}</td>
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
                  <p role="status" className="budget-muted">
                    {t("budget.receipts.bulkProgress", {
                      done: state.outcomes.size - (state.rows.length - state.selected.size),
                      total: state.selected.size,
                    })}
                  </p>
                ) : null}
              </>
            ))}
          </div>
        </div>
      )}
    </>
  );
}
