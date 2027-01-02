// What is on each account now, what came in there, and what is owed on cards. The server does the arithmetic.
import { Fragment, useEffect, useRef, useState } from "react";
import { t } from "../../i18n";
import type { BudgetApi } from "../api";
import { formatAmount, when } from "../model";
import { compareCurrencies, formatDate, formatShortDate, isZero, monthLabel } from "./model";
import type { AnalyticsMoney, AnalyticsMoneyAccount, AnalyticsMoneyHolder, AnalyticsMoneyTotal } from "./model";

type Shown = { state: "loading" | "error" | "unavailable" } | { state: "ready"; data: AnalyticsMoney };

export interface MoneyPanelProps {
  api: Pick<BudgetApi, "money"> & Partial<Pick<BudgetApi, "connections">>;
  locale: string;
  revision: number;
  onAccessLoss: (result: { ok: boolean; status?: number; error?: string }) => boolean;
}

const mainCurrencyFirst = (totals: readonly AnalyticsMoneyTotal[]) =>
  [...totals].sort((a, b) => compareCurrencies(a.currency, b.currency));

export function MoneyPanel({ api, locale, revision, onAccessLoss }: MoneyPanelProps) {
  const [shown, setShown] = useState<Shown>({ state: "loading" });
  const generation = useRef(0);
  const unsupportedApi = useRef<MoneyPanelProps["api"] | null>(null);

  useEffect(() => {
    if (unsupportedApi.current === api) return;
    const token = ++generation.current;
    void (async () => {
      const result = await api.money();
      if (!result.ok && result.status === 403 && result.error !== "budget_disabled"
          && result.error !== "budget_browser_session_required" && api.connections !== undefined) {
        // Pre-0.109 servers do not classify /api/budget/analytics/money, so their fail-closed middleware
        // refuses non-admin delegates with 403 while budget.view remains valid. Probe budget.view first.
        const probe = await api.connections();
        if ((!probe.ok && onAccessLoss(probe)) || token !== generation.current) return;
        if (probe.ok) {
          unsupportedApi.current = api;
          setShown({ state: "unavailable" });
        } else {
          setShown({ state: "error" });
        }
        return;
      }
      if (onAccessLoss(result) || token !== generation.current) return;
      if (result.ok) {
        const payload: unknown = result.data;
        if (typeof payload === "object" && payload !== null
            && Array.isArray((payload as AnalyticsMoney).accounts)
            && Array.isArray((payload as AnalyticsMoney).totals)) {
          setShown({ state: "ready", data: result.data });
        } else {
          setShown({ state: "error" });
        }
      } else if (result.status === 404 && result.error !== "budget_analytics_disabled") {
        unsupportedApi.current = api;
        setShown({ state: "unavailable" });
      } else {
        setShown({ state: "error" });
      }
    })();
    return () => { generation.current += 1; };
  }, [api, revision, onAccessLoss]);

  if (shown.state === "unavailable"
      || (shown.state === "ready" && shown.data.accounts.length === 0 && shown.data.totals.length === 0)) {
    return null;
  }

  const title = t("budget.money.title");
  // Each account exposes one currency, so an incomplete balance can affect any aggregate.
  const balancesUsable = shown.state === "ready" && shown.data.accounts.length > 0
    && shown.data.accounts.every((account) => account.status === "available" && account.currency != null
      && (account.kind === "credit_card" ? account.debt : account.available) != null);
  return (
    <section className="budget-month" aria-label={title}>
      <h4>{title}</h4>
      {shown.state === "loading" ? <p className="budget-muted" role="status">{t("budget.money.loading")}</p> : null}
      {shown.state === "error" ? <p className="budget-notice" role="alert">{t("budget.money.error")}</p> : null}
      {shown.state === "ready" ? (
        <>
          <p className="budget-muted">
            {t("budget.money.periodNote", {
              date: formatDate(shown.data.evaluation_date, locale), month: monthLabel(shown.data.period, locale),
            })}
          </p>
          <div className="budget-totals">
            {mainCurrencyFirst(shown.data.totals).map((total) => (
              <TotalCard key={total.currency} total={total} locale={locale} balancesUsable={balancesUsable} />
            ))}
          </div>
          {(shown.data.in_transit ?? []).filter((item) => !item.counted).map((item) => (
            <p key={`${item.from_account_id}|${item.to_account_id}|${item.date}|${item.amount}`} className="budget-muted">
              {t("budget.money.inTransitNotCounted", {
                amount: formatAmount(item.amount, item.currency, locale), date: formatShortDate(item.date, locale),
              })}
            </p>
          ))}
          <HolderTable holders={shown.data.holders ?? []} locale={locale} balancesUsable={balancesUsable} />
          <AccountTable data={shown.data} title={title} locale={locale} />
          <p className="budget-muted">{t("budget.money.leftNote")}</p>
          <p className="budget-muted">{t("budget.money.note")}</p>
        </>
      ) : null}
    </section>
  );
}

function showPartialBalance(total: AnalyticsMoneyTotal, balancesUsable: boolean): boolean {
  return total.status === "partial" && !(balancesUsable && total.left_now == null && total.after_cards != null);
}

function TotalCard({ total, locale, balancesUsable }: {
  total: AnalyticsMoneyTotal; locale: string; balancesUsable: boolean;
}) {
  const money = (amount: string) => formatAmount(amount, total.currency, locale);
  const leftNow = total.left_now ?? null;
  const primaryAmount = leftNow ?? total.after_cards ?? null;
  const showAfterCards = leftNow === null && primaryAmount !== null;
  const rows = [
    { label: t("budget.money.current"), amount: total.current, always: true },
    { label: t("budget.money.inTransit"), amount: total.in_transit ?? "0", always: false },
    { label: t("budget.money.cardDebt"), amount: total.card_debt, always: false },
    ...(showAfterCards ? [] : [{ label: t("budget.money.forLater"), amount: total.for_later, always: false }]),
    { label: t("budget.money.savings"), amount: total.savings, always: false },
    { label: t("budget.money.other"), amount: total.other, always: false },
  ].filter((row) => row.always || !isZero(row.amount));
  return (
    <article className="budget-total budget-money-total" aria-label={total.currency}>
      <div className="budget-limit-main">
        <h4>{total.currency}</h4>
        {showPartialBalance(total, balancesUsable)
          ? <span className="budget-chip budget-warn">{t("budget.money.partial")}</span> : null}
      </div>
      <dl>
        <dt>{t(showAfterCards ? "budget.money.afterCards" : "budget.money.leftNow")}</dt>
        <dd>
          {primaryAmount === null
            ? <span className="budget-muted">{t("budget.money.leftUnknown")}</span>
            : <strong>{money(primaryAmount)}</strong>}
          {showAfterCards ? (
            <div className="budget-muted"><small>{t("budget.money.nextMonthIncomePending")}</small></div>
          ) : null}
        </dd>
        {rows.map((row) => <Fragment key={row.label}><dt>{row.label}</dt><dd>{money(row.amount)}</dd></Fragment>)}
      </dl>
    </article>
  );
}

export function holderName(holder: AnalyticsMoneyHolder["holder"]): string {
  if (holder === null) return t("budget.money.holderUnset");
  if (holder.kind === "joint") return t("budget.money.joint");
  if (holder.kind === "person") return holder.name ?? t("budget.money.holderUnset");
  return holder.name ?? holder.kind;
}

/** Where the money is, by person. A joint account is its own row, because it can't be split. */
function HolderTable({ holders, locale, balancesUsable }: {
  holders: AnalyticsMoneyHolder[]; locale: string; balancesUsable: boolean;
}) {
  const rows = holders.flatMap(({ holder, totals }) => mainCurrencyFirst(totals).map((total) => ({ holder, total })));
  if (rows.length === 0) return null;
  const multiCurrency = new Set(rows.map(({ total }) => total.currency)).size > 1;
  const title = t("budget.money.byHolder");
  return (
    <div className="budget-table-wrap" role="region" aria-label={title} tabIndex={0}>
      <table className="budget-month-dashboard-table budget-money-table">
        <thead>
          <tr>
            <th scope="col">{t("budget.money.whose")}</th>
            <th scope="col">{t("budget.money.current")}</th>
            <th scope="col">{t("budget.money.cardDebt")}</th>
            <th scope="col">{t("budget.money.savings")}</th>
            <th scope="col">{t("budget.money.other")}</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(({ holder, total }) => {
            const money = (amount: string) => isZero(amount) ? "—" : formatAmount(amount, total.currency, locale);
            const name = holderName(holder);
            const allZero = isZero(total.current) && isZero(total.card_debt)
              && isZero(total.savings) && isZero(total.other);
            const label = multiCurrency || allZero ? `${name} (${total.currency})` : name;
            return (
              <tr key={`${holder?.kind ?? ""}|${holder?.name ?? ""}|${total.currency}`}>
                <th scope="row">
                  {label}
                  {showPartialBalance(total, balancesUsable)
                    ? <> <span className="budget-chip budget-warn">{t("budget.money.partial")}</span></> : null}
                </th>
                <td><strong>{money(total.current)}</strong></td>
                <td>{money(total.card_debt)}</td>
                <td>{money(total.savings)}</td>
                <td>{money(total.other)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function AccountTable({ data, title, locale }: { data: AnalyticsMoney; title: string; locale: string }) {
  const groups = [
    { label: t("budget.money.current"), kinds: ["current"] },
    { label: t("budget.money.cards"), kinds: ["credit_card"] },
    { label: t("budget.money.savings"), kinds: ["savings"] },
    { label: t("budget.money.other"), kinds: ["other", "unknown"] },
  ].map(({ label, kinds }) => ({ label, accounts: data.accounts.filter((account) => kinds.includes(account.kind)) }))
    .filter((group) => group.accounts.length > 0);
  if (groups.length === 0) return null;
  return (
    <div className="budget-table-wrap" role="region" aria-label={title} tabIndex={0}>
      <table className="budget-month-dashboard-table budget-money-table">
        <thead>
          <tr>
            <th scope="col">{t("budget.money.account")}</th>
            <th scope="col">{t("budget.money.available")}</th>
            <th scope="col">{t("budget.money.cameIn")}</th>
            <th scope="col">{t("budget.money.updated")}</th>
          </tr>
        </thead>
        {groups.map((group) => (
          <tbody key={group.label}>
            <tr><th scope="rowgroup" colSpan={4}>{group.label}</th></tr>
            {group.accounts.map((account) => (
              <AccountRow key={account.account_id} account={account} period={data.period} locale={locale} />
            ))}
          </tbody>
        ))}
      </table>
    </div>
  );
}

function AccountRow({ account, period, locale }: { account: AnalyticsMoneyAccount; period: string; locale: string }) {
  const { available, currency, debt, for_later: later, held, left_now: left } = account;
  const money = (amount: string) => formatAmount(amount, currency ?? "", locale);
  const suffix = account.masked_suffix === null ? "" : ` …${account.masked_suffix}`;
  return (
    <tr>
      <th scope="row">{account.bank_name} · {account.product ?? t("budget.money.account")}{suffix}
        {account.holder == null ? null : <div className="budget-muted">{holderName(account.holder)}</div>}
      </th>
      <td>
        {available === null ? <span className="budget-muted">{t("budget.money.unavailable")}</span> : <strong>{money(available)}</strong>}
        {held === null || isZero(held) ? null : <div className="budget-muted">{t("budget.money.held", { amount: money(held) })}</div>}
        {debt === null || isZero(debt) ? null : <div className="budget-muted">{t("budget.money.owed", { amount: money(debt) })}</div>}
        {later === null || left === null || isZero(later) ? null : (
          <div className="budget-muted">{t("budget.money.leftWithoutLater", { amount: money(left) })}</div>
        )}
      </td>
      <td>
        {account.incomes.length === 0 ? "—" : account.incomes.map((income) => (
          <div key={`${income.category_id}|${income.budget_period}|${income.currency}`}>
            {income.display_name ?? income.name} {formatAmount(income.amount, income.currency, locale)}
            {income.budget_period === period ? null : (
              <span className="budget-muted"> ({t("budget.money.countsFor", { month: monthLabel(income.budget_period, locale) })})</span>
            )}
          </div>
        ))}
      </td>
      <td>
        {when(account.fetched_at, locale) ?? "—"}
        {account.status === "stale" ? <> <span className="budget-chip budget-warn">{t("budget.money.stale")}</span></> : null}
      </td>
    </tr>
  );
}
