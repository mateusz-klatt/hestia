// The month at a glance: what is left now, what will be left when the month ends, and what can go to savings.
// The server calculates every figure (#561). Here they only get a sign, a format and a place.
import { Fragment } from "react";
import type { ReactNode } from "react";
import { t } from "../../i18n";
import { formatAmount, formatEstimate } from "../model";
import { clampPercentString, formatShortDate, isPositiveDecimal, isZero, ratioPercentFloor } from "./model";
import type { AnalyticsMonthForecast, AnalyticsMonthForecastPayment, AnalyticsMonthForecastSavings,
  AnalyticsMonthlyBudget, AnalyticsMonthlyBudgetIncomeWindow, AnalyticsMonthlyBudgetSummary } from "./model";
import { holderName } from "./money";

const isNegative = (amount: string) => amount.startsWith("-");
const opposite = (amount: string) => isNegative(amount) ? amount.slice(1) : `-${amount}`;

function incomeWindowLabel(incomeWindow: AnalyticsMonthlyBudgetIncomeWindow, locale: string): string {
  const monthFormatter = new Intl.DateTimeFormat(locale, { month: "short", timeZone: "UTC" });
  const formatDay = (value: string) => {
    const parsed = new Date(`${value}T00:00:00Z`);
    return `${String(parsed.getUTCDate())} ${monthFormatter.format(parsed)}`;
  };
  return `${formatDay(incomeWindow.start)} – ${formatDay(incomeWindow.end)}`;
}

/** One fixed payment as text: day, name, amount, and what of it the budget pays when rent covers a part. */
export function fixedPaymentLabel(item: AnalyticsMonthForecastPayment, currency: string, locale: string): string {
  const format = item.source === "mortgage" ? formatAmount : formatEstimate;
  const parts = [formatShortDate(item.expected_date, locale), item.label, format(item.amount, currency, locale)];
  if (item.budget_amount !== item.amount) {
    parts.push(t("budget.monthBudget.fromBudget", { amount: format(item.budget_amount, currency, locale) }));
  }
  if (item.approximate) parts.push(t("budget.monthBudget.approximate"));
  parts.push(t(item.overdue ? "budget.monthBudget.overdue" : "budget.monthBudget.upcoming"));
  return parts.join(" · ");
}

function Tile({ title, chips = [], children }: { title: string; chips?: readonly string[]; children: ReactNode }) {
  return (
    <article className="budget-total" aria-label={title}>
      <div className="budget-limit-main">
        <h4>{title}</h4>
        {chips.map((chip) => <span key={chip} className="budget-chip budget-warn">{chip}</span>)}
      </div>
      {children}
    </article>
  );
}

function Headline({ amount, alarm = isNegative(amount), currency, locale }: {
  amount: string; alarm?: boolean; currency: string; locale: string;
}) {
  return (
    <p className="budget-headline" data-alarm={alarm}>
      {alarm ? <span aria-hidden="true">⚠ </span> : null}{formatAmount(amount, currency, locale)}
    </p>
  );
}

function RemainingTile({ data, summary, locale }: {
  data: AnalyticsMonthlyBudget; summary: AnalyticsMonthlyBudgetSummary; locale: string;
}) {
  const money = (amount: string) => formatAmount(amount, data.currency, locale);
  const isCurrent = data.period === data.current_month;
  const incomeWindow = data.configuration.income_window;
  const unsettled = data.forecast?.unsettled;
  const percentFloor = ratioPercentFloor(summary.spent, summary.start_budget);
  const meterLabel = t("budget.monthBudget.spentVsBudget");
  return (
    <Tile title={t(isCurrent ? "budget.monthBudget.remainingNow" : "budget.monthBudget.remaining")}
      chips={data.coverage.provisional ? [t("budget.monthBudget.provisional")] : []}>
      <Headline amount={summary.remaining} currency={data.currency} locale={locale} />
      <dl>
        <dt>
          {t("budget.monthBudget.budgetReceived")}
          {incomeWindow ? <small className="budget-muted"> ({incomeWindowLabel(incomeWindow, locale)})</small> : null}
        </dt>
        <dd>{money(summary.start_budget)}</dd>
        <dt>{t(isCurrent ? "budget.monthBudget.spentToDate" : "budget.monthBudget.spentClosed")}</dt>
        <dd>{money(summary.spent)}</dd>
        {unsettled === undefined || isZero(unsettled.amount) ? null : (
          <>
            <dt>
              {t("budget.monthBudget.notBookedYet")}
              {unsettled.complete ? null : <small className="budget-muted"> ({t("budget.monthBudget.notBookedPartly")})</small>}
            </dt>
            <dd>{money(unsettled.amount)}</dd>
          </>
        )}
      </dl>
      {isPositiveDecimal(summary.start_budget) ? (
        <div className="budget-limit-meter">
          <progress value={clampPercentString(percentFloor)} max={100} aria-label={meterLabel} />
          <span className="budget-muted">{meterLabel}: {percentFloor}%</span>
        </div>
      ) : null}
    </Tile>
  );
}

function forecastSentence({ status, runs_out_on: runsOutOn }: AnalyticsMonthForecast): string {
  if (runsOutOn !== null) return t("budget.monthBudget.paceRunsOutDay", { day: Number(runsOutOn.slice(8)) });
  if (status === "already_reached") return t("budget.monthBudget.paceAlreadyReached");
  return t(status === "no_budget" ? "budget.monthBudget.paceNoBudget" : "budget.monthBudget.paceWithinBudget");
}

function ForecastTile({ forecast, remaining, partialIncome, currency, locale }: {
  forecast: AnalyticsMonthForecast | null; remaining: string; partialIncome: boolean; currency: string; locale: string;
}) {
  const title = t("budget.monthBudget.monthEndForecast");
  if (forecast === null) {
    return <Tile title={title}><p className="budget-muted">{t("budget.monthBudget.forecastTooShort")}</p></Tile>;
  }
  const { everyday, fixed, month_end: monthEnd } = forecast;
  const money = (amount: string) => formatAmount(amount, currency, locale);
  const parts = [
    { label: t("budget.monthBudget.remainingNow"), amount: remaining, always: true },
    { label: t("budget.monthBudget.expectedIncomeTitle"), amount: forecast.expected_income },
    { label: t("budget.monthBudget.notBookedYet"), amount: opposite(forecast.unsettled.amount) },
    { label: t("budget.monthBudget.fixedPaymentsDue"), amount: opposite(fixed.budget_amount) },
    { label: t("budget.monthBudget.everydaySpending"), amount: opposite(everyday.expected), always: true },
  ].filter((part) => part.always === true || !isZero(part.amount));
  return (
    <Tile title={title} chips={partialIncome ? [t("budget.monthBudget.partialIncome")] : []}>
      <Headline amount={monthEnd.remaining} currency={currency} locale={locale} />
      <p className={forecast.status === "within_budget" ? undefined : "budget-warn"}>{forecastSentence(forecast)}</p>
      <details className="budget-recurring-evidence">
        <summary>{t("budget.monthBudget.forecastDetails")}</summary>
        <dl>
          {parts.map((part) => <Fragment key={part.label}><dt>{part.label}</dt><dd>{money(part.amount)}</dd></Fragment>)}
          <dt><strong>{title}</strong></dt>
          <dd><strong>{money(monthEnd.remaining)}</strong></dd>
        </dl>
        <p>
          {t("budget.monthBudget.everydayNote", {
            amount: money(everyday.daily),
            start: formatShortDate(everyday.start, locale),
            end: formatShortDate(everyday.end, locale),
          })}
        </p>
        {fixed.items.length === 0 ? null : (
          <ul aria-label={t("budget.monthBudget.fixedPaymentsDue")}>
            {fixed.items.map((item, index) => (
              <li key={`${item.expected_date}-${String(index)}`} className={item.overdue ? "budget-warn" : undefined}>
                {fixedPaymentLabel(item, currency, locale)}
              </li>
            ))}
          </ul>
        )}
      </details>
    </Tile>
  );
}

function SavingsTile({ savings, rentCovers, currency, locale }: {
  savings: AnalyticsMonthForecastSavings; rentCovers: boolean; currency: string; locale: string;
}) {
  const money = (amount: string) => formatAmount(amount, currency, locale);
  const { spare, left_now: leftNow } = savings;
  const missing = spare !== null && isNegative(spare);
  return (
    <Tile title={t(missing ? "budget.monthBudget.missingOnAccounts" : "budget.monthBudget.moveToSavings")}
      chips={savings.status === "partial" ? [t("budget.money.partial")] : []}>
      {spare === null
        ? <p className="budget-muted">{t("budget.money.leftUnknown")}</p>
        : <Headline amount={missing ? opposite(spare) : spare} alarm={missing} currency={currency} locale={locale} />}
      <dl>
        {leftNow === null ? null : <><dt>{t("budget.money.leftNow")}</dt><dd>{money(leftNow)}</dd></>}
        <dt>
          {t("budget.monthBudget.stillToPay")}
          {rentCovers ? <small className="budget-muted"> ({t("budget.monthBudget.alsoCoveredByRent")})</small> : null}
        </dt>
        <dd>{money(savings.still_to_pay)}</dd>
      </dl>
      {savings.holders.length === 0 ? null : (
        <dl className="budget-holders" aria-label={t("budget.money.whose")}>
          {savings.holders.map((row) => (
            <Fragment key={`${row.holder?.kind ?? ""}|${row.holder?.name ?? ""}`}>
              <dt>{holderName(row.holder)}</dt>
              <dd data-alarm={row.spare !== null && isNegative(row.spare)}>
                {row.spare === null ? "—" : money(row.spare)}
                {row.left_now === null ? null : (
                  <small className="budget-muted">{money(row.left_now)} − {money(row.still_to_pay)}</small>
                )}
              </dd>
            </Fragment>
          ))}
        </dl>
      )}
    </Tile>
  );
}

export function MonthSummary({ data, summary, locale }: {
  data: AnalyticsMonthlyBudget; summary: AnalyticsMonthlyBudgetSummary; locale: string;
}) {
  const forecast = data.period === data.current_month ? data.forecast : undefined;
  const savings = forecast?.savings ?? null;
  return (
    <section className="budget-summary" aria-label={t("budget.monthBudget.summaryTitle")}>
      <RemainingTile data={data} summary={summary} locale={locale} />
      {forecast === undefined ? null : (
        <ForecastTile forecast={forecast} remaining={summary.remaining} currency={data.currency} locale={locale}
          partialIncome={data.expected_income?.status === "partial"} />
      )}
      {savings === null ? null : (
        <SavingsTile savings={savings} currency={data.currency} locale={locale}
          rentCovers={forecast?.fixed.amount !== forecast?.fixed.budget_amount} />
      )}
    </section>
  );
}
