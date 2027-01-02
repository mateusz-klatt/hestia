// The month at a glance: what is left now, what will be left when the month ends, what can go to savings, and how the
// last month ended. The server calculates every figure (#561, #560). Here they only get a sign, a format and a place.
import { Fragment, useEffect, useRef } from "react";
import type { ReactNode } from "react";
import { t } from "../../i18n";
import type { MessageKey } from "../../i18n/locales/en";
import { formatAmount, formatEstimate } from "../model";
import { clampPercentString, compareCanonical, formatShortDate, isPositiveDecimal, isZero, monthLabel,
  ratioPercentFloor } from "./model";
import type { AnalyticsMonthForecast, AnalyticsMonthForecastAllowance, AnalyticsMonthForecastLeftOut,
  AnalyticsMonthForecastLeftOutItem, AnalyticsMonthForecastPayment, AnalyticsMonthForecastSavings, AnalyticsMonthResult, AnalyticsMonthResultMove,
  AnalyticsMonthlyBudget, AnalyticsMonthlyBudgetIncomeWindow, AnalyticsMonthlyBudgetPassThrough, AnalyticsMonthlyBudgetSummary,
  AnalyticsSavingsRunway, AnalyticsSavingsTransfers } from "./model";
import { holderName } from "./money";

const isNegative = (amount: string) => amount.startsWith("-");
const opposite = (amount: string) => isNegative(amount) ? amount.slice(1) : `-${amount}`;

export function incomeWindowLabel(incomeWindow: AnalyticsMonthlyBudgetIncomeWindow, locale: string): string {
  const monthFormatter = new Intl.DateTimeFormat(locale, { calendar: "gregory", month: "short", timeZone: "UTC" });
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
  if (item.overdue) parts.push(t("budget.monthBudget.overdue"));
  return parts.join(" · ");
}

/** One payment that the daily average counts in part or not at all (#760): day, name, amount, and why. */
export function leftOutLabel(item: AnalyticsMonthForecastLeftOutItem, currency: string, locale: string): string {
  const reason = item.reason === "large"
    ? t("budget.monthBudget.leftOutLarge", { amount: formatAmount(item.counted, currency, locale) })
    : t("budget.monthBudget.leftOutOneOff");
  return [formatShortDate(item.date, locale), item.label ?? t("budget.monthBudget.leftOutNoName"),
    formatAmount(item.amount, currency, locale), reason].join(" · ");
}

/** What the daily average leaves out, so that a person can check it. Older servers don't say. */
function LeftOut({ leftOut, currency, locale }: { leftOut: AnalyticsMonthForecastLeftOut; currency: string; locale: string }) {
  const money = (amount: string) => formatAmount(amount, currency, locale);
  const title = t("budget.monthBudget.leftOut", { amount: money(leftOut.amount) });
  return (
    <>
      {leftOut.limit === null ? null : (
        <p className="budget-muted">{t("budget.monthBudget.leftOutLimit", { amount: money(leftOut.limit) })}</p>
      )}
      {leftOut.items.length === 0 ? null : (
        <>
          <p>{title}</p>
          <ul aria-label={title}>
            {leftOut.items.map((item, index) => (
              <li key={`${item.date}-${String(index)}`}>{leftOutLabel(item, currency, locale)}</li>
            ))}
          </ul>
        </>
      )}
    </>
  );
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

function RemainingTile({ data, summary, chips, locale, children }: {
  data: AnalyticsMonthlyBudget; summary: AnalyticsMonthlyBudgetSummary; chips: readonly string[]; locale: string;
  children: ReactNode;
}) {
  const money = (amount: string) => formatAmount(amount, data.currency, locale);
  const isCurrent = data.period === data.current_month;
  const incomeWindow = data.configuration.income_window;
  const unsettled = data.forecast?.unsettled;
  const percentFloor = ratioPercentFloor(summary.spent, summary.start_budget);
  const meterLabel = t("budget.monthBudget.spentVsBudget");
  return (
    <Tile title={t(isCurrent ? "budget.monthBudget.remainingNow" : "budget.monthBudget.remaining")} chips={chips}>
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
      {children}
    </Tile>
  );
}

/** The week is a week of the month's days. Below that, it is all that the month has left. */
const WEEK_DAYS = 7;

/** What is left once the fixed payments and the booked and blocked spending are paid, per day and per week. */
function AllowanceTile({ allowance, chips, currency, locale }: {
  allowance: AnalyticsMonthForecastAllowance; chips: readonly string[]; currency: string; locale: string;
}) {
  const money = (amount: string) => formatAmount(amount, currency, locale);
  const missing = isNegative(allowance.after_fixed);
  return (
    <Tile title={t(missing ? "budget.monthBudget.afterFixedMissing" : "budget.monthBudget.afterFixed")} chips={chips}>
      <Headline amount={missing ? opposite(allowance.after_fixed) : allowance.after_fixed} alarm={missing}
        currency={currency} locale={locale} />
      <dl>
        <dt>{t("budget.monthBudget.allowanceDaily")}</dt>
        <dd>{money(allowance.daily)}</dd>
        <dt>{t("budget.monthBudget.allowanceWeekly")}</dt>
        <dd>{money(allowance.weekly)}</dd>
      </dl>
      {allowance.days < WEEK_DAYS ? <p className="budget-muted">{t("budget.monthBudget.allowanceShortWeek")}</p> : null}
      <p className="budget-muted">{t("budget.monthBudget.allowanceNote")}</p>
    </Tile>
  );
}

function forecastSentence({ status, runs_out_on: runsOutOn }: AnalyticsMonthForecast): string {
  if (runsOutOn !== null) return t("budget.monthBudget.paceRunsOutDay", { day: Number(runsOutOn.slice(8)) });
  if (status === "already_reached") return t("budget.monthBudget.paceAlreadyReached");
  return t(status === "no_budget" ? "budget.monthBudget.paceNoBudget" : "budget.monthBudget.paceWithinBudget");
}

function ForecastTile({ forecast, remaining, chips, currency, locale }: {
  forecast: AnalyticsMonthForecast | null; remaining: string; chips: readonly string[]; currency: string; locale: string;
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
    <Tile title={title} chips={chips}>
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
        {everyday.left_out === undefined ? null : <LeftOut leftOut={everyday.left_out} currency={currency} locale={locale} />}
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

/** Whether rent pays a part of a mortgage that is still due. A payment kept out of the budget also takes less from it. */
const rentCoversMortgage = (forecast: AnalyticsMonthForecast, passThrough: AnalyticsMonthlyBudgetPassThrough | null) =>
  isPositiveDecimal(passThrough?.unapplied_rent ?? "0")
  && forecast.fixed.items.some((item) => item.source === "mortgage" && item.budget_amount !== item.amount);

/** The low point can precede a deposit. The whole-month totals below it need not add up to that day's balance. */
function accountOutlook(savings: AnalyticsMonthForecastSavings, locale: string, money: (amount: string) => string) {
  const { in_budget: minimum, lowest_on: lowestOn, spare } = savings;
  if (minimum == null || lowestOn == null || spare === null) return null;

  const date = formatShortDate(lowestOn, locale);
  let advice = null;
  if (isZero(spare)) {
    advice = <p>{t("budget.monthBudget.accountNoMove")}</p>;
  } else if (isNegative(spare)) {
    const colour = savings.shortfall_is_minor === true ? "budget-muted" : "budget-warn";
    advice = <p className={colour}>{t("budget.monthBudget.accountGap", { date, amount: money(opposite(spare)) })}</p>;
  }

  const parts = [
    { label: t("budget.monthBudget.accountMinimum", { date }), amount: minimum, always: true },
    { label: t("budget.monthBudget.expectedIncomeTitle"), amount: savings.expected_income },
    { label: t("budget.monthBudget.matchedRent"), amount: savings.rent_cover },
    { label: t("budget.monthBudget.accountEveryday"), amount: savings.everyday_in_budget, always: true },
  ];
  return {
    advice,
    details: (
      <dl>
        {parts.map(({ label, amount, always }) => amount === undefined || (!always && isZero(amount)) ? null : (
          <Fragment key={label}><dt>{label}</dt><dd>{money(amount)}</dd></Fragment>
        ))}
      </dl>
    ),
  };
}

/** Before 0.141.0 spare itself was the projection without further income. Explicit null means unknown. */
function SavingsTile({ savings, rentCovers, end, currency, locale }: {
  savings: AnalyticsMonthForecastSavings; rentCovers: boolean; end: string; currency: string; locale: string;
}) {
  const money = (amount: string) => formatAmount(amount, currency, locale);
  const { spare, at_pace: atPace = spare, left_now: leftNow, in_transit: inTransit = "0" } = savings;
  const outlook = accountOutlook(savings, locale, money);
  return (
    <Tile title={t("budget.monthBudget.accountFunds")}
      chips={savings.status === "partial" ? [t("budget.money.partial")] : []}>
      {leftNow === null ? <p className="budget-muted">{t("budget.money.leftUnknown")}</p> : (
        <>
          <Headline amount={leftNow} currency={currency} locale={locale} />
          <p className="budget-muted">{t("budget.money.leftNow")}</p>
        </>
      )}
      {isZero(inTransit) ? null : (
        <p className="budget-muted">{t("budget.money.inTransit")}: {money(inTransit)}</p>
      )}
      <dl>
        <dt>
          {t("budget.monthBudget.accountSpending")}
          {rentCovers ? <small className="budget-muted"> ({t("budget.monthBudget.alsoCoveredByRent")})</small> : null}
        </dt>
        <dd>{money(savings.still_to_pay)}</dd>
        {atPace === null ? null : (
          <>
            <dt>
              {t("budget.monthBudget.accountProjection", { date: formatShortDate(end, locale) })}
              {spare !== null && isPositiveDecimal(spare) ? <small> · {t("budget.monthBudget.moveToSavings")}</small> : null}
            </dt>
            <dd><strong>{money(atPace)}</strong></dd>
          </>
        )}
      </dl>
      {outlook?.advice}
      <details className="budget-recurring-evidence">
        <summary>{t("budget.monthBudget.forecastDetails")}</summary>
        <p>{t("budget.money.leftNote")}</p>
        {outlook?.details}
        {savings.holders.length === 0 ? null : (
          <dl className="budget-holders" aria-label={t("budget.money.whose")}>
            {savings.holders.map((row) => (
              <Fragment key={`${row.holder?.kind ?? ""}|${row.holder?.name ?? ""}`}>
                <dt>{holderName(row.holder)}</dt>
                <dd>
                  {row.spare === null ? "—" : money(row.spare)}
                  {row.left_now === null ? null : (
                    <small className="budget-muted"><bdi dir="ltr">{money(row.left_now)} − {money(row.still_to_pay)}</bdi></small>
                  )}
                </dd>
              </Fragment>
            ))}
          </dl>
        )}
      </details>
    </Tile>
  );
}

/** Why there is no number of months. A status that this page doesn't know gets no sentence. */
const RUNWAY_WITHOUT_NUMBER: Partial<Record<AnalyticsSavingsRunway["status"], MessageKey>> = {
  no_balance: "budget.money.unavailable",
  no_history: "budget.monthBudget.runwayNoHistory",
  no_spending: "budget.monthBudget.runwayNoSpending",
};

/**
 * For how many months the savings pay for the recent spending if no income came in (#772). The server divides.
 * It is a ratio for orientation and no alarm, so nothing here is red.
 */
function RunwayTile({ runway, currency, locale }: { runway: AnalyticsSavingsRunway; currency: string; locale: string }) {
  const money = (amount: string) => formatAmount(amount, currency, locale);
  const { status, savings, months, balance_date: balanceDate, monthly_spending: spending } = runway;
  const why = RUNWAY_WITHOUT_NUMBER[status];
  const period = { from: monthLabel(runway.from, locale, "short"), to: monthLabel(runway.to, locale, "short") };
  return (
    <Tile title={t("budget.monthBudget.runwayTitle")} chips={status === "partial" ? [t("budget.money.partial")] : []}>
      {months === null ? (why === undefined ? null : <p className="budget-muted">{t(why)}</p>) : (
        <p className="budget-headline" data-alarm={false}>
          {new Intl.NumberFormat(locale, { minimumFractionDigits: 1, maximumFractionDigits: 1 }).format(Number(months))}
        </p>
      )}
      <dl>
        {savings === null ? null : (
          <>
            <dt>
              {t("budget.money.savings")}
              {balanceDate === null ? null : <small className="budget-muted"> ({formatShortDate(balanceDate, locale)})</small>}
            </dt>
            <dd>{money(savings)}</dd>
          </>
        )}
        {spending === null ? null : (
          <>
            <dt>{t("budget.monthBudget.runwaySpending", period)}</dt>
            <dd>{money(spending)}</dd>
          </>
        )}
      </dl>
      <p className="budget-muted">{t("budget.monthBudget.runwayNote")}</p>
    </Tile>
  );
}

/** Saves that a month is settled with savings. Only for people who may edit the budget. */
export interface MonthSettling {
  busy: boolean;
  notice: string | null;
  /** `amount` is the result that the person sees. Null takes the mark back. */
  save: (result: AnalyticsMonthResult, amount: string | null) => void;
}

function whyResultCanChange(reason: AnalyticsMonthResult["waiting_for"][number], date: string): string {
  if (reason === "late_purchases") return t("budget.monthBudget.resultLate", { date });
  return reason === "unread_accounts" ? t("budget.monthBudget.resultUnread", { date }) : t("budget.monthBudget.resultReview");
}

/** What to do about a result, and whether the tile about the accounts already counts all of it. */
interface Advice { text: string; nothingToMove?: boolean; notFree?: boolean; notes: string[]; counted: boolean }

/** The accounts may hold less than a good month left, or enough to pay for a bad one. */
function whatToMove(move: AnalyticsMonthResultMove, canSettle: boolean, money: (amount: string) => string): Advice {
  const { amount, amount_now: now } = move;
  const partly = now !== null && compareCanonical(now, amount) < 0;
  if (move.direction === "from_savings") {
    if (partly && isZero(now)) {
      return { text: t("budget.monthBudget.resultCovered"), nothingToMove: true, notes: [], counted: true };
    }
    const text = t("budget.monthBudget.resultFromSavings", { amount: money(partly ? now : amount) });
    if (now === null) return { text, notes: [t("budget.monthBudget.resultCheck")], counted: false };
    return { text, notes: partly ? [t("budget.monthBudget.resultRest")] : [], counted: true };
  }
  const text = t("budget.monthBudget.resultToSavings", { amount: money(amount) });
  if (now === null) return { text, notes: [t("budget.monthBudget.resultCheck")], counted: false };
  if (!partly) return { text, notes: [], counted: true };
  return { text, notFree: isZero(now), counted: false, notes: [
    isZero(now) ? t("budget.monthBudget.resultNoneFree") : t("budget.monthBudget.resultFree", { amount: money(now) }),
    ...(canSettle ? [t("budget.monthBudget.resultMoved")] : []),
  ] };
}

interface ResultProps {
  result: AnalyticsMonthResult; countedIn: string | null; settling: MonthSettling | undefined; currency: string; locale: string;
}

/** How an ended month is settled with savings. A suggestion only: Hestia never moves money. */
function ResultDetails({ result, countedIn, settling, currency, locale }: ResultProps) {
  const { amount, move, settled } = result;
  const money = (value: string) => formatAmount(value, currency, locale);
  const day = (value: string) => formatShortDate(value, locale);
  const todo = move === null ? null : whatToMove(move, settling !== undefined, money);
  // An older month has no suggestion, but a person can still say that it was settled, also after they took that back.
  const canMark = move !== null || (settled === null && !isZero(amount));
  const actions = useRef<HTMLDivElement>(null);
  const busy = settling?.busy ?? false;
  const wasBusy = useRef(busy);
  useEffect(() => {
    // The pressed button is gone, so the keyboard would have to start at the top of the page again.
    if (wasBusy.current && !busy && document.activeElement === document.body) actions.current?.querySelector("button")?.focus();
    wasBusy.current = busy;
  }, [busy]);
  return (
    <>
      {settled === null ? null : (
        <p>
          {move === null
            ? t("budget.monthBudget.resultSettled", { date: day(settled.on) })
            : t("budget.monthBudget.resultChanged", { date: day(settled.on), amount: money(settled.amount) })}
        </p>
      )}
      {todo === null ? null : (
        <>
          <p>{todo.nothingToMove || todo.notFree ? todo.text : <strong>{todo.text}</strong>}{todo.notes.map((note) => ` ${note}`)}</p>
          <p className="budget-muted">
            {[...(todo.nothingToMove ? [] : [t("budget.monthBudget.resultOnlyShown")]),
              ...(countedIn !== null && todo.counted ? [t("budget.monthBudget.resultCounted", { title: countedIn })] : []),
            ].join(" ")}
          </p>
        </>
      )}
      {settled === null && isZero(amount) ? <p>{t("budget.monthBudget.resultNothing")}</p> : null}
      {result.waiting_for.map((reason) => (
        <p key={reason} className="budget-muted">{whyResultCanChange(reason, day(result.final_on))}</p>
      ))}
      {settling === undefined || (!canMark && settled === null) ? null : (
        <div className="budget-actions" ref={actions}>
          {!canMark ? null : (
            <button type="button" disabled={busy} onClick={() => { settling.save(result, amount); }}>
              {t("budget.monthBudget.resultSettle")}
            </button>
          )}
          {settled === null ? null : (
            <button type="button" disabled={busy} onClick={() => { settling.save(result, null); }}>
              {t("budget.transfers.actions.undo")}
            </button>
          )}
        </div>
      )}
      {settling === undefined || settling.notice === null ? null : (
        <p className="budget-notice" role="alert">{settling.notice}</p>
      )}
    </>
  );
}

function ResultTile(props: ResultProps) {
  const { result, currency, locale } = props;
  return (
    <Tile title={t("budget.monthBudget.resultTitle", { month: monthLabel(result.period, locale) })}
      chips={result.status === "provisional" ? [t("budget.monthBudget.provisional")] : []}>
      <Headline amount={result.amount} alarm={result.move !== null && isNegative(result.amount)} currency={currency} locale={locale} />
      <ResultDetails {...props} />
    </Tile>
  );
}

/** What went to savings and came from there. It is neither spending nor income, so it has its own place. */
function TransfersTile({ transfers, currency, locale }: {
  transfers: AnalyticsSavingsTransfers; currency: string; locale: string;
}) {
  const { to_savings: saved, from_savings: taken, net, unknown } = transfers;
  const known = saved === null || taken === null || net === null ? null : [
    { label: t("budget.monthBudget.toSavings"), amount: saved },
    { label: t("budget.monthBudget.fromSavings"), amount: taken },
    ...(isZero(saved) || isZero(taken) ? [] : [{ label: t("budget.monthBudget.savingsDifference"), amount: net }]),
  ];
  const unclear = [
    { label: t("budget.monthBudget.toUnknown"), amount: unknown.outgoing },
    { label: t("budget.monthBudget.fromUnknown"), amount: unknown.incoming },
  ].filter((row) => !isZero(row.amount));
  if (known === null && unclear.length === 0) return null;
  return (
    <Tile title={t("budget.monthBudget.savingsTransfers")}
      chips={transfers.status === "partial" ? [t("budget.money.partial")] : []}>
      {known === null ? <p className="budget-muted">{t("budget.monthBudget.savingsUnknown")}</p> : null}
      <dl>
        {[...(known ?? []), ...unclear].map((row) => (
          <Fragment key={row.label}><dt>{row.label}</dt><dd>{formatAmount(row.amount, currency, locale)}</dd></Fragment>
        ))}
      </dl>
      <p className="budget-muted">{t("budget.monthBudget.savingsNote")}</p>
    </Tile>
  );
}

export function MonthSummary({ data, summary, locale, settling }: {
  data: AnalyticsMonthlyBudget; summary: AnalyticsMonthlyBudgetSummary; locale: string;
  settling?: MonthSettling | undefined;
}) {
  const forecast = data.period === data.current_month ? data.forecast : undefined;
  const savings = forecast?.savings ?? null;
  const result = data.month_result ?? null;
  const resultProps = result === null ? null : {
    result, settling, locale, currency: data.currency,
    countedIn: savings === null || savings.spare === null ? null : t("budget.monthBudget.accountFunds"),
  };
  // A month that has ended shows its own result: that is the same amount as what remains, so one tile says both.
  const own = result?.period === data.period ? resultProps : null;
  const provisional = data.coverage.provisional || own?.result.status === "provisional"
    ? [t("budget.monthBudget.provisional")] : [];
  const partialIncome = data.expected_income?.status === "partial" ? [t("budget.monthBudget.partialIncome")] : [];
  return (
    <section className="budget-summary" aria-label={t("budget.monthBudget.summaryTitle")}>
      <RemainingTile data={data} summary={summary} chips={provisional} locale={locale}>
        {own === null ? null : <ResultDetails {...own} />}
      </RemainingTile>
      {forecast?.allowance === undefined || forecast.status === "no_budget" ? null : (
        <AllowanceTile allowance={forecast.allowance} chips={[...provisional, ...partialIncome]} currency={data.currency}
          locale={locale} />
      )}
      {forecast === undefined ? null : (
        <ForecastTile forecast={forecast} remaining={summary.remaining} currency={data.currency} locale={locale}
          chips={[...provisional, ...partialIncome]} />
      )}
      {forecast?.savings ? (
        <SavingsTile savings={forecast.savings} end={data.end} currency={data.currency} locale={locale}
          rentCovers={rentCoversMortgage(forecast, data.pass_through)} />
      ) : null}
      {data.savings_runway ? <RunwayTile runway={data.savings_runway} currency={data.currency} locale={locale} /> : null}
      {resultProps === null || own !== null ? null : <ResultTile {...resultProps} />}
      {data.savings_transfers === undefined ? null : (
        <TransfersTile transfers={data.savings_transfers} currency={data.currency} locale={locale} />
      )}
    </section>
  );
}
