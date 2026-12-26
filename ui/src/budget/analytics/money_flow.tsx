// Where the money of each person came from and where it went in a month (#563). The server does the arithmetic.
import { useEffect, useRef, useState } from "react";
import { t } from "../../i18n";
import type { BudgetApi } from "../api";
import { formatAmount } from "../model";
import { compareCurrencies, formatShortDate, isZero, monthLabel, shiftMonth } from "./model";
import type { AnalyticsMoneyFlow, AnalyticsMoneyFlowAccount, AnalyticsMoneyFlowChange, AnalyticsMoneyFlowLine,
  AnalyticsMoneyFlowTotal } from "./model";
import { holderName } from "./money";

type Holder = AnalyticsMoneyFlowAccount["holder"];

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
    .filter((total) => hasFlow(total)
      || [total.month, total.year].some((change) => changeRows(change).some(([, amount]) => !isZero(amount))))
    .sort((a, b) => compareCurrencies(a.currency, b.currency))
    // A person can have the same name as the joint accounts.
    .map((total) => ({ key: JSON.stringify([holder, total.currency]), holder, name: holderName(holder), total })));
  return (
    <>
      {cards.length === 0 ? <p className="budget-muted">{t("budget.flow.empty")}</p> : (
        <div className="budget-totals">
          {cards.map(({ key, holder, name, total }) => (
            <HolderCard key={key} holder={holder} name={name} total={total} data={data} locale={locale} />
          ))}
        </div>
      )}
      <Accounts data={data} locale={locale} />
      {data.transfer_scan_limited ? <p className="budget-muted">{t("budget.overview.scanLimited")}</p> : null}
    </>
  );
}

/** Whether there is anything to say about the current accounts in this month. */
function hasFlow(total: AnalyticsMoneyFlowTotal): boolean {
  return total.lines.length > 0 || !isZero(total.unexplained);
}

function HolderCard({ holder, name, total, data, locale }: {
  holder: Holder; name: string; total: AnalyticsMoneyFlowTotal; data: AnalyticsMoneyFlow; locale: string;
}) {
  const title = `${name} (${total.currency})`;
  // In January, the month and the year start on the same day.
  const changes = total.month.since === total.year.since ? [total.month] : [total.month, total.year];
  const hasCardDebt = changes.some((change) => change.card_debt !== null);
  return (
    <article className="budget-total budget-money-total" aria-label={title}>
      <h4>{title}</h4>
      {hasFlow(total)
        ? <InAndOut flow={total} currency={total.currency} accounts={data.accounts} holder={holder} locale={locale} />
        : null}
      {changes.map((change) => (
        <Change key={change.since} change={change} until={data.cutoff} currency={total.currency} locale={locale} />
      ))}
      {hasCardDebt ? <p className="budget-muted">{t("budget.flow.cardDebtNote")}</p> : null}
    </article>
  );
}

/** The kinds of accounts of which the change is known. */
function changeRows(change: AnalyticsMoneyFlowChange): [string, string][] {
  const rows: [string, string | null][] = [
    [t("budget.flow.currentAccounts"), change.current], [t("budget.flow.savingsAccounts"), change.savings],
    [t("budget.flow.otherAccounts"), change.other], [t("budget.monthBudget.cardExposureTitle"), change.card_debt],
  ];
  return rows.filter((row): row is [string, string] => row[1] !== null);
}

/** By how much the money on the accounts and the debt on the cards of a person changed. */
function Change({ change, until, currency, locale }: {
  change: AnalyticsMoneyFlowChange; until: string; currency: string; locale: string;
}) {
  const rows = changeRows(change);
  if (rows.length === 0) return null;
  const signed = (amount: string) => `${isZero(amount) || amount.startsWith("-") ? "" : "+"}${formatAmount(amount, currency, locale)}`;
  return (
    <>
      <p className="budget-flow-change">
        <strong>{t("budget.flow.change", { from: formatShortDate(change.since, locale), to: formatShortDate(until, locale) })}</strong>
      </p>
      {change.complete ? null : <p className="budget-flow-change budget-warn">{t("budget.flow.incomplete")}</p>}
      <dl>
        {rows.map(([label, amount]) => (
          <div key={label} className="budget-flow-line"><dt>{label}</dt><dd>{signed(amount)}</dd></div>
        ))}
      </dl>
    </>
  );
}

/** Money in and out with its lines, and what the payments don't explain. */
function InAndOut({ flow, currency, accounts, holder, locale }: {
  flow: Pick<AnalyticsMoneyFlowTotal, "lines" | "money_in" | "money_out"> & { unexplained: string | null };
  currency: string; accounts: AnalyticsMoneyFlow["accounts"]; holder: Holder; locale: string;
}) {
  const money = (amount: string) => formatAmount(amount, currency, locale);
  const sides = [
    { direction: "in", label: t("budget.flow.in"), sum: flow.money_in },
    { direction: "out", label: t("budget.flow.out"), sum: flow.money_out },
  ] as const;
  return (
    <>
      {sides.map(({ direction, label, sum }) => (
        <dl key={direction}>
          <dt><strong>{label}</strong></dt><dd><strong>{money(sum)}</strong></dd>
          {flow.lines.filter((line) => line.direction === direction).map((line, index) => (
            <div key={index} className="budget-flow-line">
              <dt><LineName line={line} currency={currency} accounts={accounts} holder={holder} /></dt><dd>{money(line.amount)}</dd>
            </div>
          ))}
        </dl>
      ))}
      {flow.unexplained === null || isZero(flow.unexplained) ? null : (
        <dl><dt>{t("budget.flow.unexplained")}</dt><dd className="budget-warn">{money(flow.unexplained)}</dd></dl>
      )}
    </>
  );
}

/** The name of a line. For a transfer it leads to the card of the other account, for example to a credit card's purchases. */
function LineName({ line, currency, accounts, holder }: {
  line: AnalyticsMoneyFlowLine; currency: string; accounts: AnalyticsMoneyFlow["accounts"];
  holder: Holder;
}) {
  const name = lineName(line, accounts, holder);
  const other = shownAccounts(accounts).find((item) => item.account.account_id === line.account_id && item.currency === currency);
  if (other === undefined) return name;
  return (
    <button type="button" className="budget-link" onClick={() => {
      const card = document.getElementById(cardId(other.account.account_id, currency));
      card?.focus({ preventScroll: true });
      card?.scrollIntoView({ block: "start" });
    }}>{name}</button>
  );
}

const cardId = (accountId: string, currency: string) => `budget-flow-${accountId}-${currency}`;

/** The accounts that have a card of their own on the page. */
function shownAccounts(accounts: AnalyticsMoneyFlow["accounts"]) {
  return accounts.flatMap((account) => account.currency !== null
    && (account.lines.length > 0 || account.opening !== null || account.closing !== null)
    ? [{ account, currency: account.currency }] : []);
}

/** Every account on its own, from its opening to its closing balance. */
function Accounts({ data, locale }: { data: AnalyticsMoneyFlow; locale: string }) {
  const shown = shownAccounts(data.accounts);
  if (shown.length === 0) return null;
  const title = t("budget.flow.accounts");
  return (
    <section className="budget-month" aria-label={title}>
      <h4>{title}</h4>
      <div className="budget-totals">
        {shown.map(({ account, currency }) => (
          <AccountCard key={`${account.account_id}|${currency}`} account={account} currency={currency} accounts={data.accounts}
            locale={locale} />
        ))}
      </div>
    </section>
  );
}

function AccountCard({ account, currency, accounts, locale }: {
  account: AnalyticsMoneyFlowAccount; currency: string; accounts: AnalyticsMoneyFlow["accounts"]; locale: string;
}) {
  const title = `${accountName(account)} (${currency})`;
  // The banks' balances of credit cards mean different things, so the server has none and can't check them.
  const isCard = account.kind === "credit_card";
  const balance = (label: string, amount: string | null) => isCard ? null : (
    <dl>
      <dt>{label}</dt>
      <dd>{amount === null ? <span className="budget-muted">{t("budget.flow.unknownBalance")}</span>
        : formatAmount(amount, currency, locale)}</dd>
    </dl>
  );
  return (
    <article id={cardId(account.account_id, currency)} tabIndex={-1} className="budget-total budget-money-total" aria-label={title}>
      <div className="budget-limit-main">
        <h4>{title}</h4>
        {isCard ? null : (
          <span className={account.check === "differs" ? "budget-chip budget-warn" : "budget-chip"}>{t(CHECK_KEYS[account.check])}</span>
        )}
      </div>
      {account.holder === null ? null : <p className="budget-muted">{holderName(account.holder)}</p>}
      {balance(t("budget.flow.opening"), account.opening)}
      <InAndOut flow={account} currency={currency} accounts={accounts} holder={account.holder} locale={locale} />
      {balance(t("budget.flow.closing"), account.closing)}
      {account.check === "differs" ? <p className="budget-muted">{t("budget.flow.differsNote")}</p> : null}
      {account.known_from === null ? null : (
        <p className="budget-muted">{t("budget.flow.knownFrom", { date: formatShortDate(account.known_from, locale) })}</p>
      )}
    </article>
  );
}

const CHECK_KEYS = {
  matches: "budget.flow.matches", differs: "budget.flow.differs", not_possible: "budget.flow.notChecked",
} as const;

function accountName(account: AnalyticsMoneyFlowAccount): string {
  return [account.bank_name, account.product, account.masked_suffix === null ? null : `••${account.masked_suffix}`]
    .filter((part) => part !== null).join(" ");
}

function lineName(
  line: AnalyticsMoneyFlowLine,
  accounts: AnalyticsMoneyFlow["accounts"],
  holder: Holder,
): string {
  const category = line.display_name ?? line.name ?? t("budget.monthBudget.uncategorised");
  switch (line.kind) {
    case "refund": return t("budget.flow.refund", { category });
    case "own_transfer":
      return t(line.direction === "in" ? "budget.flow.from" : "budget.flow.to", {
        account: otherAccount(line, accounts, holder),
      });
    case "set_aside": return t("budget.flow.setAside");
    case "unclassified": return t("budget.overview.unclassified");
    default: return category;
  }
}

function sameHolder(a: Holder, b: Holder): boolean {
  return a?.kind === b?.kind && (a?.name ?? null) === (b?.name ?? null);
}

function otherAccount(
  line: AnalyticsMoneyFlowLine,
  accounts: AnalyticsMoneyFlow["accounts"],
  holder: Holder,
): string {
  const account = accounts.find((item) => item.account_id === line.account_id);
  if (account !== undefined) {
    const name = accountName(account);
    return account.holder !== null && !sameHolder(account.holder, holder)
      ? `${name} (${holderName(account.holder)})`
      : name;
  }
  if (line.account_kind === "current") return t("budget.flow.anotherCurrentAccount");
  if (line.account_kind === "savings") return t("budget.main.kinds.savings");
  return t(line.account_kind === "credit_card" ? "budget.main.kinds.credit_card" : "budget.flow.anotherAccount");
}
