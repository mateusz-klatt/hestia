import { act } from "react";
import { afterEach, expect, it, vi } from "vitest";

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
  let markStarted = (): void => undefined;
  const started = new Promise<void>((resolve) => { markStarted = resolve; });
  vi.stubGlobal("fetch", (url: URL) => {
    if (url.pathname.endsWith("/whoami")) return Promise.resolve(Response.json({ user: "alex", role }));
    if (url.pathname.endsWith("/me/capabilities") && permissions !== null) {
      return Promise.resolve(Response.json({ user: "alex", actor_tag: "a".repeat(43), installation_permissions: permissions,
        own_budget: null, delegated_receipts: null, household_available: false }));
    }
    if (url.pathname.endsWith("/calendars")) {
      return Promise.resolve(Response.json({ enabled: true, groups: [{ id: "family" }], events: [], status: { endpoints: [], pending: [] } }));
    }
    // The initial discovery starts after the view switch activates the Calendar root.
    if (url.pathname.endsWith("/discovery")) markStarted();
    return Promise.resolve(new Response(null, { status: 404 }));
  });

  await act(async () => {
    await import("./main");
    await started;
  });
  expect(document.querySelector("#calendar-root .calendar-group select")?.textContent).toBe("family");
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
  let markStarted = (): void => undefined;
  const started = new Promise<void>((resolve) => { markStarted = resolve; });
  const versions: (string | null)[] = [];
  vi.stubGlobal("fetch", (url: URL, init: RequestInit = {}) => {
    if (url.pathname.endsWith("/whoami")) return Promise.resolve(Response.json({ user: "member-synthetic", role: "operator" }));
    if (url.pathname.endsWith("/me/capabilities")) {
      versions.push(new Headers(init.headers).get("X-Hestia-Contract-Version"));
      return Promise.resolve(Response.json({ user: "member-synthetic", actor_tag: "m".repeat(43),
        installation_permissions: ["calendar.view"], own_budget: null, delegated_receipts: null, household_available: false,
        ...(delegated === undefined ? {} : { delegated_budget: delegated }) }));
    }
    if (url.pathname.endsWith("/discovery")) markStarted();
    return Promise.resolve(new Response(null, { status: 404 }));
  });

  await act(async () => {
    await import("./main");
    await started;
  });
  // An older server refuses 0.95.0 as unsupported and omits the key, so the page asks again at 0.87.0.
  expect(versions.slice(0, 2)).toEqual(delegated === undefined ? ["0.95.0", "0.87.0"] : ["0.95.0"]);
  const tab = [...document.querySelectorAll<HTMLButtonElement>("#view-switch button")]
    .find((item) => item.textContent === "💰 Budget");
  expect(tab !== undefined && !tab.hidden).toBe(visible);
});

it.each([
  { permissions: ["alarm.view"], visible: true, control: false, manage: false },
  { permissions: ["alarm.view", "alarm.control"], visible: true, control: true, manage: false },
  { permissions: ["system.manage_users", "alarm.view", "alarm.control"], visible: true, control: true, manage: true },
  { permissions: ["system.manage_users"], visible: false, control: false, manage: false },
  { permissions: ["calendar.view", "ioc.control"], visible: false, control: false, manage: false },
])("applies the alarm permissions $permissions", async ({ permissions, visible, control, manage }) => {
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
        presence_stale_s: 86400, enabled_sensors: [],
      }));
    }
    if (url.pathname.includes("/alarm/events")) {
      return Promise.resolve(Response.json({ events: [], next_cursor: null }));
    }
    if (url.pathname.endsWith("/alarm/devices")) {
      return Promise.resolve(Response.json({ silent_device_threshold_s: 86400, devices: [] }));
    }
    if (url.pathname.endsWith("/discovery")) markStarted();
    return Promise.resolve(new Response(null, { status: 404 }));
  });

  await act(async () => {
    await import("./main");
    await started;
  });
  const chip = document.querySelector("#alarm-home .alarm-chip");
  expect(chip !== null).toBe(visible);
  expect(document.querySelector<HTMLElement>("#alarm-home")?.hidden).toBe(!visible);
  const tab = [...document.querySelectorAll<HTMLButtonElement>("#view-switch button")]
    .find((button) => button.textContent === "Alarm");
  expect(tab !== undefined).toBe(visible);
  await act(async () => {
    tab?.click();
    await Promise.resolve();
  });
  expect(document.querySelector<HTMLElement>("#alarm-view")?.hidden).toBe(!visible);
  expect(document.querySelector("#alarm-view .alarm-mode-btn") !== null).toBe(control);
  expect(document.querySelector("#alarm-view .alarm-settings") !== null).toBe(manage);
  expect(document.querySelector("#alarm-view .alarm-devices") !== null).toBe(manage);
  expect(alarmRequests.some((path) => path.endsWith("/alarm/settings"))).toBe(manage);
  expect(alarmRequests.some((path) => path.endsWith("/alarm/devices"))).toBe(manage);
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
