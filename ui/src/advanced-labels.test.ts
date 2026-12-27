import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { DeviceInfo, Klima, Rule } from "./api/types";
import { renderAutomations } from "./automations";
import { renderActions } from "./controls";
import { device, ruleVocab } from "./fixtures";
import { renderDbStats } from "./dbstats";
import { renderIrButtons, renderKlima } from "./klima";
import { mountMcpPanel } from "./mcp-admin";
import { channelLabel, renderDeviceRows } from "./render/devices";
import { renderRf433 } from "./rf433";
import { renderRuleForm } from "./ruleform";
import { accessibleName, nth, q, qa, unnamedControls } from "./test-dom";
import { renderUsersPanel } from "./users";

// Every control under Advanced needs an accessible name; see issue #535.

const fsModule = "node:fs";
const { readFileSync } = (await import(/* @vite-ignore */ fsModule)) as {
  readFileSync: (path: string, encoding: "utf8") => string;
};

const KLIMA: Klima = {
  file: "/ext/infrared/klima.ir",
  power_on: { cool: [22, 24], heat: [20] },
  presets: ["off"],
};
const HOSTILE = '"><img src=x onerror=alert(1)>';

let root: HTMLElement;
beforeEach(() => {
  root = document.createElement("div");
  document.body.replaceChildren(root);
});
afterEach(() => {
  document.body.replaceChildren();
});

function names(selector: string): string[] {
  return qa<HTMLInputElement>(root, selector).map(accessibleName);
}

/** The names that more than one control has. */
function repeated(): string[] {
  const all = names("button, input, select, textarea");
  return all.filter((name, index) => all.indexOf(name) !== index);
}

describe("the static Advanced markup", () => {
  it("names every control", () => {
    const page = new DOMParser().parseFromString(readFileSync("index.html", "utf8"), "text/html");
    const view = q<HTMLElement>(page, "#admin-view");
    expect(view.querySelector("#rule-json")).not.toBeNull();
    expect(unnamedControls(view)).toEqual([]);
  });
});

describe("the device table", () => {
  function table(devices: Record<string, DeviceInfo>): void {
    const tbody = document.createElement("tbody");
    const wrap = document.createElement("table");
    wrap.appendChild(tbody);
    root.replaceChildren(wrap);
    renderDeviceRows(tbody, devices);
  }

  it("names the text fields after the device and the column", () => {
    table({
      "3": device({ name: "Sample lamp", room: "Sample room" }),
      "4": device(),
      "5": device({ name: "Sample switch", endpoints: { "1": true, "2": false } }),
    });
    expect(unnamedControls(root)).toEqual([]);
    expect(names("input.name")).toEqual(["Sample lamp — name", "node 4 — name", "Sample switch — name"]);
    expect(names("input.room")).toEqual(["Sample lamp — room", "node 4 — room", "Sample switch — room"]);
    expect(names("input.ep-name")).toEqual(["Sample switch channel 1 — name", "Sample switch channel 2 — name"]);
    expect(names("button.confirm")).toEqual(["Sample lamp — ✓ confirm", "node 4 — ✓ confirm", "Sample switch — ✓ confirm"]);
    expect(repeated()).toEqual([]);
  });

  it("keeps a hostile device name as plain text", () => {
    table({ "3": device({ name: HOSTILE, endpoints: { "1": true, "2": false } }) });
    expect(root.querySelector("img")).toBeNull();
    expect(names("input.name")).toEqual([`${HOSTILE} — name`]);
  });

  it.each([
    device({ type: "light", level: 50 }),
    device({ type: "plug", switch: true }),
    device({ type: "blind", level: 50 }),
    device({ type: "thermostat", setpoint: 21 }),
    device({ type: "light", endpoints: { "1": true, "2": false } }),
  ])("names the action controls of a $type", (info) => {
    renderActions(root, 3, info, () => Promise.resolve({ ok: true }));
    expect(root.querySelector("button")).not.toBeNull();
    expect(unnamedControls(root)).toEqual([]);
    expect(names("button, input, select").filter((name) => !name.startsWith("node 3 — "))).toEqual([]);
    expect(repeated()).toEqual([]);
  });

  it("names the action controls after the channel in the row of a channel", () => {
    const info = device({ name: "Sample switch", endpoints: { "2": false } });
    renderActions(root, 3, info, () => Promise.resolve({ ok: true }), channelLabel("3", info, "2"));
    expect(names("button")).toEqual(["Sample switch channel 2 — On", "Sample switch channel 2 — Off"]);
  });
});

describe("the refresh buttons", () => {
  it("say what they refresh", () => {
    const [stats, radio] = [document.createElement("div"), document.createElement("div")];
    root.append(stats, radio);
    renderDbStats(stats, () => Promise.resolve(null));
    renderRf433(radio, () => Promise.resolve(null));
    expect(names("button")).toEqual(["Database — Refresh", "433 MHz devices — Refresh"]);
  });
});

describe("the IR and A/C panels", () => {
  it("name every control", () => {
    const ir = document.createElement("div");
    const klima = document.createElement("div");
    root.append(ir, klima);
    const post = (): Promise<{ ok: true }> => Promise.resolve({ ok: true });
    renderIrButtons(ir, [{ label: "Sample", file: "/ext/infrared/sample.ir", button: "power" }], post);
    renderKlima(klima, KLIMA, post);
    expect(root.querySelectorAll("select")).toHaveLength(2);
    expect(unnamedControls(root)).toEqual([]);
  });
});

describe("the automations table", () => {
  it("names the enabled checkbox after the rule, as plain text", () => {
    const rule = (id: string): Rule => ({
      id,
      enabled: true,
      modes: ["standalone"],
      debounce: 0,
      trigger: { type: "scene", node: 5, scene_id: 2 },
      conditions: [],
      actions: [{ op: "switch", node: 5, on: true }],
    });
    const tbody = document.createElement("tbody");
    root.appendChild(document.createElement("table")).appendChild(tbody);
    renderAutomations(tbody, [rule("sample-rule"), rule(HOSTILE)], {
      reload: () => undefined,
      onEdit: () => undefined,
      postRule: () => Promise.resolve({ ok: true, status: 200, body: { ok: true } }),
      deleteRule: () => Promise.resolve({ ok: true, status: 200, body: { ok: true } }),
      confirm: () => true, devices: () => ({}),
    });
    expect(unnamedControls(root)).toEqual([]);
    expect(names(".auto-en")).toEqual(["sample-rule — enabled", `${HOSTILE} — enabled`]);
    expect(names(".auto-edit")).toEqual(["sample-rule — Edit", `${HOSTILE} — Edit`]);
    expect(names(".auto-del")).toEqual(["sample-rule — Delete", `${HOSTILE} — Delete`]);
    expect(root.querySelector("img")).toBeNull();
  });
});

describe("the account and connector panels", () => {
  it("name every control of the users panel and the grant editor", async () => {
    const ok = { ok: true, error: null };
    const panel = renderUsersPanel(root, {
      fetchUsers: () => Promise.resolve([{ username: "member-synthetic", role: "viewer", disabled: false }]),
      addUser: () => Promise.resolve(ok),
      setUserRole: () => Promise.resolve(ok),
      setUserDisabled: () => Promise.resolve(ok),
      resetUserPassword: () => Promise.resolve(ok),
      currentUser: () => "admin-synthetic",
      fetchUserGrants: (username) => Promise.resolve({
        phase: "catalog_compat", username, budget_owner: false, budget_owners: ["admin-synthetic"],
        catalog: [
          { permission_id: "ioc.view", domain: "ioc", storage_scope: "installation", delegation: null,
            requires: [], device_eligible: false, label: "View", protected: false },
          { permission_id: "budget.receipts.add", domain: "budget", storage_scope: "owner", delegation: "delegable",
            requires: [], device_eligible: true, label: "Add", protected: false },
        ],
        direct: [],
        effective: [],
      }),
      saveUserGrants: () => Promise.resolve(ok),
    });
    await panel.refresh();
    q<HTMLButtonElement>(root, ".user-grants").click();
    await vi.waitFor(() => {
      expect(root.querySelector(".grant-editor")).not.toBeNull();
    });
    expect(unnamedControls(root)).toEqual([]);
    expect(names(".users-add-role")).toEqual(["Role"]);
  });

  it("name every control of the AI connector form", () => {
    mountMcpPanel(root, { admin: true });
    expect(root.querySelectorAll("form input, form select")).toHaveLength(8);
    expect(unnamedControls(root)).toEqual([]);
  });
});

describe("the rule wizard", () => {
  const TRIGGERS = ruleVocab().trigger_types;
  const ACTIONS = ["klima", "switch", "level", "cover", "thermostat", "thermostat_power", "ir"];

  function wizard(): HTMLElement {
    const box = document.createElement("div");
    root.appendChild(box);
    renderRuleForm(box, document.createElement("textarea"), ruleVocab(), KLIMA, {
      "3": device({ name: "Sample lamp" }),
    });
    return box;
  }

  function selectOffering(box: HTMLElement, value: string): HTMLSelectElement {
    const found = qa<HTMLSelectElement>(box, "select")
      .find((select) => [...select.options].some((option) => option.value === value));
    if (found === undefined) throw new Error(`no select offers ${value}`);
    return found;
  }

  function choose(select: HTMLSelectElement, value: string): void {
    select.value = value;
    expect(select.value).toBe(value);
    select.dispatchEvent(new Event("change"));
  }

  function press(box: HTMLElement, text: string): void {
    const found = qa<HTMLButtonElement>(box, "button").find((button) => button.textContent === text);
    if (found === undefined) throw new Error(`no button ${text}`);
    found.click();
  }

  it.each(TRIGGERS)("names every control of a %s trigger", (type) => {
    const box = wizard();
    if (type === "presence") { // not offered for a new rule
      renderRuleForm(box, document.createElement("textarea"), ruleVocab(), KLIMA, {}).loadRule({
        id: "saved", enabled: true, modes: ["proxy"], debounce: 0, conditions: [],
        trigger: { type: "presence", mac: "aa:bb:cc:dd:ee:ff", event: "arrive" },
        actions: [{ op: "switch", node: 3, on: true }],
      });
      expect(selectOffering(box, "cron").value).toBe("presence");
    } else {
      choose(selectOffering(box, "cron"), type);
    }
    expect(unnamedControls(box)).toEqual([]);
  });

  it.each(ACTIONS)("names every control of a %s action", (op) => {
    const box = wizard();
    choose(selectOffering(box, "thermostat_power"), op);
    expect(unnamedControls(box)).toEqual([]);
  });

  it("names every control of added conditions, active windows and actions", () => {
    const box = wizard();
    const before = box.querySelectorAll("input, select").length;
    press(box, "+ condition");
    press(box, "+ active window");
    press(box, "+ action");
    expect(box.querySelectorAll("input, select").length).toBeGreaterThan(before + 10);
    expect(unnamedControls(box)).toEqual([]);
  });

  it("says which part of the rule a field belongs to", () => {
    const box = wizard();
    choose(selectOffering(box, "cron"), "state");
    press(box, "+ condition");
    const nodes = qa<HTMLInputElement>(box, 'input[placeholder="node"]').map(accessibleName);
    expect(nodes).toEqual(["trigger — node", "conditions 1 — node"]);
  });

  const rowNames = (box: HTMLElement, part: string): string[] =>
    qa<HTMLInputElement>(box, "input, select, button").map(accessibleName).filter((name) => name.startsWith(part));

  it("numbers the conditions and actions, also after a change", () => {
    const box = wizard();
    choose(selectOffering(box, "cron"), "time");
    for (const text of ["+ condition", "+ active window", "+ active window", "+ action", "+ action"]) press(box, text);
    expect(repeated()).toEqual([]);
    expect(names("input[type=checkbox]").filter((name) => name.endsWith("Mon")))
      .toEqual(["trigger — Mon", "conditions 2 — Mon", "conditions 3 — Mon"]);
    expect(rowNames(box, "actions 2")).toEqual(expect.arrayContaining(["actions 2", "actions 2 — remove"]));

    // The first condition goes, so the two windows move up.
    qa<HTMLButtonElement>(box, "button").find((button) => accessibleName(button) === "conditions 1 — remove")?.click();
    expect(rowNames(box, "conditions 1")).toContain("conditions 1 — start time");
    expect(rowNames(box, "conditions 3")).toEqual([]);
    // Another kind of action gets other fields.
    const second = qa<HTMLSelectElement>(box, "select").find((select) => accessibleName(select) === "actions 2");
    if (second === undefined) throw new Error("no second action");
    choose(second, "ir");
    expect(rowNames(box, "actions 2")).toEqual(["actions 2", "actions 2 — file", "actions 2 — button", "actions 2 — remove"]);
    qa<HTMLButtonElement>(box, "button").find((button) => accessibleName(button) === "actions 1 — remove")?.click();
    expect(rowNames(box, "actions 1")).toEqual(["actions 1", "actions 1 — file", "actions 1 — button", "actions 1 — remove"]);
    expect(repeated()).toEqual([]);
  });

  it("names every control of a rule opened with Edit", () => {
    const box = document.createElement("div");
    root.appendChild(box);
    const form = renderRuleForm(box, document.createElement("textarea"), ruleVocab(), KLIMA, {});
    const report = form.loadRule({
      id: "sample-rule", enabled: true, modes: ["standalone"], debounce: 0,
      trigger: { type: "time", at: "07:30", days: [0] },
      conditions: [
        { type: "time_window", start: "06:00", end: "22:00", days: [1] },
        { field: "switch", op: "eq", value: true, node: 3, endpoint: 1 },
      ],
      actions: [{ op: "switch", node: 5, on: true }, { op: "level", node: 6, value: 10 }],
    });
    expect(report).toEqual({ mode: "loaded" });
    expect(unnamedControls(box)).toEqual([]);
    expect(repeated()).toEqual([]);
    expect(rowNames(box, "conditions 2")).toHaveLength(6);
    expect(rowNames(box, "actions 2")).toEqual(["actions 2", "actions 2 — node", "actions 2 — value", "actions 2 — remove"]);
  });

  it("links the caption of an active window to its first field", () => {
    const box = wizard();
    press(box, "+ active window");
    const caption = qa<HTMLLabelElement>(box, "label").find((label) => label.textContent === "active ");
    expect(caption?.control).toBe(q(box, 'input[aria-label="conditions 1 — start time"]'));
  });

  it("links each visible caption to its own control, also with two forms on the page", () => {
    const boxes = [wizard(), wizard()];
    const ids = qa(root, "input[id], select[id]").map((control) => control.id);
    expect(ids).toHaveLength(12); // id, enabled, debounce, two modes and the trigger type, twice
    expect(new Set(ids).size).toBe(ids.length);
    for (const box of boxes) {
      const labels = qa<HTMLLabelElement>(box, "label");
      expect(labels.map((label) => label.textContent.trim()))
        .toEqual(["id", "enabled", "debounce s", "proxy", "standalone", "trigger"]);
      for (const label of labels) expect(label.control).toBe(label.nextElementSibling);
      const enabled = nth<HTMLLabelElement>(box, "label", 1);
      enabled.click();
      expect((enabled.control as HTMLInputElement).checked).toBe(false);
    }
  });
});
