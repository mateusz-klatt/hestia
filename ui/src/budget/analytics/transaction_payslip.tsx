import { useEffect, useState } from "react";
import { t } from "../../i18n";
import { PayslipBreakdown } from "../payslip_breakdown";
import type { PayslipsApi } from "../payslips_api";
import { PAYSLIP_CURRENCY, formatPeriod } from "../payslips_model";
import type { PayslipDetail, PayslipSummary } from "../payslips_model";
import type { AnalyticsTransaction } from "./model";

/** The budget owner's payslips. Absent for anyone else, and while payslips are off. */
export interface TransactionPayslips {
  api: Pick<PayslipsApi, "payslipsList" | "payslipDetail">;
  /** True when the result ended access to payslips. */
  onAccessLoss: (result: { ok: boolean; status?: number; error?: string }) => boolean;
}

const PAGE_LIMIT = 100;

type Identity = Pick<AnalyticsTransaction, "account_id" | "entry_reference" | "fingerprint">;
type Found = { state: "none" } | { state: "failed" } | { state: "shown"; detail: PayslipDetail };

/** A credit the bank has corrected since it was linked no longer matches. */
function links(payslip: PayslipSummary, row: Identity): boolean {
  return payslip.linked_transaction?.account_id === row.account_id
    && payslip.linked_transaction.entry_reference === row.entry_reference
    && payslip.linked_transaction.fingerprint === row.fingerprint;
}

async function findPayslip({ api, onAccessLoss }: TransactionPayslips, row: Identity, active: () => boolean): Promise<Found> {
  const seen = new Set<string>();
  let cursor: string | null = null;
  do {
    const page = await api.payslipsList({ limit: PAGE_LIMIT, cursor });
    if (!active()) return { state: "none" };
    if (!page.ok) return { state: onAccessLoss(page) ? "none" : "failed" };
    const match = page.data.payslips.find((payslip) => links(payslip, row));
    if (match !== undefined) {
      const result = await api.payslipDetail(match.id);
      if (!active()) return { state: "none" };
      if (!result.ok) {
        if (result.error === "budget_payslip_not_found") return { state: "none" };
        return { state: onAccessLoss(result) ? "none" : "failed" };
      }
      // Every link change raises the version: show only the payslip the list matched.
      return result.data.payslip.version === match.version ? { state: "shown", detail: result.data.payslip } : { state: "none" };
    }
    cursor = page.data.next_cursor;
    if (cursor !== null) {
      if (seen.has(cursor)) return { state: "failed" };
      seen.add(cursor);
    }
  } while (cursor !== null);
  return { state: "none" };
}

/** Only a złoty credit can carry a payslip. */
export function canCarryPayslip(row: AnalyticsTransaction): boolean {
  return row.credit_debit_indicator === "CRDT" && row.currency === PAYSLIP_CURRENCY;
}

/** The payslip linked to one credit, or nothing. Give it a key per transaction and fingerprint. */
export function EntryPayslip({ payslips, accountId, entryReference, fingerprint, locale }: {
  payslips: TransactionPayslips; accountId: string; entryReference: string; fingerprint: string; locale: string;
}) {
  const [found, setFound] = useState<Found>({ state: "none" });
  useEffect(() => {
    let active = true;
    const finish = (next: Found) => { if (active) setFound(next); };
    void findPayslip(payslips, { account_id: accountId, entry_reference: entryReference, fingerprint }, () => active)
      .then(finish, () => { finish({ state: "failed" }); });
    return () => { active = false; };
  }, [payslips, accountId, entryReference, fingerprint]);
  const period = found.state === "shown" ? formatPeriod(found.detail.pay_period, locale) : null;
  // The status region stays mounted so that a late answer is announced, without the amounts.
  return (
    <section className={found.state === "none" ? undefined : "budget-entry-documents budget-entry-payslip"}>
      <div role="status">
        {found.state === "none" ? null : (
          <h4>{found.state === "failed" ? t("budget.payslips.title")
            : period === null ? t("budget.payslips.detailTitleNoPeriod") : t("budget.payslips.detailTitle", { period })}</h4>
        )}
        {found.state === "failed" ? <p className="budget-muted">{t("budget.payslips.errors.generic")}</p> : null}
      </div>
      {found.state === "shown" ? <PayslipBreakdown detail={found.detail} locale={locale} /> : null}
    </section>
  );
}
