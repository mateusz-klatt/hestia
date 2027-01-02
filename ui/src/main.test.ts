import { act } from "react";
import { afterEach, expect, it, vi } from "vitest";

import type { DeviceInfo } from "./api/types";
import { device, discovery } from "./fixtures";

const fsModule = "node:fs";
const { readFileSync } = (await import(/* @vite-ignore */ fsModule)) as {
  readFileSync: (path: string, encoding: "utf8") => string;
};
const html = readFileSync("index.html", "utf8");

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  document.body.replaceChildren();
});

it.each([
  { role: "viewer", permissions: ["calendar.view", "calendar.edit"], editable: true },
  { role: "operator", permissions: ["calendar.view", "ioc.control"], editable: false },
  { role: "operator", permissions: null, editable: true },
])("opens Calendar for $role with $permissions (editable: $editable)", async ({ role, permissions, editable }) => {
  vi.resetModules();
  document.body.innerHTML = new DOMParser().parseFromString(html, "text/html").body.innerHTML;
  const storage = new Map([["hestia.locale", "en"], ["hestia.view", "calendar"]]);
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => { storage.set(key, value); },
  });
  vi.spyOn(window, "setInterval").mockReturnValue(0);
  vi.stubGlobal("EventSource", EventTarget);
  vi.stubGlobal("fetch", (url: URL) => {
    if (url.pathname.endsWith("/whoami")) return Promise.resolve(Response.json({ user: "alex", role }));
    if (url.pathname.endsWith("/me/capabilities") && permissions !== null) {
      return Promise.resolve(Response.json({ user: "alex", actor_tag: "a".repeat(43), installation_permissions: permissions,
        own_budget: null, delegated_receipts: null, household_available: false }));
    }
    if (url.pathname.endsWith("/calendars")) {
      return Promise.resolve(Response.json({ enabled: true, groups: [{ id: "family" }], events: [], status: { endpoints: [], pending: [] } }));
    }
    return Promise.resolve(new Response(null, { status: 404 }));
  });

  await act(async () => {
    await import("./main");
    await vi.waitFor(() => {
      expect(document.querySelector("#view-switch button")).not.toBeNull();
    });
  });
  await vi.waitFor(() => {
    expect(document.querySelector("#calendar-root .calendar-group select")?.textContent).toBe("family");
  });
  const add = document.querySelector<HTMLButtonElement>("#calendar-root .calendar-header button");
  if (editable) expect(add?.textContent).toBe("+ Add event");
  else expect(add).toBeNull();
});

it.each([
  { name: "a read-only delegate", delegated: { permissions: ["budget.view"], can_view: true, can_use_receipts: false },
    visible: true },
  { name: "a member without a delegated read", delegated: null, visible: false },
  // A server before 0.87.0 omits the key entirely: exactly today's gate (own_budget only).
  { name: "a server that omits delegated_budget", delegated: undefined, visible: false },
])("negotiates delegated budget access and shows the Budget tab for $name", async ({ delegated, visible }) => {
  vi.resetModules();
  document.body.innerHTML = new DOMParser().parseFromString(html, "text/html").body.innerHTML;
  const storage = new Map([["hestia.locale", "en"], ["hestia.view", "rooms"]]);
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => { storage.set(key, value); },
  });
  vi.spyOn(window, "setInterval").mockReturnValue(0);
  vi.stubGlobal("EventSource", EventTarget);
  const versions: (string | null)[] = [];
  vi.stubGlobal("fetch", (url: URL, init: RequestInit = {}) => {
    if (url.pathname.endsWith("/whoami")) return Promise.resolve(Response.json({ user: "member-synthetic", role: "operator" }));
    if (url.pathname.endsWith("/me/capabilities")) {
      versions.push(new Headers(init.headers).get("X-Hestia-Contract-Version"));
      return Promise.resolve(Response.json({ user: "member-synthetic", actor_tag: "m".repeat(43),
        installation_permissions: ["calendar.view"], own_budget: null, delegated_receipts: null, household_available: false,
        ...(delegated === undefined ? {} : { delegated_budget: delegated }) }));
    }
    return Promise.resolve(new Response(null, { status: 404 }));
  });

  await act(async () => {
    await import("./main");
    await vi.waitFor(() => {
      expect(document.querySelector("#view-switch button")).not.toBeNull();
    });
  });
  // An older server refuses 0.95.0 as unsupported and omits the key, so the page asks again at 0.87.0.
  expect(versions.slice(0, 2)).toEqual(delegated === undefined ? ["0.95.0", "0.87.0"] : ["0.95.0"]);
  const tab = [...document.querySelectorAll<HTMLButtonElement>("#view-switch button")]
    .find((item) => item.textContent === "💰 Budget");
  expect(tab !== undefined && !tab.hidden).toBe(visible);
});

it.each([
  { permissions: ["alarm.view"], visible: true, control: false, viewSettings: false, manage: false },
  { permissions: ["alarm.view", "alarm.control"], visible: true, control: true, viewSettings: false, manage: false },
  { permissions: ["system.manage_users", "alarm.view"], visible: true, control: false, viewSettings: true, manage: false },
  { permissions: ["system.manage_users", "alarm.view", "alarm.control"], visible: true, control: true, viewSettings: true, manage: true },
  { permissions: ["system.manage_users"], visible: false, control: false, viewSettings: false, manage: false },
  { permissions: ["calendar.view", "ioc.control"], visible: false, control: false, viewSettings: false, manage: false },
])("applies the alarm permissions $permissions", async ({ permissions, visible, control, viewSettings, manage }) => {
  vi.resetModules();
  document.body.innerHTML = new DOMParser().parseFromString(html, "text/html").body.innerHTML;
  const storage = new Map([["hestia.locale", "en"], ["hestia.view", "rooms"]]);
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => { storage.set(key, value); },
  });
  vi.spyOn(window, "setInterval").mockReturnValue(0);
  vi.stubGlobal("EventSource", EventTarget);
  const alarmRequests: string[] = [];
  vi.stubGlobal("fetch", (url: URL) => {
    if (url.pathname.includes("/alarm/")) alarmRequests.push(url.pathname);
    if (url.pathname.endsWith("/whoami")) return Promise.resolve(Response.json({ user: "alex", role: "operator" }));
    if (url.pathname.endsWith("/me/capabilities")) {
      return Promise.resolve(Response.json({
        user: "alex", actor_tag: "a".repeat(43), installation_permissions: permissions,
        own_budget: null, delegated_receipts: null, household_available: false,
      }));
    }
    if (url.pathname.endsWith("/alarm/status")) {
      return Promise.resolve(Response.json({
        mode: "auto", mode_set_by: null, mode_set_at: 0, effective_armed: false,
        household: "occupied", members: [{ username: "owner", presence: "home" }], last_event: null,
      }));
    }
    if (url.pathname.endsWith("/alarm/settings")) {
      return Promise.resolve(Response.json({
        entry_delay_s: 30, quiet_hours: { start: "23:00", end: "06:00" },
        presence_stale_s: 86400, enabled_sensors: [{ node: 11, kind: "door" }],
      }));
    }
    if (url.pathname.includes("/alarm/events")) {
      return Promise.resolve(Response.json({ events: [], next_cursor: null }));
    }
    if (url.pathname.endsWith("/alarm/devices")) {
      return Promise.resolve(Response.json({ silent_device_threshold_s: 86400, devices: [] }));
    }
    return Promise.resolve(new Response(null, { status: 404 }));
  });

  await act(async () => {
    await import("./main");
    await vi.waitFor(() => {
      expect(document.querySelector("#view-switch button")).not.toBeNull();
    });
  });
  const chip = document.querySelector("#alarm-home .alarm-chip");
  expect(chip !== null).toBe(visible);
  expect(document.querySelector<HTMLElement>("#alarm-home")?.hidden).toBe(!visible);
  const tab = [...document.querySelectorAll<HTMLButtonElement>("#view-switch button")]
    .find((button) => button.textContent === "🛡️ Alarm");
  expect(tab !== undefined).toBe(visible);
  await act(async () => {
    tab?.click();
    await Promise.resolve();
    if (viewSettings) {
      await vi.waitFor(() => {
        expect(document.querySelector<HTMLInputElement>("#alarm-view .alarm-settings input")?.value).toBe("30");
      });
    }
  });
  expect(document.querySelector<HTMLElement>("#alarm-view")?.hidden).toBe(!visible);
  expect(document.querySelector("#alarm-view .alarm-mode-btn") !== null).toBe(control);
  const settingsForm = document.querySelector<HTMLFormElement>("#alarm-view .alarm-settings");
  expect(settingsForm !== null).toBe(viewSettings);
  expect(document.querySelector('#alarm-view .alarm-settings button[type="submit"]') !== null).toBe(manage);
  if (settingsForm !== null) {
    const inputs = [...settingsForm.querySelectorAll<HTMLInputElement>("input")];
    expect(inputs.every((input) => input.disabled === !manage)).toBe(true);
    expect(settingsForm.querySelector<HTMLFieldSetElement>("fieldset.alarm-sensors")?.disabled).toBe(!manage);
  }
  expect(document.querySelector("#alarm-view .alarm-devices") !== null).toBe(visible);
  expect(alarmRequests.some((path) => path.endsWith("/alarm/settings"))).toBe(viewSettings);
  expect(alarmRequests.some((path) => path.endsWith("/alarm/devices"))).toBe(visible);
});

it.each([
  { permissions: ["alarm.view"], panelOnly: false },
  { permissions: ["alarm.view", "presence.report"], panelOnly: false },
  { permissions: ["presence.report"], panelOnly: true },
])("shows a member with $permissions their own phones, and no alarm without alarm.view", async ({ permissions, panelOnly }) => {
  vi.resetModules();
  document.body.innerHTML = new DOMParser().parseFromString(html, "text/html").body.innerHTML;
  const storage = new Map([["hestia.locale", "en"], ["hestia.view", "alarm"]]);
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => { storage.set(key, value); },
  });
  vi.spyOn(window, "setInterval").mockReturnValue(0);
  vi.stubGlobal("EventSource", EventTarget);
  const requested: string[] = [];
  vi.stubGlobal("fetch", (url: URL) => {
    requested.push(url.pathname);
    if (url.pathname.endsWith("/whoami")) return Promise.resolve(Response.json({ user: "alex", role: "operator" }));
    if (url.pathname.endsWith("/me/capabilities")) {
      return Promise.resolve(Response.json({
        user: "alex", actor_tag: "a".repeat(43), installation_permissions: permissions,
        own_budget: null, delegated_receipts: null, household_available: false,
      }));
    }
    if (url.pathname.endsWith("/alarm/status")) {
      return Promise.resolve(Response.json({
        mode: "auto", mode_set_by: null, mode_set_at: 0, effective_armed: false,
        household: "occupied", members: [{ username: "alex", presence: "home" }], last_event: null,
      }));
    }
    if (url.pathname.includes("/alarm/events")) {
      return Promise.resolve(Response.json({ events: [], next_cursor: null }));
    }
    if (url.pathname.endsWith("/alarm/devices")) {
      return Promise.resolve(Response.json({
        own_only: true,
        devices: [{ device_name: "Alex Phone", counted: true, credential_ends_at: 1_815_552_000, credential_ending: false }],
      }));
    }
    return Promise.resolve(new Response(null, { status: 404 }));
  });
  await act(async () => {
    await import("./main");
    await vi.waitFor(() => {
      expect(document.querySelector("#alarm-view .alarm-device-name")?.textContent).toBe("Alex Phone");
    });
  });
  expect(document.querySelector("#alarm-view .alarm-device-remove")).toBeNull();
  expect(document.querySelector<HTMLElement>("#alarm-home")?.hidden).toBe(panelOnly);
  expect(document.querySelector("#alarm-view .alarm-events") === null).toBe(panelOnly);
  expect(requested.some((path) => /\/alarm\/(status|events|settings|presence)/.test(path))).toBe(!panelOnly);
});

it.each([
  { role: "operator", permissions: ["system.manage_users"], showRefresh: false },
  { role: "operator", permissions: ["system.manage_users", "ioc.view"], showRefresh: true },
  { role: "admin", permissions: null, showRefresh: true },
])("renders Advanced Refresh for $role with $permissions (visible: $showRefresh)", async ({ role, permissions, showRefresh }) => {
  vi.resetModules();
  document.body.innerHTML = new DOMParser().parseFromString(html, "text/html").body.innerHTML;
  const storage = new Map([["hestia.locale", "en"], ["hestia.view", "admin"]]);
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => { storage.set(key, value); },
  });
  vi.spyOn(window, "setInterval").mockReturnValue(0);
  vi.stubGlobal("EventSource", EventTarget);
  let discoveryRequests = 0;
  vi.stubGlobal("fetch", (url: URL) => {
    if (url.pathname.endsWith("/whoami")) return Promise.resolve(Response.json({ user: "manager-synthetic", role }));
    if (url.pathname.endsWith("/me/capabilities") && permissions !== null) {
      return Promise.resolve(Response.json({
        user: "manager-synthetic", actor_tag: "m".repeat(43), installation_permissions: permissions,
        own_budget: null, delegated_receipts: null, delegated_budget: null, household_available: false,
      }));
    }
    if (url.pathname.endsWith("/discovery")) discoveryRequests += 1;
    return Promise.resolve(new Response(null, { status: 404 }));
  });

  await act(async () => {
    await import("./main");
    await vi.waitFor(() => {
      expect(document.querySelector<HTMLElement>("#admin-view")?.hidden).toBe(false);
    });
  });
  const refresh = document.querySelector<HTMLButtonElement>("#admin-view #refresh");
  const sectionLinks = [...document.querySelectorAll<HTMLAnchorElement>("#admin-sections a")]
    .map((link) => link.getAttribute("href"));
  expect(sectionLinks).toContain("#auto-hdr");
  expect(sectionLinks.includes("#admin-devices")).toBe(showRefresh);
  if (showRefresh) {
    expect(refresh?.textContent).toBe("Refresh");
    expect(refresh?.hidden).toBe(false);
    expect(discoveryRequests).toBe(1);
    refresh?.click();
    await vi.waitFor(() => { expect(discoveryRequests).toBe(2); });
  } else {
    expect(refresh).toBeNull();
    expect(discoveryRequests).toBe(0);
  }
});

it.each([
  { name: "alarm.view without ioc.view", capabilities: ["alarm.view"], expectsIoc: false, expectsStream: true, accessError: false },
  { name: "alarm.view with ioc.view", capabilities: ["ioc.view", "alarm.view"], expectsIoc: true, expectsStream: true, accessError: false },
  { name: "calendar.view without ioc.view or alarm.view", capabilities: ["calendar.view"], expectsIoc: false, expectsStream: false, accessError: false },
  { name: "legacy server without capabilities", capabilities: 404, expectsIoc: true, expectsStream: true, accessError: false },
  { name: "capabilities server error", capabilities: 500, expectsIoc: false, expectsStream: false, accessError: true },
  { name: "capabilities network error", capabilities: "network error", expectsIoc: false, expectsStream: false, accessError: true },
])("applies Rooms access and reports capability failures ($name)", async ({ capabilities, expectsIoc, expectsStream, accessError }) => {
  vi.resetModules();
  document.body.innerHTML = new DOMParser().parseFromString(html, "text/html").body.innerHTML;
  const storage = new Map([["hestia.locale", "en"], ["hestia.view", "rooms"]]);
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => { storage.set(key, value); },
  });
  vi.spyOn(window, "setInterval").mockReturnValue(0);
  const streams: EventTarget[] = [];
  class FakeEventSource extends EventTarget {
    constructor() {
      super();
      streams.push(this);
    }
  }
  vi.stubGlobal("EventSource", FakeEventSource);
  const requested: string[] = [];
  vi.stubGlobal("fetch", (url: URL) => {
    requested.push(url.pathname);
    if (url.pathname.endsWith("/whoami")) return Promise.resolve(Response.json({ user: "alex", role: "viewer" }));
    if (url.pathname.endsWith("/me/capabilities")) {
      if (capabilities === "network error") return Promise.reject(new TypeError("Network error"));
      if (typeof capabilities === "number") return Promise.resolve(new Response(null, { status: capabilities }));
      return Promise.resolve(Response.json({
        user: "alex", actor_tag: "a".repeat(43), installation_permissions: capabilities,
        own_budget: null, delegated_receipts: null, household_available: false,
      }));
    }
    if (url.pathname.endsWith("/alarm/status")) {
      return Promise.resolve(Response.json({
        mode: "auto", mode_set_by: null, mode_set_at: 0, effective_armed: false,
        household: "occupied", members: [{ username: "owner", presence: "home" }], last_event: null,
      }));
    }
    if (url.pathname.includes("/alarm/events")) {
      return Promise.resolve(Response.json({ events: [], next_cursor: null }));
    }
    return Promise.resolve(new Response(null, { status: 403 }));
  });

  await act(async () => {
    await import("./main");
    await vi.waitFor(() => {
      expect(document.querySelector("#view-switch button")).not.toBeNull();
    });
    if (expectsIoc) {
      await vi.waitFor(() => {
        expect(requested.some((path) => path.endsWith("/discovery"))).toBe(true);
      });
    }
  });

  expect(streams).toHaveLength(expectsStream ? 1 : 0);
  if (streams[0] !== undefined) {
    streams[0].dispatchEvent(new Event("open"));
    streams[0].dispatchEvent(new MessageEvent("message", { data: JSON.stringify({ type: "discovery_changed" }) }));
    await Promise.resolve();
  }
  expect(requested.some((path) => path.endsWith("/rooms/icons"))).toBe(expectsIoc);
  expect(requested.some((path) => path.endsWith("/discovery"))).toBe(expectsIoc);
  expect(document.querySelector<HTMLElement>("#rooms-view")?.hidden).toBe(false);
  const roomsError = document.querySelector('#rooms-view [role="alert"]');
  if (accessError) expect(roomsError?.textContent).toBe("Could not load your permissions. Try again later.");
  else expect(roomsError).toBeNull();
  const statusEl = document.querySelector<HTMLElement>("#status");
  expect(statusEl?.hidden).toBe(!expectsIoc);
  if (!expectsIoc) {
    expect(statusEl?.textContent).toBe("");
    expect(document.querySelector("#room-list")?.textContent).toBe("");
  } else {
    expect(statusEl?.textContent).toBe("could not load /api/discovery");
  }
});

it("does not show the alarm UI when auth is off", async () => {
  vi.resetModules();
  document.body.innerHTML = new DOMParser().parseFromString(html, "text/html").body.innerHTML;
  const storage = new Map([["hestia.locale", "en"], ["hestia.view", "rooms"]]);
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => { storage.set(key, value); },
  });
  vi.spyOn(window, "setInterval").mockReturnValue(0);
  vi.stubGlobal("EventSource", EventTarget);
  let markStarted = (): void => undefined;
  const started = new Promise<void>((resolve) => { markStarted = resolve; });
  vi.stubGlobal("fetch", (url: URL) => {
    if (url.pathname.endsWith("/whoami")) return Promise.resolve(Response.json({ user: null, role: null }));
    if (url.pathname.endsWith("/me/capabilities")) {
      return Promise.resolve(Response.json({
        user: null, actor_tag: null, installation_permissions: ["system.manage_users", "alarm.view", "alarm.control"],
        own_budget: null, delegated_receipts: null, household_available: false,
      }));
    }
    if (url.pathname.endsWith("/discovery")) markStarted();
    return Promise.resolve(new Response(null, { status: 404 }));
  });

  await act(async () => {
    await import("./main");
    await started;
  });
  expect(document.querySelector("#alarm-home .alarm-chip")).toBeNull();
  expect(document.querySelector<HTMLElement>("#alarm-home")?.hidden).toBe(true);
});

it("names the hidden devices in a rule as soon as their list arrives, and forgets none", async () => {
  vi.resetModules();
  document.body.innerHTML = new DOMParser().parseFromString(html, "text/html").body.innerHTML;
  vi.stubGlobal("localStorage", { getItem: (key: string) => (key === "hestia.locale" ? "en" : null), setItem: () => undefined });
  vi.spyOn(window, "setInterval").mockReturnValue(0); // so no second snapshot comes by itself
  vi.stubGlobal("EventSource", EventTarget);
  let active: Record<string, DeviceInfo> = { "5": device({ name: "Desk" }) };
  const answers: ((devices: Record<string, DeviceInfo>) => void)[] = []; // to the requests for the hidden devices
  let ruleRequests = 0;
  vi.stubGlobal("fetch", (url: URL) => {
    if (url.pathname.endsWith("/whoami")) return Promise.resolve(Response.json({ user: null, role: null }));
    if (url.pathname.endsWith("/discovery")) return Promise.resolve(Response.json(discovery(active)));
    if (url.pathname.endsWith("/automations")) {
      ruleRequests += 1;
      if (ruleRequests > 1) return new Promise(() => undefined); // the panel of hidden devices asks too, and waits for ever
      return Promise.resolve(Response.json({ automations: [{
        id: "evening", enabled: true, modes: ["standalone"], debounce: 0, conditions: [],
        trigger: { type: "time", at: "20:30", days: null },
        actions: [5, 9, 11].map((node) => ({ op: "switch", node, on: true })),
      }] }));
    }
    if (url.pathname.endsWith("/inactive-devices")) {
      return new Promise((resolve) => {
        answers.push((devices) => { resolve(Response.json({ devices, klima: { available: false, inactive: false, file: null } })); });
      });
    }
    return Promise.resolve(new Response(null, { status: 404 }));
  });
  const shows = (text: string): Promise<void> => vi.waitFor(() => {
    expect(document.querySelectorAll("#auto-rows td")[4]?.textContent).toBe(text);
  });

  await act(async () => {
    await import("./main");
    await shows("Desk: On · node 9: On · node 11: On"); // the rules and the snapshot are here
    await vi.waitFor(() => { expect(answers).toHaveLength(1); });
    answers[0]?.({ "9": device({ name: "Lamp" }) });
    await shows("Desk: On · Lamp: On · node 11: On");
    [...document.querySelectorAll<HTMLButtonElement>("#view-switch button")]
      .find((button) => button.textContent.includes("Advanced"))?.click(); // asks again
    await vi.waitFor(() => { expect(answers).toHaveLength(2); });
    answers[1]?.({ "11": device({ name: "Fan" }) });
    await shows("Desk: On · Lamp: On · Fan: On");
    expect(document.querySelector('#rows tr[data-node="5"]')).not.toBeNull();
    active = {}; // the desk lamp is hidden from now on, and the list that says so is still on its way
    document.querySelector<HTMLButtonElement>("#refresh")?.click();
    await vi.waitFor(() => { expect(document.querySelector('#rows tr[data-node="5"]')).toBeNull(); });
    await shows("Desk: On · Lamp: On · Fan: On");
  });
  expect(ruleRequests).toBeGreaterThan(1);
});
