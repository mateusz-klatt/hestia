import { useEffect, useState } from "react";
import { t } from "../../i18n";
import type { BudgetApi } from "../api";
import { formatAmount } from "../model";
import { MAX_MATCH_REFERENCES, RELOAD_ERRORS, mortgageScheduleUpdate } from "./model";
import type { AnalyticsMortgageSchedule, MortgageMatchReference } from "./model";

interface ScheduleLinkProps {
  api: Pick<BudgetApi, "mortgages" | "saveMortgage">;
  currency: string;
  references: readonly MortgageMatchReference[];
  suggestedScheduleId?: string;
  locale: string;
  open: boolean;
  saving: boolean;
  onAccessLoss: (result: { ok: boolean; status?: number; error?: string }) => boolean;
  onOpenChange: (open: boolean) => void;
  onSaving: (saving: boolean) => void;
  onLinked: () => void;
}

function ScheduleLinkEditor({ api, currency, references, suggestedScheduleId, locale, saving, onAccessLoss,
  onOpenChange, onSaving, onLinked }: ScheduleLinkProps) {
  const [schedules, setSchedules] = useState<readonly AnalyticsMortgageSchedule[] | "error" | null>(null);
  const [scheduleId, setScheduleId] = useState(suggestedScheduleId ?? "");
  const [referenceIndex, setReferenceIndex] = useState(references.length === 1 ? "0" : "");
  const [error, setError] = useState<string | null>(null);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    let active = true;
    void api.mortgages().then((result) => {
      if (onAccessLoss(result) || !active) return;
      setSchedules(result.ok && result.data.match_references_supported === true ? result.data.schedules : "error");
    });
    return () => { active = false; };
  }, [api, onAccessLoss, reload]);

  const reference = referenceIndex === "" ? undefined : references[Number(referenceIndex)];
  const inCurrency = schedules === null || schedules === "error" ? [] : schedules.filter((item) => item.currency === currency);
  const alreadyLinked = reference !== undefined && inCurrency.some((item) =>
    item.match_references?.some(({ hash }) => hash === reference.hash));
  const choices = alreadyLinked ? [] : inCurrency.filter((item) =>
    item.enabled && (item.match_references?.length ?? 0) < MAX_MATCH_REFERENCES);
  const schedule = choices.find((item) => item.id === scheduleId);

  const save = async (target: AnalyticsMortgageSchedule, selected: MortgageMatchReference) => {
    onSaving(true);
    setError(null);
    const result = await api.saveMortgage({
      ...mortgageScheduleUpdate(target),
      match_references: [...(target.match_references ?? []), selected],
    });
    onSaving(false);
    if (onAccessLoss(result)) return;
    if (result.ok) {
      onLinked();
      return;
    }
    if (RELOAD_ERRORS.has(result.error)) {
      setSchedules(null);
      setReload((current) => current + 1);
      setError(t("budget.mortgages.conflict"));
    } else {
      setError(t("budget.mortgages.saveError"));
    }
  };

  return (
    <form className="budget-entry-editor" onSubmit={(event) => {
      event.preventDefault();
      if (!saving && schedule !== undefined && reference !== undefined) void save(schedule, reference);
    }}>
      {schedules === null ? <p className="budget-muted" role="status">{t("budget.mortgages.loading")}</p> : null}
      {schedules === "error" ? <p className="budget-muted" role="alert">{t("budget.mortgages.error")}</p> : null}
      {error === null ? null : <p className="budget-muted" role="alert">{error}</p>}
      {references.length < 2 ? null : (
        <label>{t("budget.forecast.chooseReference")}
          <select value={referenceIndex} disabled={saving} onChange={(event) => { setReferenceIndex(event.currentTarget.value); }}>
            <option value="">—</option>
            {references.map(({ hash, last4 }, index) => <option key={hash} value={index}>••••{last4}</option>)}
          </select>
        </label>
      )}
      {choices.length > 0 ? (
        <label>{t("budget.forecast.chooseSchedule")}
          <select value={schedule?.id ?? ""} disabled={saving} onChange={(event) => { setScheduleId(event.currentTarget.value); }}>
            <option value="">—</option>
            {choices.map((item) => (
              <option key={item.id} value={item.id}>
                {item.label} · {formatAmount(item.amount, item.currency, locale)} · {t("budget.mortgages.dueDayFact", { day: item.due_day })}
              </option>
            ))}
          </select>
        </label>
      ) : schedules === null || schedules === "error" ? null : (
        <p className="budget-muted">{t("budget.forecast.noLinkableSchedules")}</p>
      )}
      <button type="submit" disabled={saving || schedule === undefined || reference === undefined}>{t("budget.mortgages.save")}</button>
      <button type="button" disabled={saving} onClick={() => { onOpenChange(false); }}>{t("budget.mortgages.cancel")}</button>
    </form>
  );
}

export function ForecastScheduleLink(props: ScheduleLinkProps) {
  return (
    <>
      <div className="budget-actions">
        <button type="button" disabled={props.saving} aria-expanded={props.open}
          onClick={() => { props.onOpenChange(!props.open); }}>{t("budget.forecast.linkSchedule")}</button>
      </div>
      {props.open ? <ScheduleLinkEditor {...props} /> : null}
    </>
  );
}
