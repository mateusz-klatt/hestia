// Payslips API view over the verified Budget gate in ./api, so every payslip read and write inherits
// snapshot verification, expected-actor headers, lock checks and stale-read aborts.
import { budgetApi } from "./api";
import type { BudgetApi, BudgetResult, PayslipApiKey } from "./api";
import { PAYSLIP_PAGE_LIMIT, isPayslipsDisabled } from "./payslips_model";

export type PayslipsApi = Required<Pick<BudgetApi, PayslipApiKey>>;

/** The payslip routes of a budget API, or null when it does not offer every one of them. */
export function payslipsApiOf(api: Partial<Pick<BudgetApi, PayslipApiKey>>): PayslipsApi | null {
  const { payslipParseText, payslipParsePdf, payslipConfirm, payslipsList, payslipDetail, payslipDelete,
    payslipLinkCandidates, payslipLink, payslipUnlink } = api;
  if (payslipParseText === undefined || payslipParsePdf === undefined || payslipConfirm === undefined
    || payslipsList === undefined || payslipDetail === undefined || payslipDelete === undefined
    || payslipLinkCandidates === undefined || payslipLink === undefined || payslipUnlink === undefined) {
    return null;
  }
  return { payslipParseText, payslipParsePdf, payslipConfirm, payslipsList, payslipDetail, payslipDelete,
    payslipLinkCandidates, payslipLink, payslipUnlink };
}

export type PayslipProbe = "available" | "disabled" | "unavailable";

/** One cheap list call: "disabled" for the flag-off 404, "unavailable" for any other failure. */
export async function probePayslips(api: Pick<PayslipsApi, "payslipsList">): Promise<PayslipProbe> {
  const result: BudgetResult<unknown> = await api.payslipsList({ limit: 1 });
  if (result.ok) return "available";
  return isPayslipsDisabled(result) ? "disabled" : "unavailable";
}

export const DEFAULT_PAYSLIP_LIST = { limit: PAYSLIP_PAGE_LIMIT } as const;

export const payslipsApi = payslipsApiOf(budgetApi);
