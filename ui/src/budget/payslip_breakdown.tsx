import { Fragment } from "react";
import { t } from "../i18n";
import { formatAmount } from "./model";
import { PAYSLIP_COMPONENT_KEYS, PAYSLIP_CURRENCY } from "./payslips_model";
import type { PayslipDetail } from "./payslips_model";
import "./payslips.css";

/** How one payslip's gross pay becomes net pay. */
export function PayslipBreakdown({ detail, locale }: { detail: PayslipDetail; locale: string }) {
  const money = (amount: string | null) =>
    amount === null ? t("budget.monthBudget.noValue") : formatAmount(amount, PAYSLIP_CURRENCY, locale);
  return (
    <dl className="budget-payslip-breakdown">
      <dt>{t("budget.payslips.gross")}</dt>
      <dd className="budget-payslip-amount">{money(detail.gross_amount)}</dd>
      <dt>{t("budget.payslips.pitAdvance")}</dt>
      <dd className="budget-payslip-amount">{money(detail.pit_advance)}</dd>
      <dt>{t("budget.payslips.social")}</dt>
      <dd className="budget-payslip-amount">{money(detail.social_employee)}</dd>
      <dt>{t("budget.payslips.health")}</dt>
      <dd className="budget-payslip-amount">{money(detail.health)}</dd>
      {detail.components.map((part) => (
        <Fragment key={part.code}>
          <dt>{t(PAYSLIP_COMPONENT_KEYS[part.code])}</dt>
          <dd className="budget-payslip-amount">{money(part.amount)}</dd>
        </Fragment>
      ))}
      <dt><strong>{t("budget.payslips.net")}</strong></dt>
      <dd className="budget-payslip-amount"><strong>{money(detail.net_amount)}</strong></dd>
    </dl>
  );
}
