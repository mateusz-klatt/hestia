import { afterEach, describe, expect, it, vi } from "vitest";

import {
  AlarmAccessError,
  ALARM_POLL_FAST_MS,
  ALARM_POLL_SLOW_MS,
  canControlAlarmUi,
  canShowAlarmUi,
  mountAlarm,
  occupancyChipKey,
  sensorLabel,
  type AlarmApi,
  type AlarmHandle,
  type AlarmMode,
} from "./alarm";
import type { AlarmEventRecord, AlarmModeResult, AlarmSettings, AlarmSettingsRequest, AlarmStatus } from "./api/types";
import { device } from "./fixtures";

const flush = async (): Promise<void> => {
  for (let i = 0; i < 20; i++) await Promise.resolve();
};

const handles: AlarmHandle[] = [];

function mounted(
  els: { banner: HTMLElement; home: HTMLElement; panel: HTMLElement },
  alarmApi: AlarmApi,
  canControl = true,
): AlarmHandle {
  const handle = mountAlarm(els, alarmApi, canControl);
  handles.push(handle);
  return handle;
}

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => { resolve = res; });
  return { promise, resolve };
}

afterEach(() => {
  for (const handle of handles) handle.dispose();
  handles.length = 0;
  document.body.replaceChildren();
  vi.useRealTimers();
});

function record(overrides: Partial<AlarmEventRecord> = {}): AlarmEventRecord {
  return {
    id: "evt-1",
    node: 11,
    kind: "door",
    occurred_at: 1_800_000_000,
    state: "fired",
    acked_by: null,
    acked_at: null,
    ...overrides,
  };
}

function status(overrides: Partial<AlarmStatus> = {}): AlarmStatus {
  return {
    mode: "auto",
    mode_set_by: "owner",
    mode_set_at: 1_800_000_000,
    effective_armed: false,
    household: "occupied",
    members: [{ username: "owner", presence: "home" }, { username: "partner", presence: "away" }],
    last_event: null,
    ...overrides,
  };
}

function settings(overrides: Partial<AlarmSettings> = {}): AlarmSettings {
  return {
    entry_delay_s: 30,
    quiet_hours: { start: "23:00", end: "06:00" },
    presence_stale_s: 86400,
    enabled_sensors: [{ node: 11, kind: "door" }],
    ...overrides,
  };
}

function api(overrides: Partial<AlarmApi> = {}): AlarmApi {
  return {
    fetchStatus: () => Promise.resolve(status()),
    setMode: (mode) => Promise.resolve({ ok: true, mode, effective_armed: mode === "armed", household: "occupied" }),
    fetchSettings: () => Promise.resolve(settings()),
    saveSettings: (body) => Promise.resolve({ ok: true, ...settings(), ...body }),
    fetchEvents: () => Promise.resolve({ events: [], next_cursor: null }),
    ackEvent: (id) => Promise.resolve({ ok: true, event: record({ id, acked_by: "owner", acked_at: 1_800_000_100 }) }),
    ...overrides,
  };
}

function harness(): { banner: HTMLElement; home: HTMLElement; panel: HTMLElement } {
  const banner = document.createElement("div");
  const home = document.createElement("div");
  const panel = document.createElement("div");
  document.body.append(banner, home, panel);
  return { banner, home, panel };
}

describe("alarm manager gate", () => {
  it("shows the UI only when manage_users and alarm.view are both granted", () => {
    expect(canShowAlarmUi(["alarm.view"])).toBe(false);
    expect(canShowAlarmUi(["system.manage_users"])).toBe(false);
    expect(canShowAlarmUi(["system.manage_users", "alarm.view"])).toBe(true);
    expect(canControlAlarmUi(["system.manage_users", "alarm.view"])).toBe(false);
    expect(canControlAlarmUi(["system.manage_users", "alarm.view", "alarm.control"])).toBe(true);
  });
});

describe("occupancyChipKey", () => {
  it("maps auto occupancy and manual overrides", () => {
    expect(occupancyChipKey({ mode: "auto", household: "occupied" })).toBe("alarm.chip.home");
    expect(occupancyChipKey({ mode: "auto", household: "empty" })).toBe("alarm.chip.away");
    expect(occupancyChipKey({ mode: "auto", household: "unknown" })).toBe("alarm.chip.unknown");
    expect(occupancyChipKey({ mode: "armed", household: "occupied" })).toBe("alarm.chip.armed");
    expect(occupancyChipKey({ mode: "disarmed", household: "empty" })).toBe("alarm.chip.disarmed");
  });
});

describe("sensorLabel", () => {
  it("uses the display name and room, never a hardware address", () => {
    const devices = {
      "11": device({ type: "door", name: "Front door", room: "Hall" }),
      "16": device({ type: "motion" }),
    };
    expect(sensorLabel(11, "door", devices)).toBe("Front door · Hall");
    expect(sensorLabel(16, "motion", devices)).toBe("motion #16");
    expect(sensorLabel(99, "door", devices)).toBe("door #99");
    expect(sensorLabel(11, "door", devices)).not.toMatch(/[0-9a-f]{2}(?::[0-9a-f]{2}){5}/i);
  });
});

describe("mountAlarm", () => {
  it("renders Home / Away / Unknown / manual chips and usernames only", async () => {
    const els = harness();
    mounted(els, api({
      fetchStatus: () => Promise.resolve(status({
        household: "empty",
        members: [{ username: "owner", presence: "away" }],
      })),
    }), true);
    await flush();
    expect(els.home.querySelector(".alarm-chip")?.textContent).toBe("Away");
    expect(els.home.querySelector(".alarm-members")?.textContent).toBe("owner: away");

    const armed = harness();
    mounted(armed, api({ fetchStatus: () => Promise.resolve(status({ mode: "armed", household: "occupied" })) }), true);
    await flush();
    expect(armed.home.querySelector(".alarm-chip")?.textContent).toBe("Armed (manual)");

    const idle = harness();
    mounted(idle, api({ fetchStatus: () => Promise.resolve(status({ mode: "disarmed" })) }), true);
    await flush();
    expect(idle.home.querySelector(".alarm-chip")?.textContent).toBe("Disarmed (manual)");

    const unknown = harness();
    mounted(unknown, api({
      fetchStatus: () => Promise.resolve(status({
        household: "unknown",
        members: [{ username: "owner", presence: "unknown" }],
      })),
    }), true);
    await flush();
    expect(unknown.home.querySelector(".alarm-chip")?.textContent).toBe("Unknown");
  });

  it("shows a pending banner without Ack and a fired banner with Ack", async () => {
    const pending = harness();
    const pendingHandle = mounted(pending, api({
      fetchStatus: () => Promise.resolve(status({
        last_event: record({ state: "pending" }),
      })),
    }), true);
    pendingHandle.setDevices({ "11": device({ type: "door", name: "Front door", room: "Hall" }) });
    await flush();
    expect(pending.banner.hidden).toBe(false);
    expect(pending.banner.textContent).toContain("Alarm — entry delay");
    expect(pending.banner.textContent).toContain("Front door");
    expect(pending.banner.querySelector("button")).toBeNull();

    const fired = harness();
    const devices = { "11": device({ type: "door", name: "Front door", room: "Hall" }) };
    const handle = mounted(fired, api({
      fetchStatus: () => Promise.resolve(status({ last_event: record() })),
    }), true);
    handle.setDevices(devices);
    await flush();
    expect(fired.banner.textContent).toContain("Alarm — activity at home");
    expect(fired.banner.querySelector(".alarm-banner-ack")?.textContent).toBe("Ack");
    expect(fired.banner.querySelector(".alarm-banner-time")?.getAttribute("dir")).toBe("ltr");
  });

  it("hides the banner for cancelled or already-acked events", async () => {
    const cancelled = harness();
    mounted(cancelled, api({
      fetchStatus: () => Promise.resolve(status({ last_event: record({ state: "cancelled" }) })),
    }), true);
    await flush();
    expect(cancelled.banner.hidden).toBe(true);

    const acked = harness();
    mounted(acked, api({
      fetchStatus: () => Promise.resolve(status({
        last_event: record({ acked_by: "owner", acked_at: 1_800_000_050 }),
      })),
    }), true);
    await flush();
    expect(acked.banner.hidden).toBe(true);
  });

  it("paints a fired SSE alarm and acks it", async () => {
    const ackEvent = vi.fn((id: string) => Promise.resolve({
      ok: true as const,
      event: record({ id, acked_by: "owner", acked_at: 1_800_000_100 }),
    }));
    let current = status();
    const els = harness();
    const handle = mounted(els, api({
      fetchStatus: () => Promise.resolve(current),
      ackEvent,
    }), true);
    handle.setDevices({ "16": device({ type: "motion", name: "Hall PIR", room: "Hall" }) });
    await flush();
    handle.handleMessage(JSON.stringify({
      type: "alarm", id: "evt-sse", kind: "motion", node: 16, ts: 1_800_000_200, state: "fired",
    }));
    expect(els.banner.hidden).toBe(false);
    expect(els.banner.textContent).toContain("Hall PIR · Hall");
    current = status({ last_event: record({ id: "evt-sse", node: 16, kind: "motion", acked_by: "owner", acked_at: 1 }) });
    els.banner.querySelector("button")?.click();
    await flush();
    expect(ackEvent).toHaveBeenCalledWith("evt-sse");
    await flush();
    expect(els.banner.hidden).toBe(true);
  });

  it("ignores malformed SSE payloads", async () => {
    const els = harness();
    const handle = mounted(els, api(), true);
    await flush();
    handle.handleMessage("not-json");
    handle.handleMessage(JSON.stringify({ type: "state", node: 1, fields: {} }));
    expect(els.banner.hidden).toBe(true);
  });

  it("sets the mode through the control API", async () => {
    const setMode = vi.fn((mode: "auto" | "armed" | "disarmed") =>
      Promise.resolve({ ok: true as const, mode, effective_armed: true, household: "empty" as const }));
    const els = harness();
    mounted(els, api({ setMode }), true);
    await flush();
    const armed = [...els.home.querySelectorAll("button")].find((btn) => btn.dataset.mode === "armed");
    armed?.click();
    await flush();
    expect(setMode).toHaveBeenCalledWith("armed");
  });

  it("lists door and motion sensors from discovery, saves settings, and pages events", async () => {
    const saveSettings = vi.fn((body: AlarmSettingsRequest) =>
      Promise.resolve({
        ok: true as const,
        entry_delay_s: body.entry_delay_s ?? 30,
        quiet_hours: body.quiet_hours ?? { start: "23:00", end: "06:00" },
        presence_stale_s: body.presence_stale_s ?? 86400,
        enabled_sensors: body.enabled_sensors ?? [],
      }));
    const fetchEvents = vi.fn((_limit?: number, cursor?: string) => {
      if (cursor === "c1") {
        return Promise.resolve({
          events: [record({ id: "evt-2", node: 16, kind: "motion" as const })],
          next_cursor: null,
        });
      }
      return Promise.resolve({ events: [record()], next_cursor: "c1" });
    });
    const els = harness();
    const handle = mounted(els, api({ saveSettings, fetchEvents }), true);
    handle.setDevices({
      "11": device({ type: "door", name: "Front door", room: "Hall" }),
      "16": device({ type: "motion", name: "Hall PIR" }),
      "7": device({ type: "plug", name: "Charger" }),
    });
    await flush();
    const labels = [...els.panel.querySelectorAll(".alarm-sensor span")].map((node) => node.textContent);
    expect(labels).toEqual(["Front door · Hall", "Hall PIR"]);
    expect(els.panel.textContent).not.toMatch(/[0-9a-f]{2}(?::[0-9a-f]{2}){5}/i);
    expect(els.panel.querySelector(".alarm-event-sensor")?.textContent).toBe("Front door · Hall");
    const motion = els.panel.querySelector<HTMLInputElement>('input[data-node="16"]');
    expect(motion).not.toBeNull();
    if (motion !== null) motion.checked = true;
    els.panel.querySelector("form")?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    await flush();
    expect(saveSettings).toHaveBeenCalledWith({
      entry_delay_s: 30,
      quiet_hours: { start: "23:00", end: "06:00" },
      presence_stale_s: 86400,
      enabled_sensors: [{ node: 11, kind: "door" }, { node: 16, kind: "motion" }],
    });
    els.panel.querySelectorAll("button").forEach((btn) => {
      if (btn.textContent === "Load more") btn.click();
    });
    await flush();
    expect(fetchEvents).toHaveBeenCalledWith(20, "c1");
    expect(els.panel.querySelectorAll(".alarm-event")).toHaveLength(2);
  });

  it("hides Ack and mode when the viewer cannot control", async () => {
    const els = harness();
    mounted(els, api({
      fetchStatus: () => Promise.resolve(status({ last_event: record() })),
      fetchEvents: () => Promise.resolve({ events: [record()], next_cursor: null }),
    }), false);
    await flush();
    expect(els.banner.querySelector("button")).toBeNull();
    expect([...els.home.querySelectorAll("button")].every((btn) => btn.disabled)).toBe(true);
    expect(els.panel.querySelector(".alarm-event-ack")).toBeNull();
    expect(els.panel.querySelector<HTMLButtonElement>("form button")?.disabled).toBe(true);
  });

  it("does not save sensors until settings have loaded and offers retry", async () => {
    const saveSettings = vi.fn((body: AlarmSettingsRequest) =>
      Promise.resolve({ ok: true as const, ...settings(), ...body }));
    let settingsGate: (value: AlarmSettings | null) => void = () => undefined;
    const fetchSettings = vi.fn(() => new Promise<AlarmSettings | null>((resolve) => {
      settingsGate = resolve;
    }));
    const els = harness();
    mounted(els, api({ fetchSettings, saveSettings }), true);
    await flush();
    const save = [...els.panel.querySelectorAll("button")].find((btn) => btn.textContent === "Save");
    expect(save?.disabled).toBe(true);
    els.panel.querySelector("form")?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    await flush();
    expect(saveSettings).not.toHaveBeenCalled();
    settingsGate(null);
    await flush();
    expect(els.panel.textContent).toContain("Couldn’t load alarm settings — try again");
    const retry = [...els.panel.querySelectorAll("button")].find((btn) => btn.textContent === "Retry");
    expect(retry?.hidden).toBe(false);
    fetchSettings.mockResolvedValue(settings({ enabled_sensors: [{ node: 11, kind: "door" }] }));
    retry?.click();
    await flush();
    expect(save?.disabled).toBe(false);
    els.panel.querySelector("form")?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    await flush();
    expect(saveSettings).toHaveBeenCalledTimes(1);
    expect(saveSettings.mock.calls[0]?.[0].enabled_sensors).toEqual([{ node: 11, kind: "door" }]);
  });

  it("rejects a superseded status response that would hide a fired alarm", async () => {
    const first = deferred<AlarmStatus | null>();
    const second = deferred<AlarmStatus | null>();
    let n = 0;
    const setCalls: AlarmMode[] = [];
    const firstMode = deferred<AlarmModeResult>();
    const fetchStatus = vi.fn(() => {
      n += 1;
      if (n === 1) return first.promise;
      if (n === 2) return second.promise;
      return Promise.resolve(status({ mode: "armed", last_event: record() }));
    });
    const setMode = vi.fn((mode: AlarmMode) => {
      setCalls.push(mode);
      if (setCalls.length === 1) return firstMode.promise;
      return Promise.resolve({
        ok: true as const, mode, effective_armed: mode === "armed", household: "occupied" as const,
      });
    });
    const els = harness();
    const handle = mounted(els, api({ fetchStatus, setMode }), true);
    handle.handleMessage(JSON.stringify({
      type: "alarm", id: "evt-1", kind: "door", node: 11, ts: 1_800_000_000, state: "fired",
    }));
    expect(els.banner.hidden).toBe(false);
    second.resolve(status({ mode: "armed", last_event: record() }));
    await flush();
    expect(els.banner.hidden).toBe(false);
    first.resolve(status({ last_event: null }));
    await flush();
    expect(els.banner.hidden).toBe(false);
    expect(els.home.querySelector(".alarm-chip")?.textContent).toBe("Armed (manual)");

    const armed = [...els.home.querySelectorAll("button")].find((btn) => btn.dataset.mode === "armed");
    const disarmed = [...els.home.querySelectorAll("button")].find((btn) => btn.dataset.mode === "disarmed");
    armed?.click();
    disarmed?.click();
    await flush();
    expect(setCalls).toEqual(["armed"]);
    firstMode.resolve({ ok: true, mode: "armed", effective_armed: true, household: "occupied" });
    await flush();
    expect(setCalls).toEqual(["armed", "disarmed"]);
  });

  it("clears the surface and stops polling after 401/403", async () => {
    vi.useFakeTimers();
    const fetchStatus = vi.fn()
      .mockResolvedValueOnce(status({ last_event: record(), effective_armed: true }))
      .mockRejectedValue(new AlarmAccessError(403));
    const els = harness();
    mounted(els, api({ fetchStatus }), true);
    await flush();
    expect(els.banner.hidden).toBe(false);
    expect(els.home.hidden).toBe(false);
    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS);
    await flush();
    expect(els.banner.hidden).toBe(true);
    expect(els.home.hidden).toBe(true);
    expect(els.panel.hidden).toBe(true);
    const calls = fetchStatus.mock.calls.length;
    await vi.advanceTimersByTimeAsync(ALARM_POLL_SLOW_MS);
    await flush();
    expect(fetchStatus).toHaveBeenCalledTimes(calls);
  });

  it("refreshes on reconnect and polls faster while armed or pending", async () => {
    vi.useFakeTimers();
    const fetchStatus = vi.fn()
      .mockResolvedValueOnce(status({ effective_armed: true }))
      .mockResolvedValue(status({ effective_armed: true }));
    const els = harness();
    const handle = mounted(els, api({ fetchStatus }), true);
    await flush();
    expect(fetchStatus).toHaveBeenCalledTimes(1);
    handle.onReconnect();
    await flush();
    expect(fetchStatus).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS - 1);
    await flush();
    expect(fetchStatus).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(1);
    await flush();
    expect(fetchStatus).toHaveBeenCalledTimes(3);

    fetchStatus.mockReset();
    fetchStatus.mockResolvedValue(status({ effective_armed: false, last_event: null }));
    handle.onReconnect();
    await flush();
    expect(fetchStatus).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS);
    await flush();
    expect(fetchStatus).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(ALARM_POLL_SLOW_MS - ALARM_POLL_FAST_MS);
    await flush();
    expect(fetchStatus).toHaveBeenCalledTimes(2);
  });

  it("clears the banner on confirmed disarm and applies ack by event id", async () => {
    const ackEvent = vi.fn((id: string) => Promise.resolve({
      ok: true as const,
      event: record({ id, acked_by: "owner", acked_at: 1_800_000_100 }),
    }));
    const fetchStatus = vi.fn()
      .mockResolvedValueOnce(status({ mode: "armed", last_event: record() }))
      .mockResolvedValue(status({ mode: "disarmed", last_event: record() }));
    const setMode = vi.fn((mode: AlarmMode) => Promise.resolve({
      ok: true as const, mode, effective_armed: false, household: "occupied" as const,
    }));
    const disarmed = harness();
    mounted(disarmed, api({ fetchStatus, setMode }), true);
    await flush();
    expect(disarmed.banner.hidden).toBe(false);
    [...disarmed.home.querySelectorAll("button")].find((btn) => btn.dataset.mode === "disarmed")?.click();
    await flush();
    expect(setMode).toHaveBeenCalledWith("disarmed");
    expect(disarmed.banner.hidden).toBe(true);

    const acked = harness();
    const ackStatus = vi.fn()
      .mockResolvedValueOnce(status({ last_event: record() }))
      .mockResolvedValue(null);
    mounted(acked, api({ fetchStatus: ackStatus, ackEvent }), true);
    await flush();
    expect(acked.banner.hidden).toBe(false);
    acked.banner.querySelector("button")?.click();
    await flush();
    expect(ackEvent).toHaveBeenCalledWith("evt-1");
    expect(acked.banner.hidden).toBe(true);
  });

  it("keeps dirty settings and already-loaded event pages across refresh", async () => {
    const fetchSettings = vi.fn()
      .mockResolvedValueOnce(settings({ entry_delay_s: 30 }))
      .mockResolvedValue(settings({ entry_delay_s: 15 }));
    const fetchEvents = vi.fn()
      .mockResolvedValueOnce({ events: [record()], next_cursor: "c1" })
      .mockResolvedValueOnce({
        events: [record({ id: "evt-2", node: 16, kind: "motion" as const })],
        next_cursor: null,
      })
      .mockResolvedValue({ events: [record({ state: "cancelled" })], next_cursor: "c1" });
    const els = harness();
    const handle = mounted(els, api({ fetchSettings, fetchEvents }), true);
    await flush();
    const delay = els.panel.querySelector<HTMLInputElement>("input[type=number]");
    expect(delay?.value).toBe("30");
    if (delay !== null) {
      delay.value = "45";
      delay.dispatchEvent(new Event("input", { bubbles: true }));
    }
    els.panel.querySelectorAll("button").forEach((btn) => {
      if (btn.textContent === "Load more") btn.click();
    });
    await flush();
    expect(els.panel.querySelectorAll(".alarm-event")).toHaveLength(2);
    await handle.refresh();
    expect(delay?.value).toBe("45");
    expect(els.panel.querySelectorAll(".alarm-event")).toHaveLength(2);
    expect(els.panel.querySelector(".alarm-event-state")?.textContent).toBe("Cancelled");
  });

  it("keeps Ack button focus when the same alarm is re-rendered", async () => {
    const els = harness();
    const handle = mounted(els, api({
      fetchStatus: () => Promise.resolve(status({ last_event: record() })),
    }), true);
    await flush();
    const ack = els.banner.querySelector("button");
    expect(ack).not.toBeNull();
    ack?.focus();
    expect(document.activeElement).toBe(ack);
    handle.handleMessage(JSON.stringify({
      type: "alarm", id: "evt-1", kind: "door", node: 11, ts: 1_800_000_000, state: "fired",
    }));
    await handle.refresh();
    expect(document.activeElement).toBe(ack);
    expect(els.banner.querySelector("button")).toBe(ack);
  });

  it("shows localized errors for failed mode, ack, and event page loads", async () => {
    const els = harness();
    mounted(els, api({
      fetchStatus: () => Promise.resolve(status({ last_event: record() })),
      setMode: () => Promise.resolve(null),
      ackEvent: () => Promise.resolve(null),
      fetchEvents: vi.fn()
        .mockResolvedValueOnce({ events: [record()], next_cursor: "c1" })
        .mockResolvedValue(null),
    }), true);
    await flush();
    [...els.home.querySelectorAll("button")].find((btn) => btn.dataset.mode === "armed")?.click();
    await flush();
    expect(els.home.textContent).toContain("Couldn’t change alarm mode — try again");
    els.banner.querySelector("button")?.click();
    await flush();
    expect(els.banner.textContent).toContain("Couldn’t acknowledge — try again");
    els.panel.querySelectorAll("button").forEach((btn) => {
      if (btn.textContent === "Load more") btn.click();
    });
    await flush();
    expect(els.panel.textContent).toContain("Couldn’t load alarm events — try again");
  });
});
