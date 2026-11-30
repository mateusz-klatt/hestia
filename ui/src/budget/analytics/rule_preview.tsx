import { useEffect, useRef } from "react";
import { t } from "../../i18n";
import { ANALYTICS_ERROR, RELOAD_ERRORS } from "./model";
import type { RulePreview } from "./model";

export function isPreviewGone(error: string): boolean {
  return error === ANALYTICS_ERROR.previewExpired || error === ANALYTICS_ERROR.stalePreview;
}

export function ruleFailure(error: string): string {
  if (RELOAD_ERRORS.has(error)) return t("budget.rules.conflict");
  if (isPreviewGone(error)) return t("budget.rules.expired");
  return t("budget.rules.saveError");
}

export function RulePreviewPanel({ preview, accountName, busy, onSave, onBack, focusOnOpen = false }: {
  preview: RulePreview;
  accountName: (id: string) => string;
  busy: boolean;
  onSave: () => void;
  onBack: () => void;
  focusOnOpen?: boolean;
}) {
  const regionRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (focusOnOpen) regionRef.current?.focus();
  }, [focusOnOpen]);

  return (
    <div ref={regionRef} className="budget-preview" role="region" aria-label={t("budget.rules.preview")}
      tabIndex={focusOnOpen ? -1 : undefined}>
      <p>{t("budget.rules.affects", { count: preview.affected_count })}</p>
      <ul>
        {preview.examples.map((example) => (
          <li key={`${example.account_id}/${example.entry_reference}`}>
            {accountName(example.account_id)} · <span className="budget-muted">{t("budget.rules.reference")} {example.entry_reference}</span>
          </li>
        ))}
      </ul>
      <div className="budget-actions">
        <button type="button" className="budget-primary" disabled={busy} onClick={onSave}>{t("budget.rules.saveRule")}</button>
        <button type="button" disabled={busy} onClick={onBack}>{t("budget.rules.back")}</button>
      </div>
    </div>
  );
}
