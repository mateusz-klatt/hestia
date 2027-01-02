import { describe, expect, it } from "vitest";

import type { Rule, RuleResult } from "./api/types";
import { renderAutomations, type AutomationsDeps } from "./automations";
import { device } from "./fixtures";

const flush = (): Promise<void> => new Promise((resolve) => setTimeout(resolve, 0));
function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve: (value: T) => void = () => undefined;
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}
const okRule: RuleResult = { ok: true, status: 200, body: { ok: true } };

function rule(overrides: Partial<Rule> = {}): Rule {
  return {
    id: "r1",
    enabled: true,
    modes: ["proxy", "standalone"], // Rule.to_dict always emits modes + debounce
    debounce: 0,
    trigger: { type: "scene", node: 5, scene_id: 2 },
    conditions: [],
    actions: [{ op: "switch", node: 5, on: true }],
    ...overrides,
  };
}

function deps(overrides: Partial<AutomationsDeps> = {}): AutomationsDeps {
  return {
    reload: () => undefined,
    onEdit: () => undefined,
    postRule: () => Promise.resolve(okRule),
    deleteRule: () => Promise.resolve(okRule),
    confirm: () => true,
    devices: () => ({}),
    ...overrides,
  };
}

/** A click; a checkbox outside the document doesn't report its change by itself. */
function press(tbody: HTMLElement, selector: string): void {
  const control = tbody.querySelector<HTMLElement>(selector);
  control?.click();
  if (control instanceof HTMLInputElement) control.dispatchEvent(new Event("change"));
}

describe("renderAutomations", () => {
  it("renders a row per rule: id / enabled / trigger / conditions / actions in words", () => {
    const tbody = document.createElement("tbody");
    renderAutomations(
      tbody,
      [
        rule({
          id: "eco",
          conditions: [
            { node: 2, field: "door", op: "eq", value: "open" },
            { type: "time_window", start: "06:00", end: "20:30" },
          ],
          actions: [{ op: "switch", node: 5, on: true }],
        }),
      ],
      deps({ devices: () => ({ "5": device({ name: "Lamp" }) }) }),
    );
    const tds = tbody.querySelectorAll("td");
    expect(tds[0]?.textContent).toBe("eco");
    expect(tds[1]?.querySelector("input")?.checked).toBe(true);
    expect(tds[2]?.textContent).toBe("Lamp: Scene 2");
    expect(tds[3]?.textContent).toBe("node 2: open · 06:00–20:30");
    expect(tds[4]?.textContent).toBe("Lamp: On");
  });

  it("shows debounce and restricted modes in the row when they limit the rule (#750)", () => {
    const tbody = document.createElement("tbody");
    renderAutomations(
      tbody,
      [
        rule({ id: "quiet", debounce: 30, modes: ["standalone"] }),
        rule({ id: "none", debounce: 0, modes: [] }),
        rule({ id: "full", debounce: 0, modes: ["proxy", "standalone"] }),
      ],
      deps(),
    );
    const metas = [...tbody.querySelectorAll("tr")].map((tr) => tr.querySelector(".auto-meta")?.textContent ?? null);
    expect(metas).toEqual(["debounce s: 30 · standalone", "—", null]);
  });

  it("shows the names of devices that arrive later, and keeps the rows", () => {
    const tbody = document.createElement("tbody");
    let devices = {};
    const list = renderAutomations(tbody, [rule()], deps({ devices: () => devices }));
    const row = tbody.querySelector("tr");
    expect(row?.querySelectorAll("td")[4]?.textContent).toBe("node 5: On");
    devices = { "5": device({ name: "Lamp" }) };
    list.refreshNames();
    expect(tbody.querySelector("tr")).toBe(row);
    expect(row?.querySelectorAll("td")[4]?.textContent).toBe("Lamp: On");
  });

  it("renders ALL rules even when a later one has a time trigger with days:null", () => {
    // Regression: a `days:null` time trigger made trigSummary throw mid-loop, so only the first row
    // appeared (the live symptom: TS showed 1 automation, legacy showed 2).
    const tbody = document.createElement("tbody");
    renderAutomations(
      tbody,
      [
        rule({ id: "klima-off", trigger: { type: "presence", mac: "aa:bb", event: "leave" } }),
        rule({ id: "blinds-down", trigger: { type: "time", at: "01:00", days: null } }),
      ],
      deps(),
    );
    const ids = [...tbody.querySelectorAll("tr")].map((tr) => tr.dataset.id);
    expect(ids).toEqual(["klima-off", "blinds-down"]); // BOTH rows, in order
    expect(tbody.querySelectorAll("tr")).toHaveLength(2);
  });

  it("tags each cell with a data-label for the mobile card layout", () => {
    const tbody = document.createElement("tbody");
    renderAutomations(tbody, [rule({ id: "eco" })], deps());
    const labels = [...tbody.querySelectorAll("td")].map((td) => td.dataset.label);
    // the trailing edit/delete cell mirrors its blank <th> → no label
    expect(labels).toEqual(["id", "enabled", "trigger", "conditions", "actions", undefined]);
  });

  it("Edit hands the rule to onEdit", () => {
    const tbody = document.createElement("tbody");
    const edited: Rule[] = [];
    renderAutomations(tbody, [rule()], deps({ onEdit: (r) => edited.push(r) }));
    tbody.querySelector<HTMLButtonElement>(".auto-edit")?.click();
    expect(edited).toHaveLength(1);
    expect(edited[0]?.id).toBe("r1");
  });

  it("Delete confirms, deletes by id, then reloads", async () => {
    const tbody = document.createElement("tbody");
    let reloaded = 0;
    const deleted: string[] = [];
    renderAutomations(
      tbody,
      [rule()],
      deps({
        reload: () => {
          reloaded += 1;
        },
        deleteRule: (id) => {
          deleted.push(id);
          return Promise.resolve(okRule);
        },
      }),
    );
    tbody.querySelector<HTMLButtonElement>(".auto-del")?.click();
    await flush();
    expect(deleted).toEqual(["r1"]);
    expect(reloaded).toBe(1);
  });

  it("shows the error and re-enables Delete on failure (no reload)", async () => {
    const tbody = document.createElement("tbody");
    let reloaded = 0;
    renderAutomations(
      tbody,
      [rule()],
      deps({
        reload: () => {
          reloaded += 1;
        },
        deleteRule: () => Promise.resolve({ ok: false, status: 500, body: { ok: false, error: "busy" } }),
      }),
    );
    const del = tbody.querySelector<HTMLButtonElement>(".auto-del");
    del?.click();
    await flush();
    const status = tbody.querySelector(".status");
    expect(status?.textContent).toBe("busy");
    expect(status?.classList.contains("err")).toBe(true);
    expect(del?.disabled).toBe(false); // re-enabled by finally
    expect(reloaded).toBe(0);
  });

  it("drops a second toggle while the first save is in flight", async () => {
    const tbody = document.createElement("tbody");
    const gate = deferred<RuleResult>();
    let calls = 0;
    renderAutomations(
      tbody,
      [rule({ enabled: true })],
      deps({
        postRule: () => {
          calls += 1;
          return gate.promise;
        },
      }),
    );
    const box = tbody.querySelector<HTMLInputElement>(".auto-en");
    if (box !== null) {
      box.checked = false;
      box.dispatchEvent(new Event("change")); // first toggle → in flight
      box.checked = true;
      box.dispatchEvent(new Event("change")); // dropped by the `toggling` guard
    }
    expect(calls).toBe(1);
    gate.resolve(okRule);
    await flush();
  });

  it("renders an empty action cell for 0 actions and falls back to 'error N' when body is null", async () => {
    const tbody = document.createElement("tbody");
    renderAutomations(
      tbody,
      [rule({ actions: [] })],
      deps({ postRule: () => Promise.resolve({ ok: false, status: 503, body: null }) }),
    );
    expect(tbody.querySelectorAll("td")[4]?.textContent).toBe(""); // 0 actions → empty
    const box = tbody.querySelector<HTMLInputElement>(".auto-en");
    if (box !== null) {
      box.checked = !box.checked;
      box.dispatchEvent(new Event("change"));
    }
    await flush();
    expect(tbody.querySelector(".status")?.textContent).toBe("error 503"); // null body → status fallback
  });

  it("Delete is a no-op when not confirmed", async () => {
    const tbody = document.createElement("tbody");
    const deleted: string[] = [];
    renderAutomations(
      tbody,
      [rule()],
      deps({
        confirm: () => false,
        deleteRule: (id) => {
          deleted.push(id);
          return Promise.resolve(okRule);
        },
      }),
    );
    tbody.querySelector<HTMLButtonElement>(".auto-del")?.click();
    await flush();
    expect(deleted).toEqual([]);
  });

  it("toggling enabled re-saves the whole rule with the flag flipped, then reloads", async () => {
    const tbody = document.createElement("tbody");
    const sent: unknown[] = [];
    let reloaded = 0;
    renderAutomations(
      tbody,
      [rule({ enabled: true })],
      deps({
        reload: () => {
          reloaded += 1;
        },
        postRule: (p) => {
          sent.push(p);
          return Promise.resolve(okRule);
        },
      }),
    );
    const box = tbody.querySelector<HTMLInputElement>(".auto-en");
    if (box !== null) {
      box.checked = false;
      box.dispatchEvent(new Event("change"));
    }
    await flush();
    expect(sent).toEqual([rule({ enabled: false })]);
    expect(reloaded).toBe(1);
  });

  it("reverts the checkbox and shows the error when a toggle fails", async () => {
    const tbody = document.createElement("tbody");
    renderAutomations(
      tbody,
      [rule({ enabled: true })],
      deps({
        postRule: () => Promise.resolve({ ok: false, status: 400, body: { ok: false, error: "bad rule" } }),
      }),
    );
    const box = tbody.querySelector<HTMLInputElement>(".auto-en");
    if (box !== null) {
      box.checked = false;
      box.dispatchEvent(new Event("change"));
    }
    await flush();
    expect(box?.checked).toBe(true); // reverted to the server's truth
    expect(tbody.querySelector(".status")?.textContent).toBe("bad rule");
  });

  it("sends the version of the rule with a toggle and a deletion", async () => {
    const tbody = document.createElement("tbody");
    const sent: unknown[] = [];
    renderAutomations(tbody, [rule({ version: "v1" })], deps({
      postRule: (payload) => {
        sent.push(payload);
        return Promise.resolve(okRule);
      },
      deleteRule: (id, version) => {
        sent.push([id, version]);
        return Promise.resolve(okRule);
      },
    }));
    press(tbody, ".auto-en");
    press(tbody, ".auto-del");
    await flush();
    expect(sent).toEqual([{ ...rule({ enabled: false }), expected_version: "v1" }, ["r1", "v1"]]);
  });

  it.each([".auto-en", ".auto-del"])("offers the new version if somebody else changed the rule (%s)", async (control) => {
    const tbody = document.createElement("tbody");
    const conflict = { ok: false, status: 409, body: { ok: false, error: "automation_version_conflict" } };
    let reloaded = 0;
    renderAutomations(tbody, [rule({ version: "v1" })], deps({
      reload: () => { reloaded += 1; },
      postRule: () => Promise.resolve(conflict),
      deleteRule: () => Promise.resolve(conflict),
    }));
    press(tbody, control);
    await flush();
    expect(tbody.querySelector("[role=alert]")?.textContent)
      .toBe("Not done, because this automation was changed in the meantime.");
    expect(tbody.querySelector<HTMLInputElement>(".auto-en")?.checked).toBe(true);
    expect(reloaded).toBe(0); // the row stays until the person has read it
    tbody.querySelector<HTMLButtonElement>(".auto-load-new")?.click();
    expect(reloaded).toBe(1);
  });
});
