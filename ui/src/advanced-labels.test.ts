import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { DeviceInfo, Klima, Rule } from "./api/types";
import { renderAutomations } from "./automations";
import { renderActions } from "./controls";
import { device, ruleVocab } from "./fixtures";
import { renderIrButtons, renderKlima } from "./klima";
import { mountMcpPanel } from "./mcp-admin";
import { renderDeviceRows } from "./render/devices";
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
      confirm: () => true,
    });
    expect(unnamedControls(root)).toEqual([]);
    expect(names(".auto-en")).toEqual(["sample-rule — enabled", `${HOSTILE} — enabled`]);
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
    expect(root.querySelectorAll("form input, form select")).toHaveLength(6);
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
    choose(selectOffering(box, "cron"), type);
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
    expect(nodes).toEqual(["trigger — node", "conditions — node"]);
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
