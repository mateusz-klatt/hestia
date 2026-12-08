import { afterEach, describe, expect, it, vi } from "vitest";

import {
  canControlAlarmUi,
  canShowAlarmUi,
  mountAlarm,
  occupancyChipKey,
  sensorLabel,
  type AlarmApi,
} from "./alarm";
import type { AlarmEventRecord, AlarmSettings, AlarmSettingsRequest, AlarmStatus } from "./api/types";
import { device } from "./fixtures";

const flush = (): Promise<void> => new Promise((resolve) => { setTimeout(resolve, 0); });

afterEach(() => {
  document.body.replaceChildren();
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
    mountAlarm(els, api({
      fetchStatus: () => Promise.resolve(status({
        household: "empty",
        members: [{ username: "owner", presence: "away" }],
      })),
    }), true);
    await flush();
    expect(els.home.querySelector(".alarm-chip")?.textContent).toBe("Away");
    expect(els.home.querySelector(".alarm-members")?.textContent).toBe("owner: away");

    const armed = harness();
    mountAlarm(armed, api({ fetchStatus: () => Promise.resolve(status({ mode: "armed", household: "occupied" })) }), true);
    await flush();
    expect(armed.home.querySelector(".alarm-chip")?.textContent).toBe("Armed (manual)");

    const idle = harness();
    mountAlarm(idle, api({ fetchStatus: () => Promise.resolve(status({ mode: "disarmed" })) }), true);
    await flush();
    expect(idle.home.querySelector(".alarm-chip")?.textContent).toBe("Disarmed (manual)");

    const unknown = harness();
    mountAlarm(unknown, api({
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
    const pendingHandle = mountAlarm(pending, api({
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
    const handle = mountAlarm(fired, api({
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
    mountAlarm(cancelled, api({
      fetchStatus: () => Promise.resolve(status({ last_event: record({ state: "cancelled" }) })),
    }), true);
    await flush();
    expect(cancelled.banner.hidden).toBe(true);

    const acked = harness();
    mountAlarm(acked, api({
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
    const handle = mountAlarm(els, api({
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
    const handle = mountAlarm(els, api(), true);
    await flush();
    handle.handleMessage("not-json");
    handle.handleMessage(JSON.stringify({ type: "state", node: 1, fields: {} }));
    expect(els.banner.hidden).toBe(true);
  });

  it("sets the mode through the control API", async () => {
    const setMode = vi.fn((mode: "auto" | "armed" | "disarmed") =>
      Promise.resolve({ ok: true as const, mode, effective_armed: true, household: "empty" as const }));
    const els = harness();
    mountAlarm(els, api({ setMode }), true);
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
    const handle = mountAlarm(els, api({ saveSettings, fetchEvents }), true);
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
    mountAlarm(els, api({
      fetchStatus: () => Promise.resolve(status({ last_event: record() })),
      fetchEvents: () => Promise.resolve({ events: [record()], next_cursor: null }),
    }), false);
    await flush();
    expect(els.banner.querySelector("button")).toBeNull();
    expect([...els.home.querySelectorAll("button")].every((btn) => btn.disabled)).toBe(true);
    expect(els.panel.querySelector(".alarm-event-ack")).toBeNull();
    expect(els.panel.querySelector<HTMLButtonElement>("form button")?.disabled).toBe(true);
  });
});
