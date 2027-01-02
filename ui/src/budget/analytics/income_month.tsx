// Asks about an income that came early or late and may be part of the wrong month's budget (#562). The server finds such
// payments, a person decides.
import { Fragment, useLayoutEffect, useRef } from "react";
import { t } from "../../i18n";
import { formatAmount } from "../model";
import type { BudgetAccount, BudgetConnection } from "../model";
import { ANALYTICS_ERROR, RELOAD_ERRORS, accountName, formatShortDate, monthLabel } from "./model";
import type { AnalyticsIncomeSuggestion } from "./model";

/** An answer that was sent. The error is null when the server has saved it. */
export interface IncomeAnswer { income: AnalyticsIncomeSuggestion; month: string; error: string | null }

function answerText({ income, month, error }: IncomeAnswer, currency: string, locale: string): string {
  if (error === null) {
    return [formatShortDate(income.posted_on, locale), formatAmount(income.amount, currency, locale),
      t("budget.transactions.budgetMonthValue", { month: monthLabel(month, locale) })].join(" · ");
  }
  if (error === ANALYTICS_ERROR.sourceChanged) return t("budget.transactions.changed");
  return t(RELOAD_ERRORS.has(error) || error === ANALYTICS_ERROR.invalidRequest
    ? "budget.transactions.conflict" : "budget.transactions.saveError");
}

type AnswerIncome = (income: AnalyticsIncomeSuggestion, month: string) => void;

function Question({ income, account, category, currency, locale, busy, onAnswer }: {
  income: AnalyticsIncomeSuggestion; account: string; category: string; currency: string; locale: string; busy: boolean;
  onAnswer: AnswerIncome | undefined;
}) {
  const title = t("budget.monthBudget.incomeMonthTitle");
  const date = formatShortDate(income.posted_on, locale);
  const amount = formatAmount(income.amount, currency, locale);
  const suggested = monthLabel(income.suggested_period, locale);
  const facts = [
    { label: t("budget.transactions.date"), value: date },
    { label: t("budget.transactions.account"), value: account },
    { label: t("budget.transactions.category"), value: category },
    { label: t("budget.transactions.amount"), value: amount },
    { label: t("budget.transactions.budgetMonth"), value: monthLabel(income.period, locale) },
    { label: t("budget.monthBudget.incomeMonthOther"), value: suggested },
  ];
  const answers = [
    { label: t("budget.monthBudget.incomeMonthChange", { month: suggested }), month: income.suggested_period },
    { label: t("budget.monthBudget.incomeMonthLeave"), month: income.period },
  ];
  return (
    <article className="budget-total budget-income-question" aria-label={`${title} ${date}, ${amount}`}>
      <h4>{title}</h4>
      <dl>
        {facts.map((fact) => <Fragment key={fact.label}><dt>{fact.label}</dt><dd>{fact.value}</dd></Fragment>)}
      </dl>
      <p className="budget-muted">{t("budget.monthBudget.incomeMonthWhy")}</p>
      {onAnswer === undefined ? null : (
        <>
          <p className="budget-muted">{t("budget.monthBudget.incomeMonthHow")}</p>
          <div className="budget-actions">
            {answers.map((answer) => (
              <button key={answer.month} type="button" disabled={busy} aria-label={`${answer.label}, ${date}, ${amount}`}
                onClick={() => { onAnswer(income, answer.month); }}>{answer.label}</button>
            ))}
          </div>
        </>
      )}
    </article>
  );
}

/** One card per question, and above them what became of the last answer. */
export function IncomeSuggestions({ suggestions, answer, busy, currency, accounts, connections, categoryMap, locale, onAnswer }: {
  suggestions: readonly AnalyticsIncomeSuggestion[];
  answer: IncomeAnswer | null;
  busy: boolean;
  currency: string;
  accounts: readonly BudgetAccount[];
  connections: readonly BudgetConnection[];
  categoryMap: ReadonlyMap<string, string>;
  locale: string;
  /** Undefined hides the buttons. */
  onAnswer: AnswerIncome | undefined;
}) {
  const cards = useRef<HTMLDivElement>(null);
  const message = useRef<HTMLParagraphElement>(null);
  useLayoutEffect(() => {
    // The pressed button is disabled and goes away with its card, so the keyboard would start at the top of the page
    // again. A control that somebody has moved to meanwhile keeps the focus.
    const focused = document.activeElement;
    if (focused === document.body || cards.current?.contains(focused) === true) message.current?.focus();
  }, [answer]);
  return (
    <>
      {answer === null ? null : (
        <p className="budget-notice" role={answer.error === null ? "status" : "alert"} tabIndex={-1} ref={message}>
          {answerText(answer, currency, locale)}
        </p>
      )}
      {suggestions.length === 0 ? null : (
        <div className="budget-totals" ref={cards}>
          {suggestions.map((income) => (
            <Question key={`${income.account_id}/${income.entry_reference}`} income={income} currency={currency} locale={locale}
              account={accountName(accounts, connections, income.account_id, t("budget.transactions.account"))}
              category={categoryMap.get(income.category_id) ?? t("budget.monthBudget.incomeCategoryFallback")}
              busy={busy} onAnswer={onAnswer} />
          ))}
        </div>
      )}
    </>
  );
}
