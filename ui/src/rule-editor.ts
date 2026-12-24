import type { Rule, RuleResult } from "./api/types";
import { savable, showConflict } from "./automations";
import { t } from "./i18n";
import type { RuleFormHandle } from "./ruleform";

const RULE_TEMPLATE = {
  id: "my-rule",
  enabled: true,
  modes: ["proxy", "standalone"],
  debounce: 0,
  trigger: { type: "scene", node: 0, scene_id: 1 },
  conditions: [],
  actions: [{ op: "switch", node: 0, on: true }],
};

export interface RuleEditorDeps {
  json: HTMLTextAreaElement;
  status: HTMLElement;
  /** The guided form, once it has been built. */
  form: () => RuleFormHandle | null;
  postRule: (payload: unknown) => Promise<RuleResult>;
  /** Reads the rules again and shows them in the list; `null` if that failed. */
  reload: () => Promise<Rule[] | null>;
}

export interface RuleEditor {
  edit: (rule: Rule) => void;
  template: () => void;
  save: () => Promise<void>;
  setStatus: (text: string, isErr: boolean) => void;
}

/** The JSON editor of a rule. A rule that was opened, or saved here, is saved with the version it is based on, so the
 *  server refuses to undo what somebody else changed in the meantime. */
export function ruleEditor({ json, status, form, postRule, reload }: RuleEditorDeps): RuleEditor {
  let base: { id: string; version: string } | null = null;
  let opened = 0; // counts the rules opened here, so that a slow answer doesn't touch one that was opened after it
  const basedOn = (id: string, version: string | undefined): void => {
    base = version === undefined ? null : { id, version };
  };

  const setStatus = (text: string, isErr: boolean): void => {
    status.textContent = text;
    status.className = isErr ? "status err" : "status";
  };

  const edit = (rule: Rule): void => {
    opened += 1;
    // Always seed the JSON textarea first (the authoritative copy), THEN ask the wizard to
    // reconstruct itself from the rule — it falls back to raw-only if it can't represent it.
    json.value = JSON.stringify(savable(rule), null, 2);
    form()?.loadRule(rule);
    basedOn(rule.id, rule.version);
    setStatus(t("rule.editing", { id: rule.id }), false);
  };

  const loadNew = async (id: string): Promise<void> => {
    const before = opened;
    const rules = await reload();
    if (rules === null || opened !== before) return; // what the person entered or opened stays
    const rule = rules.find((candidate) => candidate.id === id);
    if (rule !== undefined) {
      edit(rule);
      return;
    }
    base = null;
    setStatus(t("auto.gone"), true);
  };

  return {
    edit,
    setStatus,
    template: () => {
      opened += 1;
      json.value = JSON.stringify(RULE_TEMPLATE, null, 2);
      form()?.reset(); // a fresh template → clear the wizard + re-enable Build JSON
      base = null;
      setStatus(t("rule.templateLoaded"), false);
    },
    save: async () => {
      const text = json.value;
      let parsed: unknown;
      try {
        parsed = JSON.parse(text);
      } catch (e) {
        setStatus(t("rule.invalidJson", { msg: e instanceof Error ? e.message : t("rule.errGeneric") }), true);
        return;
      }
      const id = (parsed as { id?: unknown } | null)?.id;
      const expected = base !== null && base.id === id ? base : null; // another id is another rule
      const before = opened;
      const res = await postRule(expected === null ? parsed : { ...(parsed as object), expected_version: expected.version });
      if (opened !== before) {
        // Another rule is open by now: its text and version stay, but a save that failed must not go unnoticed.
        if (res.ok) void reload();
        else {
          const why = res.status === 409 ? t("auto.changed") : res.body?.error ?? t("rule.error", { status: res.status });
          setStatus(typeof id === "string" ? `${id}: ${why}` : why, true);
        }
      } else if (res.ok) {
        if (typeof id === "string") basedOn(id, res.body?.version); // the wizard still has it, for the next save
        setStatus(t("rule.saved"), false);
        if (json.value === text) json.value = ""; // unless the person went on writing
        void reload();
      } else if (res.status === 409 && expected !== null) {
        showConflict(status, () => { void loadNew(expected.id); });
      } else {
        setStatus(res.body?.error ?? t("rule.error", { status: res.status }), true);
      }
    },
  };
}
