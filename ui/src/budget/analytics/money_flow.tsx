// Where the money of each person came from and where it went in a month (#563). The server does the arithmetic.
import { useEffect, useRef, useState } from "react";
import { t } from "../../i18n";
import type { BudgetApi } from "../api";
import { formatAmount } from "../model";
import { MAIN_KIND_KEYS, compareCurrencies, isZero, monthLabel, shiftMonth } from "./model";
import type { AnalyticsMoneyFlow, AnalyticsMoneyFlowLine, AnalyticsMoneyFlowTotal } from "./model";
import { holderName } from "./money";

type Shown = { state: "loading" | "error" } | { state: "ready"; data: AnalyticsMoneyFlow };

export interface MoneyFlowViewProps {
  api: Pick<BudgetApi, "moneyFlow">;
  locale: string;
  revision: number;
  onAccessLoss: (result: { ok: boolean; status?: number; error?: string }) => boolean;
}

export function MoneyFlowView({ api, locale, revision, onAccessLoss }: MoneyFlowViewProps) {
  const [period, setPeriod] = useState<string | undefined>(undefined);
  // The month that is running, as the server knows it. The clock of the browser can be wrong.
  const [newest, setNewest] = useState<string | null>(null);
  const [shown, setShown] = useState<Shown>({ state: "loading" });
  const generation = useRef(0);

  useEffect(() => {
    const token = ++generation.current;
    setShown({ state: "loading" });
    void api.moneyFlow(period).then((result) => {
      if (onAccessLoss(result) || token !== generation.current) return;
      if (!result.ok) {
        setShown({ state: "error" });
        return;
      }
      if (period === undefined) setNewest(result.data.period);
      setShown({ state: "ready", data: result.data });
    });
    return () => { generation.current += 1; };
  }, [api, period, revision, onAccessLoss]);

  const month = period ?? newest;
  const title = t("budget.flow.title");
  return (
    <section className="budget-month budget-month-dashboard" aria-label={title}>
      <h4>{title}</h4>
      {month === null || newest === null ? null : (
        <nav className="budget-month-nav" aria-label={t("budget.monthBudget.month")}>
          <button type="button" aria-label={t("budget.month.previous")}
            onClick={() => { setPeriod(shiftMonth(month, -1)); }}>◀</button>
          <h3>{monthLabel(month, locale)}</h3>
          <button type="button" aria-label={t("budget.month.next")} disabled={month >= newest}
            onClick={() => { setPeriod(shiftMonth(month, 1)); }}>▶</button>
        </nav>
      )}
      <p className="budget-muted">{t("budget.flow.note")}</p>
      {shown.state === "loading" ? <p className="budget-muted" role="status">{t("budget.flow.loading")}</p> : null}
      {shown.state === "error" ? <p className="budget-notice" role="alert">{t("budget.flow.error")}</p> : null}
      {shown.state === "ready" ? <Holders data={shown.data} locale={locale} /> : null}
    </section>
  );
}

function Holders({ data, locale }: { data: AnalyticsMoneyFlow; locale: string }) {
  const cards = data.holders.flatMap(({ holder, totals }) => totals
    .filter((total) => total.lines.length > 0 || !isZero(total.unexplained))
    .sort((a, b) => compareCurrencies(a.currency, b.currency))
    .map((total) => ({ name: holderName(holder), total })));
  return (
    <>
      {cards.length === 0 ? <p className="budget-muted">{t("budget.flow.empty")}</p> : (
        <div className="budget-totals">
          {cards.map(({ name, total }) => (
            <HolderCard key={`${name}|${total.currency}`} name={name} total={total} accounts={data.accounts} locale={locale} />
          ))}
        </div>
      )}
      {data.transfer_scan_limited ? <p className="budget-muted">{t("budget.overview.scanLimited")}</p> : null}
    </>
  );
}

function HolderCard({ name, total, accounts, locale }: {
  name: string; total: AnalyticsMoneyFlowTotal; accounts: AnalyticsMoneyFlow["accounts"]; locale: string;
}) {
  const money = (amount: string) => formatAmount(amount, total.currency, locale);
  const title = `${name} (${total.currency})`;
  const sides = [
    { direction: "in", label: t("budget.flow.in"), sum: total.money_in },
    { direction: "out", label: t("budget.flow.out"), sum: total.money_out },
  ] as const;
  return (
    <article className="budget-total budget-money-total" aria-label={title}>
      <h4>{title}</h4>
      {sides.map(({ direction, label, sum }) => {
        const lines = total.lines.filter((line) => line.direction === direction);
        return (
          <dl key={direction}>
            <dt><strong>{label}</strong></dt><dd><strong>{money(sum)}</strong></dd>
            {lines.map((line, index) => (
              <div key={index} className="budget-flow-line"><dt>{lineName(line, accounts)}</dt><dd>{money(line.amount)}</dd></div>
            ))}
          </dl>
        );
      })}
      {isZero(total.unexplained) ? null : (
        <dl><dt>{t("budget.flow.unexplained")}</dt><dd className="budget-warn">{money(total.unexplained)}</dd></dl>
      )}
    </article>
  );
}

function lineName(line: AnalyticsMoneyFlowLine, accounts: AnalyticsMoneyFlow["accounts"]): string {
  const category = line.display_name ?? line.name ?? t("budget.monthBudget.uncategorised");
  switch (line.kind) {
    case "refund": return t("budget.flow.refund", { category });
    case "own_transfer":
      return t(line.direction === "in" ? "budget.flow.from" : "budget.flow.to", { account: otherAccount(line, accounts) });
    case "set_aside": return t("budget.flow.setAside");
    case "unclassified": return t("budget.overview.unclassified");
    default: return category;
  }
}

function otherAccount(line: AnalyticsMoneyFlowLine, accounts: AnalyticsMoneyFlow["accounts"]): string {
  const account = accounts.find((item) => item.account_id === line.account_id);
  if (account !== undefined) {
    return [account.bank_name, account.product, account.masked_suffix === null ? null : `••${account.masked_suffix}`]
      .filter((part) => part !== null).join(" ");
  }
  const kind = line.account_kind === null ? undefined : MAIN_KIND_KEYS[line.account_kind];
  return kind === undefined || line.account_kind === "other" ? t("budget.flow.anotherAccount") : t(kind);
}
