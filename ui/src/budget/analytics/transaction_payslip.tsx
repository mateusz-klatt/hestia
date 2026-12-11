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

type Identity = Pick<AnalyticsTransaction, "account_id" | "entry_reference">;
type Found = { state: "none" } | { state: "failed" } | { state: "shown"; detail: PayslipDetail };

function links(payslip: PayslipSummary, row: Identity): boolean {
  return payslip.linked_transaction?.account_id === row.account_id
    && payslip.linked_transaction.entry_reference === row.entry_reference;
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
      if (!result.ok) return { state: onAccessLoss(result) ? "none" : "failed" };
      // It may have been unlinked since the list was read.
      return links(result.data.payslip, row) ? { state: "shown", detail: result.data.payslip } : { state: "none" };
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

/** The payslip linked to one credit, or nothing. Give it a key per transaction. */
export function EntryPayslip({ payslips, accountId, entryReference, locale }: {
  payslips: TransactionPayslips; accountId: string; entryReference: string; locale: string;
}) {
  const [found, setFound] = useState<Found>({ state: "none" });
  useEffect(() => {
    let active = true;
    const finish = (next: Found) => { if (active) setFound(next); };
    void findPayslip(payslips, { account_id: accountId, entry_reference: entryReference }, () => active)
      .then(finish, () => { finish({ state: "failed" }); });
    return () => { active = false; };
  }, [payslips, accountId, entryReference]);
  if (found.state === "none") return null;
  const period = found.state === "shown" ? formatPeriod(found.detail.pay_period, locale) : null;
  return (
    <section className="budget-entry-documents budget-entry-payslip">
      <h4>{found.state === "failed" ? t("budget.payslips.title")
        : period === null ? t("budget.payslips.detailTitleNoPeriod") : t("budget.payslips.detailTitle", { period })}</h4>
      {found.state === "failed" ? <p className="budget-muted">{t("budget.payslips.errors.generic")}</p>
        : <PayslipBreakdown detail={found.detail} locale={locale} />}
    </section>
  );
}
