import { expect, it, vi } from "vitest";

import type { Rule, RuleResult } from "./api/types";
import { ruleEditor } from "./rule-editor";

const flush = (): Promise<void> => new Promise((resolve) => setTimeout(resolve, 0));
const CONFLICT: RuleResult = { ok: false, status: 409, body: { ok: false, error: "automation_version_conflict" } };

function rule(overrides: Partial<Rule> = {}): Rule {
  return {
    id: "r1", enabled: true, modes: ["proxy", "standalone"], debounce: 0,
    trigger: { type: "scene", node: 5, scene_id: 2 }, conditions: [], actions: [{ op: "switch", node: 5, on: true }],
    version: "v1", ...overrides,
  };
}
const plain = (overrides: Partial<Rule> = {}): Partial<Rule> => {
  const copy: Partial<Rule> = rule(overrides);
  delete copy.version;
  return copy;
};

/** An editor whose server answers with `answers`, one after another. */
function setup(answers: RuleResult[], rules: Rule[] | null = []) {
  const json = document.createElement("textarea");
  const status = document.createElement("span");
  const form = { loadRule: vi.fn(() => ({ mode: "loaded" }) as const), reset: vi.fn() };
  const sent: Record<string, unknown>[] = [];
  const reload = vi.fn(() => Promise.resolve(rules));
  const editor = ruleEditor({
    json, status, form: () => form, reload,
    postRule: (payload) => {
      sent.push(payload as Record<string, unknown>);
      return Promise.resolve(answers.shift() ?? { ok: false, status: 0, body: null });
    },
  });
  const type = (value: unknown): void => { json.value = JSON.stringify(value); };
  return { json, status, form, sent, reload, editor, type };
}
const saved = (version?: string): RuleResult =>
  ({ ok: true, status: 200, body: { ok: true, id: "r1", ...(version === undefined ? {} : { version }) } });

it("opens a rule without its version and saves it with the version it is based on", async () => {
  const { json, status, form, sent, reload, editor, type } = setup([saved("v2"), saved("v3")]);
  editor.edit(rule());
  expect(JSON.parse(json.value)).toEqual(plain());
  expect(form.loadRule).toHaveBeenCalledOnce();
  expect(status.textContent).toBe("editing r1");
  type(plain({ debounce: 5 }));
  await editor.save();
  expect(sent[0]).toEqual({ ...plain({ debounce: 5 }), expected_version: "v1" });
  expect([json.value, status.textContent, status.className]).toEqual(["", "saved", "status"]);
  expect(reload).toHaveBeenCalledOnce();
  // The wizard still has the rule, so it can be saved again: that isn't somebody else's change.
  type(plain({ debounce: 6 }));
  await editor.save();
  expect(sent[1]?.["expected_version"]).toBe("v2");
});

it("sends no version for a new rule or another id", async () => {
  const { json, form, sent, editor, type } = setup([saved(), saved()]);
  editor.edit(rule());
  type(plain({ id: "copy" }));
  await editor.save();
  editor.edit(rule());
  editor.template();
  expect(form.reset).toHaveBeenCalledOnce();
  expect(JSON.parse(json.value)).toMatchObject({ id: "my-rule" });
  type(plain());
  await editor.save();
  expect(sent.map((payload) => "expected_version" in payload)).toEqual([false, false]);
});

it("keeps what the person entered if somebody else changed the rule, and loads the new version on request", async () => {
  const theirs = rule({ debounce: 9, version: "v2" });
  const { json, status, sent, editor, type } = setup([CONFLICT, saved()], [rule({ id: "other" }), theirs]);
  editor.edit(rule());
  type(plain({ enabled: false }));
  const entered = json.value;
  await editor.save();
  expect(status.querySelector("[role=alert]")?.textContent)
    .toBe("Not done, because this automation was changed in the meantime.");
  expect(status.className).toBe("status err");
  expect(json.value).toBe(entered);
  status.querySelector("button")?.click();
  await flush();
  expect(JSON.parse(json.value)).toEqual(plain({ debounce: 9 }));
  expect(status.textContent).toBe("editing r1");
  await editor.save();
  expect(sent[1]?.["expected_version"]).toBe("v2");
});

it("says that the rule was deleted, and a further save adds it again", async () => {
  const { json, status, sent, editor } = setup([CONFLICT, saved()], []);
  editor.edit(rule());
  const entered = json.value;
  await editor.save();
  status.querySelector("button")?.click();
  await flush();
  expect(status.textContent).toBe("This automation was deleted in the meantime. If you save it, it will be added again.");
  expect(json.value).toBe(entered);
  await editor.save();
  expect(sent[1]).toEqual(plain());
});

it("keeps what the person entered if the rules can't be read", async () => {
  const { json, status, sent, editor } = setup([CONFLICT, CONFLICT], null);
  editor.edit(rule());
  const entered = json.value;
  await editor.save();
  status.querySelector("button")?.click();
  await flush();
  expect(json.value).toBe(entered);
  await editor.save();
  expect(sent[1]?.["expected_version"]).toBe("v1");
});

it("shows why a save failed, and doesn't send what isn't JSON", async () => {
  const { json, status, sent, editor, type } = setup([{ ok: false, status: 400, body: { ok: false, error: "bad rule" } }]);
  json.value = "{";
  await editor.save();
  expect(status.textContent).toMatch(/^invalid JSON: /);
  expect(sent).toEqual([]);
  type(null);
  await editor.save();
  expect(status.textContent).toBe("bad rule");
  type([1]);
  await editor.save();
  expect([status.textContent, status.className]).toEqual(["error 0", "status err"]);
  expect(sent).toEqual([null, [1]]);
});
