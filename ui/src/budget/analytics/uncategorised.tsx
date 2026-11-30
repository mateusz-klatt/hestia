import { useEffect, useId, useMemo, useRef, useState } from "react";
import { t } from "../../i18n";
import type { BudgetApi } from "../api";
import { formatAmount } from "../model";
import { sumMoney } from "./category_tree";
import { RULE_FIELDS, RULE_FIELD_KEYS, RULE_OPERATORS, RULE_OPERATOR_KEYS, RULE_PRIORITY_MAX, RULE_VALUE_MAX,
  codePointLength, compareCanonical, labelOf, ruleCandidate } from "./model";
import type { AnalyticsCategory, RuleCandidate, RulePreview, UncategorisedGroup } from "./model";
import { RulePreviewPanel, isPreviewGone, ruleFailure } from "./rule_preview";

const SOURCE_KEYS = {
  receipt: "budget.uncategorised.fromReceipt",
  history: "budget.uncategorised.fromHistory",
  rule: "budget.uncategorised.fromRule",
} as const;

interface GroupRollup {
  group: UncategorisedGroup;
  totals: ReadonlyMap<string, string>;
}

function rollupGroups(groups: readonly UncategorisedGroup[]): GroupRollup[] {
  const currencies = [...new Set(groups.flatMap((group) => group.amounts.map(({ currency }) => currency)))].sort();
  const rollups = groups.map((group) => {
    const amounts = new Map<string, string[]>();
    for (const { currency, amount } of group.amounts) {
      const items = amounts.get(currency) ?? [];
      items.push(amount);
      amounts.set(currency, items);
    }
    const totals = new Map([...amounts].map(([currency, items]) => [currency, sumMoney(items)]));
    return { group, totals };
  });
  return rollups.sort((a, b) => {
    const count = b.group.amounts.length - a.group.amounts.length;
    if (count !== 0) return count;
    // Compare corresponding currency totals in a fixed order. Mixed currencies have no shared unit.
    for (const currency of currencies) {
      const total = compareCanonical(b.totals.get(currency) ?? "0", a.totals.get(currency) ?? "0");
      if (total !== 0) return total;
    }
    return a.group.counterparty_key.localeCompare(b.group.counterparty_key);
  });
}

function validNeedle(value: string): boolean {
  const trimmed = value.trim();
  return trimmed !== "" && !/[\p{Cc}\p{Cf}\p{Cs}]/u.test(trimmed)
    && codePointLength(trimmed) <= RULE_VALUE_MAX && codePointLength(trimmed.normalize("NFC")) <= RULE_VALUE_MAX;
}

type RuleApi = Pick<BudgetApi, "previewRules" | "saveRules">;
type ListedGroups = UncategorisedGroup[] | "loading" | "error" | "unavailable";

interface RuleDraft {
  key: string;
  candidate: RuleCandidate;
  preview: RulePreview | null;
  busy: boolean;
  error: string | null;
}

function RuleDraftEditor({ draft, categories, accountName, onChange, onPreview, onSave, onBack, onCancel }: {
  draft: RuleDraft;
  categories: readonly AnalyticsCategory[];
  accountName: (id: string) => string;
  onChange: (changes: Partial<RuleCandidate>) => void;
  onPreview: () => void;
  onSave: () => void;
  onBack: () => void;
  onCancel: () => void;
}) {
  const valueRef = useRef<HTMLTextAreaElement>(null);
  const needleErrorId = useId();
  useEffect(() => { valueRef.current?.focus(); }, []);
  const { candidate, busy, preview } = draft;
  const accountField = candidate.field === "counterparty_account";
  const needleValid = validNeedle(candidate.value);
  const ready = needleValid && categories.some(({ id }) => id === candidate.category_id);

  return (
    <form className="budget-rule-editor" onSubmit={(event) => {
      event.preventDefault();
      if (preview === null) onPreview();
    }}>
      <label>{t("budget.rules.field")}
        <select name="field" value={candidate.field} disabled={busy} onChange={(event) => {
          const field = event.currentTarget.value as RuleCandidate["field"];
          onChange(field === "counterparty_account" ? { field, operator: "equals" } : { field });
        }}>
          {RULE_FIELDS.map((field) => <option key={field} value={field}>{labelOf(RULE_FIELD_KEYS, field)}</option>)}
        </select>
      </label>
      <label>
        <select name="operator" aria-label={t("budget.rules.operators.contains")} value={candidate.operator}
          disabled={busy || accountField} onChange={(event) => {
            onChange({ operator: event.currentTarget.value as RuleCandidate["operator"] });
          }}>
          {(accountField ? ["equals"] as const : RULE_OPERATORS)
            .map((operator) => <option key={operator} value={operator}>{labelOf(RULE_OPERATOR_KEYS, operator)}</option>)}
        </select>
      </label>
      <label>{accountField ? t("budget.rules.fields.counterparty_account") : t("budget.rules.value")}
        <textarea ref={valueRef} name="value" rows={2} value={candidate.value} disabled={busy}
          aria-invalid={!needleValid} aria-describedby={needleValid ? undefined : needleErrorId}
          onChange={(event) => { onChange({ value: event.currentTarget.value }); }} />
      </label>
      <label>{t("budget.rules.category")}
        <select name="category_id" value={candidate.category_id ?? ""} disabled={busy}
          onChange={(event) => { onChange({ category_id: event.currentTarget.value || null }); }}>
          <option value="">{t("budget.uncategorised.chooseCategory")}</option>
          {categories.map((category) => <option key={category.id} value={category.id}>
            {category.display_name ?? category.name}
          </option>)}
        </select>
      </label>
      {needleValid ? null : (
        <p id={needleErrorId} className="budget-muted">{t("budget.uncategorised.invalidNeedle", { limit: RULE_VALUE_MAX })}</p>
      )}
      {preview === null ? (
        <div className="budget-uncategorised-actions">
          <button type="submit" disabled={busy || !ready}>{t("budget.rules.preview")}</button>
          <button type="button" disabled={busy} onClick={onCancel}>{t("budget.rules.cancel")}</button>
        </div>
      ) : (
        <RulePreviewPanel preview={preview} accountName={accountName} busy={busy}
          onSave={onSave} onBack={() => { onBack(); valueRef.current?.focus(); }} focusOnOpen />
      )}
      {busy ? <p role="status" className="budget-muted">{t("budget.rules.loading")}</p> : null}
      {draft.error === null ? null : <p role="alert" className="budget-notice">{draft.error}</p>}
    </form>
  );
}

interface Props {
  readGroups: BudgetApi["uncategorised"];
  ruleApi: RuleApi | undefined;
  locale: string;
  categories: readonly AnalyticsCategory[];
  accountName: (id: string) => string;
  openSingles: boolean;
  onSinglesToggle: (open: boolean) => void;
  onAccessLoss: (result: { ok: boolean; status?: number; error?: string }) => boolean;
  onChanged: () => void;
}

export function UncategorisedPanel({ readGroups, ruleApi, locale, categories, accountName, openSingles, onSinglesToggle,
  onAccessLoss, onChanged }: Props) {
  const [groups, setGroups] = useState<ListedGroups>("loading");
  const [retries, setRetries] = useState(0);
  const [draft, setDraft] = useState<RuleDraft | null>(null);
  const mounted = useRef(false);
  const pending = useRef(false);
  const trigger = useRef<HTMLButtonElement | null>(null);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  useEffect(() => {
    if (draft !== null) return;
    const previous = trigger.current;
    trigger.current = null;
    if (previous?.isConnected) previous.focus();
  }, [draft]);
  useEffect(() => {
    let current = true;
    setGroups("loading");
    void readGroups().then((result) => {
      if (onAccessLoss(result) || !current) return;
      if (result.ok) setGroups(result.data.groups);
      else setGroups(result.status === 404 ? "unavailable" : "error");
    });
    return () => { current = false; };
  }, [readGroups, retries, onAccessLoss]);

  const rollups = useMemo(() => Array.isArray(groups) ? rollupGroups(groups) : [], [groups]);
  const activeCategories = categories.filter((category) => !category.archived);
  const categoryById = new Map(activeCategories.map((category) => [category.id, category]));

  function close() {
    setDraft(null);
  }

  async function preview(current: RuleDraft) {
    const { candidate } = current;
    if (ruleApi === undefined || pending.current || candidate.category_id === null
      || !categoryById.has(candidate.category_id) || !validNeedle(candidate.value)) return;
    pending.current = true;
    const next = { ...current, preview: null, busy: false, error: null };
    setDraft({ ...next, busy: true });
    const result = await ruleApi.previewRules([{ ...candidate, value: candidate.value.trim() }]);
    pending.current = false;
    if (onAccessLoss(result) || !mounted.current) return;
    setDraft(result.ok ? { ...next, preview: result.data.preview } : { ...next, error: ruleFailure(result.error) });
  }

  async function save(current: RuleDraft) {
    if (ruleApi === undefined || current.preview === null || pending.current) return;
    pending.current = true;
    setDraft({ ...current, busy: true, error: null });
    const result = await ruleApi.saveRules(current.preview.preview_id);
    pending.current = false;
    if (onAccessLoss(result)) return;
    if (result.ok) {
      if (mounted.current) close();
      onChanged();
    } else if (mounted.current) {
      const nextPreview = isPreviewGone(result.error) ? null : current.preview;
      setDraft({ ...current, busy: false, preview: nextPreview, error: ruleFailure(result.error) });
    }
  }

  const renderGroup = ({ group, totals }: GroupRollup) => {
    const suggestion = group.suggestion === null ? undefined : categoryById.get(group.suggestion.category_id);
    const source = group.suggestion?.source;
    const editing = draft?.key === group.counterparty_key ? draft : null;
    const name = group.counterparty_name || group.counterparty_key || t("budget.uncategorised.unknownCounterparty");
    const createRule = t("budget.uncategorised.createRule");
    return (
      <li key={group.counterparty_key} className="budget-entry budget-uncategorised-group">
        <div className="budget-uncategorised-row">
          <div className="budget-entry-text">
            <strong>{name}</strong>
            <div className="budget-entry-facts">
              <span>{t("budget.uncategorised.count", { count: group.amounts.length })}</span>
              {[...totals].sort(([a], [b]) => a.localeCompare(b)).map(([currency, total]) => (
                <strong key={currency} className="budget-uncategorised-amount">{formatAmount(total, currency, locale)}</strong>
              ))}
            </div>
          </div>
          <div className="budget-entry-facts">
            {suggestion === undefined || source === undefined ? (
              <span>{t("budget.uncategorised.noSuggestion")}</span>
            ) : (
              <>
                <span>{t("budget.uncategorised.suggestion")} <strong>{suggestion.display_name ?? suggestion.name}</strong></span>
                <small className="budget-chip">{t(SOURCE_KEYS[source])}</small>
              </>
            )}
          </div>
          {ruleApi === undefined ? null : (
            <button type="button" aria-label={`${createRule} · ${name}`}
              disabled={editing !== null || draft?.busy === true || activeCategories.length === 0}
              onClick={(event) => {
                trigger.current = event.currentTarget;
                const candidate: RuleCandidate = {
                  ...ruleCandidate(null), field: group.counterparty_name === "" ? "description" : "counterparty_name",
                  operator: "equals", value: group.counterparty_key, category_id: suggestion?.id ?? null,
                  priority: RULE_PRIORITY_MAX,
                };
                setDraft({ key: group.counterparty_key, candidate, preview: null, busy: false, error: null });
              }}>
              {createRule}
            </button>
          )}
        </div>
        {editing === null || ruleApi === undefined ? null : (
          <RuleDraftEditor draft={editing} categories={activeCategories} accountName={accountName}
            onChange={(changes) => {
              setDraft((current) => current?.key === group.counterparty_key && !current.busy
                ? { ...current, candidate: { ...current.candidate, ...changes }, preview: null, error: null }
                : current);
            }}
            onPreview={() => { void preview(editing); }} onSave={() => { void save(editing); }}
            onBack={() => { setDraft({ ...editing, preview: null, error: null }); }} onCancel={close} />
        )}
      </li>
    );
  };

  if (groups === "unavailable") return null;
  const title = t("budget.transactions.uncategorised");
  const repeated = rollups.filter(({ group }) => group.amounts.length > 1);
  const singles = rollups.filter(({ group }) => group.amounts.length === 1);
  return (
    <section className="budget-uncategorised" aria-label={title}>
      <div className="budget-entry-facts">
        <h5>{title}</h5>
        <span>{t("budget.uncategorised.scope")}</span>
      </div>
      {groups === "loading" ? <p role="status" className="budget-muted">{t("budget.rules.loading")}</p> : null}
      {groups === "error" ? (
        <div className="budget-notice budget-entries-action" role="alert">
          <span>{t("budget.uncategorised.loadError")}</span>
          <button type="button" onClick={() => { setRetries((value) => value + 1); }}>{t("budget.transactions.retry")}</button>
        </div>
      ) : null}
      {Array.isArray(groups) && rollups.length === 0 ? <p className="budget-muted">{t("budget.uncategorised.empty")}</p> : null}
      {repeated.length === 0 ? null : <ul className="budget-entry-list">{repeated.map(renderGroup)}</ul>}
      {singles.length === 0 ? null : (
        <details open={openSingles} onToggle={(event) => { onSinglesToggle(event.currentTarget.open); }}>
          <summary>{t("budget.uncategorised.others", { count: singles.length })}</summary>
          <ul className="budget-entry-list">{singles.map(renderGroup)}</ul>
        </details>
      )}
    </section>
  );
}
