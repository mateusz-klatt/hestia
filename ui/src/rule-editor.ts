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
  const basedOn = (id: string, version: string | undefined): void => {
    base = version === undefined ? null : { id, version };
  };

  const setStatus = (text: string, isErr: boolean): void => {
    status.textContent = text;
    status.className = isErr ? "status err" : "status";
  };

  const edit = (rule: Rule): void => {
    // Always seed the JSON textarea first (the authoritative copy), THEN ask the wizard to
    // reconstruct itself from the rule — it falls back to raw-only if it can't represent it.
    json.value = JSON.stringify(savable(rule), null, 2);
    form()?.loadRule(rule);
    basedOn(rule.id, rule.version);
    setStatus(t("rule.editing", { id: rule.id }), false);
  };

  const loadNew = async (id: string): Promise<void> => {
    const rules = await reload();
    if (rules === null) return; // the reload says so, and what the person entered stays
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
      json.value = JSON.stringify(RULE_TEMPLATE, null, 2);
      form()?.reset(); // a fresh template → clear the wizard + re-enable Build JSON
      base = null;
      setStatus(t("rule.templateLoaded"), false);
    },
    save: async () => {
      let parsed: unknown;
      try {
        parsed = JSON.parse(json.value);
      } catch (e) {
        setStatus(t("rule.invalidJson", { msg: e instanceof Error ? e.message : t("rule.errGeneric") }), true);
        return;
      }
      const id = (parsed as { id?: unknown } | null)?.id;
      const expected = base !== null && base.id === id ? base : null; // another id is another rule
      const res = await postRule(expected === null ? parsed : { ...(parsed as object), expected_version: expected.version });
      if (res.ok) {
        if (typeof id === "string") basedOn(id, res.body?.version); // the wizard still has it, for the next save
        setStatus(t("rule.saved"), false);
        json.value = "";
        void reload();
      } else if (res.status === 409 && expected !== null) {
        showConflict(status, () => { void loadNew(expected.id); });
      } else {
        setStatus(res.body?.error ?? t("rule.error", { status: res.status }), true);
      }
    },
  };
}
