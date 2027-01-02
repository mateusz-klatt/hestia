import { afterEach, describe, expect, it, vi } from "vitest";

import {
  AlarmAccessError,
  ALARM_POLL_FAST_MS,
  ALARM_POLL_SLOW_MS,
  canControlAlarmUi,
  canShowAlarmUi,
  DAY_S,
  mountAlarm,
  mountOwnAlarmDevices,
  occupancyChipKey,
  sensorLabel,
  type AlarmApi,
  type AlarmHandle,
  type AlarmMode,
} from "./alarm";
import { ackAlarmEvent, ackAllAlarmEvents, saveAlarmSettings, setAlarmMode } from "./api/client";
import type {
  AlarmDevicesPage, AlarmOwnDevicesPage, AlarmEventRecord, AlarmEventsPage, AlarmMemberLeaveOutResult, AlarmModeResult, AlarmSettings,
  AlarmSettingsRequest, AlarmStatus, AlarmUncountedMember,
} from "./api/types";
import { device } from "./fixtures";
import { loadLocale, LOCALES } from "./i18n";

const flush = async (): Promise<void> => {
  for (let i = 0; i < 20; i++) await Promise.resolve();
};

const handles: AlarmHandle[] = [];

function mounted(
  els: { banner: HTMLElement; home: HTMLElement; panel: HTMLElement },
  alarmApi: AlarmApi,
  canControl = true,
  canManage = canControl,
  canViewSettings = canManage,
): AlarmHandle {
  const handle = mountAlarm(els, alarmApi, { canControl, canManage, canViewSettings });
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
  vi.unstubAllGlobals();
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
    ackAllEvents: () => Promise.resolve({ ok: true, acknowledged: 0 }),
    confirm: () => true,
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

function fire(handle: AlarmHandle, event: AlarmEventRecord = record()): void {
  const { id, kind, node, occurred_at: ts } = event;
  handle.handleMessage(JSON.stringify({ type: "alarm", id, kind, node, ts, state: "fired" }));
}

describe("alarm permissions", () => {
  it("shows the UI with alarm.view and enables control with alarm.control", () => {
    expect(canShowAlarmUi(["alarm.view"])).toBe(true);
    expect(canShowAlarmUi(["system.manage_users"])).toBe(false);
    expect(canShowAlarmUi(["system.manage_users", "alarm.view"])).toBe(true);
    expect(canControlAlarmUi(["system.manage_users", "alarm.view"])).toBe(false);
    expect(canControlAlarmUi(["alarm.view", "alarm.control"])).toBe(true);
    expect(canControlAlarmUi(["alarm.control"])).toBe(false);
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

  it("says why Auto cannot arm, only while the server reports a reason", async () => {
    const els = harness();
    const fetchStatus = vi.fn<AlarmApi["fetchStatus"]>(() => Promise.resolve(status()));
    const handle = mounted(els, api({ fetchStatus }));
    const shown = async (next: AlarmStatus | null): Promise<string | null> => {
      fetchStatus.mockResolvedValue(next);
      await handle.refresh();
      const line = els.home.querySelector<HTMLElement>(".alarm-idle");
      return line === null || line.hidden ? null : line.textContent;
    };
    const unknown: Partial<AlarmStatus> = { household: "unknown", members: [] };
    const noDevice = status({ ...unknown, auto_idle_reason: "no_device" });
    expect(await shown(noDevice)).toBe("Auto can’t arm the alarm: there is no active presence device.");
    expect(await shown(status(unknown))).toBeNull(); // a server from before the reason
    expect(await shown(status({ ...unknown, auto_idle_reason: "silent_devices" })))
      .toBe("Auto can’t arm the alarm: the presence devices have been silent for too long.");
    expect(await shown(status({ auto_idle_reason: null }))).toBeNull();
    expect(await shown(status({ ...unknown, auto_idle_reason: "location_unknown" })))
      .toBe("Auto can’t arm the alarm: it isn’t known whether everyone is away.");
    expect(await shown(null)).toBeNull(); // the status could not be loaded
    const later = { ...noDevice, auto_idle_reason: "a_later_reason" } as unknown as AlarmStatus;
    expect(await shown(later)).toBe("Auto can’t arm the alarm right now.");
    fetchStatus.mockReturnValue(new Promise(() => undefined));
    els.home.querySelector<HTMLButtonElement>('.alarm-mode-btn[data-mode="armed"]')?.click();
    await flush();
    expect(els.home.querySelector<HTMLElement>(".alarm-idle")?.hidden).toBe(true); // a mode Auto has no say in
  });

  it("names the reason in the language of the interface", async () => {
    const texts = new Set<string>();
    for (const locale of LOCALES) {
      await loadLocale(locale);
      const els = harness();
      mounted(els, api({ fetchStatus: () => Promise.resolve(status({
        household: "unknown", members: [], auto_idle_reason: "no_device",
      })) }));
      await flush();
      const text = els.home.querySelector(".alarm-idle")?.textContent ?? "";
      expect(text).toContain("Auto");
      texts.add(text);
    }
    await loadLocale("en");
    expect(texts.size).toBeGreaterThanOrEqual(LOCALES.length - 1); // only bs and hr may read alike
  });

  describe("members Auto doesn't count", () => {
    const everyStatus = status({
      household: "unknown", members: [{ username: "owner", presence: "away" }], auto_idle_reason: "member_not_counted",
      uncounted_members: [
        { username: "guest", status: "held" }, { username: "lodger", status: "left_out" },
        { username: "partner", status: "missing" }, { username: "visitor", status: "never_counted" },
        { username: "later", status: "a_later_status" } as unknown as AlarmUncountedMember,
      ],
    });
    const section = (home: HTMLElement): HTMLElement | null => home.querySelector<HTMLElement>(".alarm-uncounted");
    const row = (home: HTMLElement, user: string): HTMLElement | null =>
      home.querySelector<HTMLElement>(`.alarm-uncounted li[data-username="${user}"]`);
    const startAfresh = (home: HTMLElement): HTMLElement | null =>
      home.querySelector<HTMLElement>(".alarm-uncounted > p");
    const button = (home: HTMLElement, user: string): HTMLButtonElement | null | undefined =>
      row(home, user)?.querySelector("button");

    it("lists them with what it means, only in Auto", async () => {
      const els = harness();
      const fetchStatus = vi.fn<AlarmApi["fetchStatus"]>(() => Promise.resolve(everyStatus));
      const handle = mounted(els, api({ fetchStatus, leaveMemberOut: () => Promise.resolve(null) }));
      await flush();
      expect(section(els.home)?.hidden).toBe(false);
      expect(els.home.querySelector(".alarm-idle")?.textContent)
        .toBe("Auto can’t arm the alarm: someone who used to be counted no longer is.");
      expect(row(els.home, "partner")?.textContent).toContain("Auto won’t arm the alarm until it does");
      expect(row(els.home, "guest")?.textContent).toContain("Auto can still arm the alarm without them until");
      expect(row(els.home, "lodger")?.textContent).toContain("Left out by a manager");
      expect(row(els.home, "visitor")?.textContent).toContain("never had a phone that counts");
      expect(row(els.home, "later")?.textContent).toContain("Auto doesn’t check whether they’re home.");
      expect(button(els.home, "partner")?.textContent).toBe("Leave out");
      expect(button(els.home, "guest")?.textContent).toBe("Leave out");
      expect(button(els.home, "lodger")?.textContent).toBe("Don’t leave out");
      expect(button(els.home, "visitor")).toBeNull();
      expect(button(els.home, "later")).toBeNull();

      const painted = row(els.home, "partner");
      await handle.refresh();
      expect(row(els.home, "partner")).toBe(painted); // an unchanged list is not painted again

      for (const next of [
        { ...everyStatus, mode: "armed" as const }, status(), status({ uncounted_members: [] }), null,
      ]) {
        fetchStatus.mockResolvedValue(everyStatus);
        await handle.refresh();
        expect(section(els.home)?.hidden).toBe(false);
        fetchStatus.mockResolvedValue(next);
        await handle.refresh();
        expect(section(els.home)?.hidden).toBe(true);
      }
    });

    it("says how to start afresh only while somebody is held", async () => {
      const els = harness();
      const fetchStatus = vi.fn<AlarmApi["fetchStatus"]>(() => Promise.resolve(everyStatus));
      const handle = mounted(els, api({ fetchStatus }));
      await flush();
      expect(startAfresh(els.home)?.hidden).toBe(false);
      expect(startAfresh(els.home)?.textContent).toBe(
        "To start afresh, switch to Disarmed and back to Auto. Auto then waits until these people are counted again "
        + "or left out.");
      fetchStatus.mockResolvedValue(status({ uncounted_members: [{ username: "partner", status: "missing" }] }));
      await handle.refresh();
      expect(section(els.home)?.hidden).toBe(false);
      expect(startAfresh(els.home)?.hidden).toBe(true);
    });

    it("promises nothing about Auto while nobody is counted", async () => {
      const els = harness();
      const fetchStatus = vi.fn<AlarmApi["fetchStatus"]>(() => Promise.resolve({
        ...everyStatus, members: [], auto_idle_reason: "no_device",
      }));
      const handle = mounted(els, api({ fetchStatus, leaveMemberOut: () => Promise.resolve(null) }));
      await flush();
      for (const user of ["guest", "lodger", "partner", "visitor", "later"]) {
        expect(row(els.home, user)?.querySelector(".alarm-device-meta")?.textContent)
          .toBe("Auto doesn’t check whether they’re home.");
      }
      expect(button(els.home, "partner")).toBeNull();
      expect(button(els.home, "guest")).toBeNull();
      expect(button(els.home, "lodger")?.textContent).toBe("Don’t leave out");
      expect(startAfresh(els.home)?.hidden).toBe(true);

      fetchStatus.mockResolvedValue(everyStatus); // somebody is counted again, and the list is the same
      await handle.refresh();
      expect(button(els.home, "partner")?.textContent).toBe("Leave out");
      expect(row(els.home, "guest")?.textContent).toContain("Auto can still arm the alarm without them until");
    });

    it("offers the choice only to a manager", async () => {
      const els = harness();
      const leaveMemberOut = vi.fn<NonNullable<AlarmApi["leaveMemberOut"]>>();
      mounted(els, api({ fetchStatus: () => Promise.resolve(everyStatus), leaveMemberOut }), true, false);
      await flush();
      expect(row(els.home, "partner")).not.toBeNull();
      expect(section(els.home)?.querySelector("button")).toBeNull();
    });

    it("leaves a member out and takes it back, each after a confirmation", async () => {
      const els = harness();
      let state: AlarmUncountedMember["status"] = "missing";
      const fetchStatus = vi.fn(() => Promise.resolve(status({
        uncounted_members: [{ username: "partner", status: state }],
      })));
      const gate = deferred<AlarmMemberLeaveOutResult | null>();
      const leaveMemberOut = vi.fn<NonNullable<AlarmApi["leaveMemberOut"]>>((username, leftOut) => {
        state = leftOut ? "left_out" : "missing";
        return leftOut ? gate.promise : Promise.resolve({ ok: true, username, left_out: false, effective_armed: false });
      });
      const confirm = vi.fn(() => false);
      mounted(els, api({ fetchStatus, leaveMemberOut, confirm }));
      await flush();

      button(els.home, "partner")?.click();
      await flush();
      expect(confirm).toHaveBeenCalledExactlyOnceWith(
        "Leave partner out? Auto will arm the alarm without checking whether they’re home, possibly right away. "
        + "If they’re home then, they can set it off.");
      expect(leaveMemberOut).not.toHaveBeenCalled();

      confirm.mockReturnValue(true);
      button(els.home, "partner")?.focus();
      button(els.home, "partner")?.click();
      await flush();
      expect(button(els.home, "partner")?.disabled).toBe(true);
      gate.resolve({ ok: true, username: "partner", left_out: true, effective_armed: true });
      await flush();
      expect(leaveMemberOut).toHaveBeenLastCalledWith("partner", true);
      expect(button(els.home, "partner")?.textContent).toBe("Don’t leave out");
      expect(button(els.home, "partner")?.disabled).toBe(false);
      expect(document.activeElement).toBe(button(els.home, "partner"));

      confirm.mockClear().mockReturnValueOnce(false);
      button(els.home, "partner")?.click();
      await flush();
      expect(confirm).toHaveBeenCalledExactlyOnceWith(
        "Stop leaving partner out? If the alarm is armed, this can turn it off, and Auto may not arm it again until "
        + "their phone is counted.");
      expect(leaveMemberOut).toHaveBeenCalledOnce();
      button(els.home, "partner")?.click();
      await flush();
      expect(leaveMemberOut).toHaveBeenLastCalledWith("partner", false);
      expect(button(els.home, "partner")?.textContent).toBe("Leave out");
    });

    it("says when the change was not saved, and reads the status again", async () => {
      const els = harness();
      const fetchStatus = vi.fn(() => Promise.resolve(everyStatus));
      mounted(els, api({ fetchStatus, leaveMemberOut: () => Promise.resolve(null), confirm: () => true }));
      await flush();
      const reads = fetchStatus.mock.calls.length;
      button(els.home, "partner")?.click();
      await flush();
      expect(els.home.querySelector(".status.err")?.textContent).toBe("Couldn’t save the change — try again");
      expect(fetchStatus.mock.calls.length).toBeGreaterThan(reads);
      expect(button(els.home, "partner")?.disabled).toBe(false);
    });

    it("says nothing when the new list answers the question", async () => {
      const listed = (user: string, state: AlarmUncountedMember["status"]): AlarmStatus =>
        status({ uncounted_members: [{ username: user, status: state }] });
      const cases: [string, AlarmStatus, AlarmStatus, boolean][] = [
        ["left out, only the answer was lost", listed("partner", "missing"), listed("partner", "left_out"), false],
        ["taken back, only the answer was lost", listed("partner", "left_out"), listed("partner", "missing"), false],
        ["counted again or gone", listed("partner", "missing"), listed("guest", "missing"), false],
        ["never counted", listed("partner", "held"), listed("partner", "never_counted"), false],
        ["nobody is counted", listed("partner", "held"), { ...listed("partner", "missing"), members: [] }, false],
        ["no longer in Auto", listed("partner", "missing"), { ...listed("partner", "missing"), mode: "armed" }, false],
        ["held instead of missing", listed("partner", "missing"), listed("partner", "held"), true],
        ["still left out", listed("partner", "left_out"), listed("partner", "left_out"), true],
      ];
      for (const [name, before, after, expected] of cases) {
        const els = harness();
        const fetchStatus = vi.fn<AlarmApi["fetchStatus"]>(() => Promise.resolve(before));
        const leaveMemberOut = vi.fn<NonNullable<AlarmApi["leaveMemberOut"]>>(() => {
          fetchStatus.mockResolvedValue(after);
          return Promise.resolve(null);
        });
        const handle = mounted(els, api({ fetchStatus, leaveMemberOut, confirm: () => true }));
        await flush();
        button(els.home, "partner")?.click();
        await flush();
        expect(leaveMemberOut, name).toHaveBeenCalledOnce();
        expect(els.home.querySelector(".status.err") !== null, name).toBe(expected);
        fetchStatus.mockResolvedValue(before); // somebody changes it back later
        await handle.refresh();
        expect(els.home.querySelector(".status.err") !== null, name).toBe(expected);
        handle.dispose();
      }
    });

    it("judges only by a status that was asked for after the change", async () => {
      const els = harness();
      const missing = status({ uncounted_members: [{ username: "partner", status: "missing" }] });
      const fetchStatus = vi.fn<AlarmApi["fetchStatus"]>(() => Promise.resolve(missing));
      const answer = deferred<AlarmMemberLeaveOutResult | null>();
      const handle = mounted(els, api({ fetchStatus, leaveMemberOut: () => answer.promise, confirm: () => true }));
      await flush();
      const notice = (): Element | null => els.home.querySelector(".status.err");
      const [early, late] = [deferred<AlarmStatus | null>(), deferred<AlarmStatus | null>()];
      button(els.home, "partner")?.click();
      fetchStatus.mockReturnValueOnce(early.promise).mockReturnValueOnce(late.promise);
      const refreshed = handle.refresh();
      answer.resolve(null);
      await flush();
      early.resolve(missing);
      await flush();
      expect(notice()).toBeNull();
      late.resolve(null); // the status can't be read, so nobody knows yet
      await flush();
      expect(notice()).toBeNull();
      await refreshed;
      await handle.refresh();
      expect(notice()?.textContent).toBe("Couldn’t save the change — try again");

      await handle.refresh();
      expect(notice()).not.toBeNull(); // it stays until the next try
    });

    it("stops quietly when the panel closes during the change", async () => {
      const els = harness();
      const gate = deferred<AlarmMemberLeaveOutResult | null>();
      const handle = mounted(els, api({
        fetchStatus: () => Promise.resolve(everyStatus), leaveMemberOut: () => gate.promise, confirm: () => true,
      }));
      await flush();
      button(els.home, "partner")?.click();
      handle.dispose();
      gate.resolve(null);
      await flush();
      expect(els.home.childElementCount).toBe(0);
    });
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

  it.each([
    ["mount", "acked", record({ acked_by: "partner", acked_at: 1_800_000_010 })],
    ["mount", "cancelled", record({ state: "cancelled" })],
    ["reconnect", "acked", record({ acked_by: "partner", acked_at: 1_800_000_010 })],
    ["reconnect", "cancelled", record({ state: "cancelled" })],
  ] as const)("restores older fires on %s when the latest event is %s", async (trigger, _resolution, latest) => {
    const older = record({ id: "evt-older", occurred_at: latest.occurred_at - 10 });
    const oldest = record({ id: "evt-oldest", occurred_at: latest.occurred_at - 20 });
    const fetchStatus = vi.fn<AlarmApi["fetchStatus"]>().mockResolvedValue(status({ last_event: latest }));
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>((_limit, cursor) => Promise.resolve(cursor === "older"
      ? { events: [older, oldest], next_cursor: null }
      : { events: [latest], next_cursor: "older" }));
    const ackEvent = vi.fn(api().ackEvent);
    if (trigger === "reconnect") {
      // These fires occurred after the last observed disarm.
      fetchStatus.mockResolvedValueOnce(status({
        mode: "disarmed", mode_set_at: oldest.occurred_at - 1,
      }));
      fetchEvents.mockResolvedValueOnce({ events: [], next_cursor: null });
    }
    const els = harness();
    const handle = mounted(els, api({ fetchStatus, fetchEvents, ackEvent }));
    await flush();
    if (trigger === "reconnect") {
      expect(els.banner.hidden).toBe(true);
      handle.onReconnect();
      await flush();
    }

    expect(fetchEvents).toHaveBeenCalledWith(20, "older");
    const ack = (): HTMLButtonElement | null => els.banner.querySelector(".alarm-banner-ack");
    expect(els.banner.hidden).toBe(false);
    ack()?.click();
    await flush();
    expect(els.banner.hidden).toBe(false);
    ack()?.click();
    await flush();
    expect(ackEvent.mock.calls).toEqual([[older.id], [oldest.id]]);
    expect(els.banner.hidden).toBe(true);
  });

  it("resumes a bounded history recovery on the next poll even before finding a fire", async () => {
    vi.useFakeTimers();
    const latest = record({ state: "cancelled" });
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>((_limit, cursor) => {
      const offset = Number(cursor ?? "0");
      const event = offset === 4 ? record({ id: "evt-deep", occurred_at: latest.occurred_at - offset })
        : { ...latest, id: `evt-${String(offset)}`, occurred_at: latest.occurred_at - offset };
      return Promise.resolve({ events: [event], next_cursor: offset < 4 ? String(offset + 1) : null });
    });
    const els = harness();
    mounted(els, api({ fetchEvents, fetchStatus: () => Promise.resolve(status({ last_event: latest })) }));
    await flush();
    expect(fetchEvents.mock.calls.map(([, cursor]) => cursor)).toEqual([undefined, "1", "2"]);
    expect(els.banner.hidden).toBe(true);
    fetchEvents.mockClear();
    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS);
    expect(fetchEvents.mock.calls.map(([, cursor]) => cursor)).toEqual(["3", "4"]);
    expect(els.banner.classList.contains("fired")).toBe(true);
  });

  it("retries reconnect recovery after a failed status read while last known disarmed", async () => {
    vi.useFakeTimers();
    const older = record();
    const latest = record({ state: "cancelled", id: "evt-latest", occurred_at: older.occurred_at + 1 });
    const fetchStatus = vi.fn<AlarmApi["fetchStatus"]>()
      .mockResolvedValueOnce(status({ mode: "disarmed", mode_set_at: older.occurred_at - 1 }))
      .mockResolvedValueOnce(null)
      .mockResolvedValue(status({ mode: "armed", last_event: latest }));
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>((_limit, cursor) => Promise.resolve(cursor === "older"
      ? { events: [older], next_cursor: null }
      : { events: [latest], next_cursor: "older" }));
    const els = harness();
    const handle = mounted(els, api({ fetchStatus, fetchEvents }));
    await flush();
    handle.onReconnect();
    await flush();
    expect(els.banner.hidden).toBe(true);
    await vi.advanceTimersByTimeAsync(ALARM_POLL_SLOW_MS);
    expect(els.banner.classList.contains("fired")).toBe(true);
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

  it("shows read-only own devices for a member without management rights", async () => {
    const els = harness();
    const fetchDevices = vi.fn(() => Promise.resolve({
      own_only: true as const,
      devices: [
        {
          device_name: "Phone A", counted: true,
          credential_ends_at: 1_815_552_000, credential_ending: false,
        },
        {
          device_name: "Phone B", counted: false,
          credential_ends_at: 1_800_086_400, credential_ending: true,
        },
      ],
    }));
    mountAlarm(els, api({ fetchDevices }), {
      canControl: false, canManage: false, canViewSettings: false, canViewOwnDevices: true,
    });
    await flush();
    expect(fetchDevices).toHaveBeenCalledTimes(1);
    const rows = [...els.panel.querySelectorAll(".alarm-device")];
    expect(rows).toHaveLength(2);
    expect(rows[0]?.textContent).toContain("Phone A");
    expect(rows[0]?.querySelector(".alarm-device-silent")).toBeNull();
    expect(rows[0]?.querySelector(".alarm-device-ending")).toBeNull();
    expect(rows[0]?.querySelector(".alarm-device-remove")).toBeNull();
    expect(rows[0]?.querySelector(".alarm-device-user")).toBeNull();
    expect(rows[1]?.textContent).toContain("Phone B");
    expect(rows[1]?.querySelector(".alarm-device-silent")?.textContent).toBe("Silent");
    expect(rows[1]?.querySelector(".alarm-device-ending")?.textContent).toBe("Sign in again, then unpair and pair again");
    expect(rows[1]?.querySelector(".alarm-device-remove")).toBeNull();
  });

  it("shows a member's own phones only while the last answer allows it", async () => {
    const { panel } = harness();
    const phone = { device_name: "Phone A", counted: true, credential_ends_at: 1_815_552_000, credential_ending: false };
    const allowed = { own_only: true as const, devices: [phone] };
    const fetchDevices = vi.fn<NonNullable<AlarmApi["fetchDevices"]>>()
      .mockResolvedValueOnce(null)
      .mockResolvedValueOnce(allowed)
      .mockRejectedValueOnce(new AlarmAccessError(403))
      .mockResolvedValueOnce(null)
      .mockResolvedValueOnce(allowed)
      .mockResolvedValueOnce({ own_only: true, devices: [] });
    const own = mountOwnAlarmDevices(panel, fetchDevices);
    const reload = panel.querySelector("button");
    const shown = () => [
      [...panel.querySelectorAll(".alarm-device-name")].map((name) => name.textContent),
      panel.querySelector(".status.err") !== null,
      panel.querySelector<HTMLElement>(".alarm-devices-empty")?.hidden,
    ];
    await own.refresh();
    expect(shown()).toEqual([[], true, true]);
    reload?.focus();
    reload?.click();   // one failure at the start hides nothing for good
    await flush();
    expect(shown()).toEqual([["Phone A"], false, true]);
    await own.refresh();   // refused: the phone goes, the message and the focus stay
    expect(shown()).toEqual([[], true, true]);
    expect([panel.hidden, document.activeElement]).toEqual([false, reload]);
    await own.refresh();   // a failure after the refusal doesn't bring it back
    expect(shown()).toEqual([[], true, true]);
    await own.refresh();
    expect(shown()).toEqual([["Phone A"], false, true]);
    await own.refresh();
    expect(shown()).toEqual([[], false, false]);
  });

  it("ignores an older answer that comes after a newer one", async () => {
    const { panel } = harness();
    const older = deferred<AlarmOwnDevicesPage | null>();
    const fetchDevices = vi.fn<NonNullable<AlarmApi["fetchDevices"]>>()
      .mockReturnValueOnce(older.promise)
      .mockRejectedValueOnce(new AlarmAccessError(403));
    const own = mountOwnAlarmDevices(panel, fetchDevices);
    const first = own.refresh();
    await own.refresh();
    older.resolve({ own_only: true, devices: [
      { device_name: "Phone A", counted: true, credential_ends_at: 1_815_552_000, credential_ending: false },
    ] });
    await first;
    expect(panel.querySelector(".alarm-device")).toBeNull();
  });

  it("shows presence device details and removes a device only after confirmation", async () => {
    const els = harness();
    const enrolled: AlarmDevicesPage["devices"] = [
      {
        device_id: "test-phone", username: "test-owner", device_name: "Synthetic Phone",
        platform: "ios", state: "away", last_seen_at: 1_800_000_000, enrolled_at: 1_790_000_000, silent: true,
        credential_ends_at: 1_800_086_400, credential_ending: true,
      },
      {
        device_id: "test-watch", username: "test-guest", device_name: "Synthetic Watch",
        platform: null, state: null, last_seen_at: null, enrolled_at: 1_800_000_000, silent: false,
        credential_ends_at: 1_815_552_000, credential_ending: false,
      },
      {
        device_id: "test-tablet", username: "test-guest", device_name: "Synthetic Tablet",
        platform: null, state: null, last_seen_at: null, enrolled_at: 1_800_000_000, silent: false,
      },
    ];
    let remaining = enrolled;
    const fetchDevices = vi.fn(() => Promise.resolve({ devices: remaining, silent_device_threshold_s: 604800 }));
    const unenrollDevice = vi.fn((deviceId: string) => {
      remaining = remaining.filter((device) => device.device_id !== deviceId);
      return Promise.resolve({ ok: true as const, device_id: deviceId, username: "test-owner", effective_armed: false });
    });
    const confirm = vi.fn().mockReturnValueOnce(false).mockReturnValueOnce(true);
    const alarmApi = api({ fetchDevices, unenrollDevice, confirm });
    const readOnly = harness();
    mounted(readOnly, alarmApi, false);
    await flush();
    expect(readOnly.panel.querySelector(".alarm-devices")).toBeNull();
    expect(fetchDevices).not.toHaveBeenCalled();

    mounted(els, alarmApi);
    await flush();
    const phone = els.panel.querySelector('.alarm-device[data-id="test-phone"]');
    expect(phone?.textContent).toContain("Synthetic Phone");
    expect(phone?.textContent).toContain("test-owner");
    expect(phone?.textContent).toContain("iOS");
    expect(phone?.querySelector("time")?.dateTime).toBe("2027-01-15T08:00:00.000Z");
    expect(phone?.querySelector(".alarm-device-silent")?.textContent).toBe("Silent");
    expect(els.panel.querySelector('.alarm-device[data-id="test-tablet"]')?.textContent).toContain("Never reported");
    const ends = (id: string) => els.panel.querySelector(`.alarm-device[data-id="${id}"] .alarm-device-ends`);
    const ending = (id: string) => els.panel.querySelector(`.alarm-device[data-id="${id}"] .alarm-device-ending`);
    expect(ends("test-phone")?.textContent).toMatch(/^Pairing valid until .+/);
    expect(ends("test-phone")?.querySelector("time")?.dateTime).toBe("2027-01-16T08:00:00.000Z");
    expect(ending("test-phone")?.textContent).toBe("Sign in again, then unpair and pair again");
    expect(ends("test-watch")?.querySelector("time")?.dateTime).toBe("2027-07-14T08:00:00.000Z");
    expect(ending("test-watch")).toBeNull();
    expect([ends("test-tablet"), ending("test-tablet")]).toEqual([null, null]); // a server before 0.107.0
    const remove = phone?.querySelector<HTMLButtonElement>(".alarm-device-remove");
    remove?.click();
    expect(unenrollDevice).not.toHaveBeenCalled();
    remove?.click();
    expect(confirm).toHaveBeenLastCalledWith(expect.stringContaining("Synthetic Phone (test-owner)"));
    expect(remove?.disabled).toBe(true);
    await flush();
    expect(unenrollDevice).toHaveBeenCalledExactlyOnceWith("test-phone");
    expect(els.panel.querySelector('.alarm-device[data-id="test-phone"]')).toBeNull();
    expect(els.panel.querySelector(".alarm-devices .status.ok")?.textContent).toContain("Removed Synthetic Phone");
  });

  it("warns that a removal can arm or turn off the alarm in Auto mode", async () => {
    const els = harness();
    let armed = false;
    const unenrollDevice = vi.fn((deviceId: string) => {
      armed = true;
      return Promise.resolve({ ok: true as const, device_id: deviceId, username: "test-owner", effective_armed: true });
    });
    const confirm = vi.fn().mockReturnValueOnce(false).mockReturnValue(true);
    const fetchStatus = vi.fn(() => Promise.resolve(status({
      mode: "auto", effective_armed: armed, household: armed ? "empty" : "occupied",
    })));
    mounted(els, api({
      fetchStatus,
      fetchDevices: () => Promise.resolve({
        devices: [
          {
            device_id: "test-phone", username: "test-owner", device_name: "Synthetic Phone", platform: "ios",
            state: "home", last_seen_at: 1_800_000_000, enrolled_at: 1_790_000_000, silent: false,
          },
          {
            device_id: "test-tablet", username: "test-guest", device_name: "Synthetic Tablet", platform: null,
            state: "away", last_seen_at: 1_800_000_000, enrolled_at: 1_790_000_000, silent: false,
          },
        ],
        silent_device_threshold_s: 604800,
      }),
      unenrollDevice,
      confirm,
    }));
    await flush();
    const before = els.home.querySelector(".alarm-chip")?.textContent;
    const remove = els.panel.querySelector<HTMLButtonElement>('[data-id="test-phone"] .alarm-device-remove');
    remove?.click();
    expect(confirm).toHaveBeenCalledWith(
      expect.stringContaining("In Auto mode, removing a person’s last phone can arm the alarm immediately, turn it off, or keep it from arming"),
    );
    await flush();
    expect(unenrollDevice).not.toHaveBeenCalled();
    remove?.click();
    await flush();
    expect(unenrollDevice).toHaveBeenCalledExactlyOnceWith("test-phone");
    expect(els.home.querySelector(".alarm-chip")?.textContent).not.toBe(before);
  });

  it("reloads devices only on request and keeps focus and removals stable", async () => {
    vi.useFakeTimers();
    const els = harness();
    const phone: AlarmDevicesPage["devices"][number] = {
      device_id: "test-phone", username: "test-owner", device_name: "Synthetic Phone", platform: "ios",
      state: null, last_seen_at: null, enrolled_at: 1_790_000_000, silent: true,
    };
    const tablet = { ...phone, device_id: "test-tablet", device_name: "Synthetic Tablet" };
    let devices = [phone, tablet];
    const gate = deferred<{ ok: true; device_id: string; username: string; effective_armed: boolean } | null>();
    const fetchDevices = vi.fn((): Promise<AlarmDevicesPage | null> =>
      Promise.resolve({ devices: structuredClone(devices), silent_device_threshold_s: 604800 }));
    const unenrollDevice = vi.fn(() => gate.promise);
    const confirm = vi.fn(() => true);
    mounted(els, api({ fetchDevices, unenrollDevice, confirm }));
    await flush();
    const button = (id: string): HTMLButtonElement | null =>
      els.panel.querySelector(`[data-id="${id}"] .alarm-device-remove`);
    const refresh = els.panel.querySelector<HTMLButtonElement>(".alarm-devices > button");
    expect(refresh?.hidden).toBe(false);
    expect(refresh?.textContent).toBe("Refresh");
    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS * 3);
    expect(fetchDevices).toHaveBeenCalledTimes(1);

    // A report that arrived after mount shows on Refresh; the focused row keeps the focus.
    button("test-tablet")?.focus();
    devices = [{ ...phone, state: "home", last_seen_at: 1_800_000_000, silent: false }, tablet];
    refresh?.click();
    await flush();
    expect(els.panel.querySelector('[data-id="test-phone"]')?.textContent).toContain("Last seen");
    expect(document.activeElement).toBe(button("test-tablet"));

    // One removal at a time, also across a reload that repaints the rows.
    button("test-tablet")?.click();
    expect(button("test-phone")?.disabled).toBe(true);
    devices = [{ ...phone, state: "away", last_seen_at: 1_800_000_100, silent: false }, tablet];
    refresh?.click();
    await flush();
    expect([button("test-phone")?.disabled, button("test-tablet")?.disabled]).toEqual([true, true]);
    els.panel.querySelector('[data-id="test-phone"] .alarm-device-remove')?.dispatchEvent(new MouseEvent("click"));
    expect(confirm).toHaveBeenCalledTimes(1);
    expect(unenrollDevice).toHaveBeenCalledExactlyOnceWith("test-tablet");

    // The reload after the removal fails: its error does not erase the removal outcome.
    fetchDevices.mockResolvedValueOnce(null);
    gate.resolve({ ok: true, device_id: "test-tablet", username: "test-owner", effective_armed: false });
    await flush();
    const messages = (): (string | null)[] =>
      [...els.panel.querySelectorAll(".alarm-devices > .status")].map((node) => node.textContent);
    expect(messages()).toEqual(["Couldn’t load presence devices — try again", "✓ Removed Synthetic Tablet"]);
    // No row stays that no answer has confirmed: this person may have lost the right to manage phones.
    expect(els.panel.querySelector(".alarm-device")).toBeNull();
    devices = [phone];
    refresh?.click();
    await flush();
    expect(button("test-phone")?.disabled).toBe(false);
    expect(button("test-tablet")).toBeNull();
    button("test-phone")?.focus();
    fetchDevices.mockResolvedValueOnce(null);
    refresh?.click();
    await flush();
    expect(document.activeElement).toBe(refresh);
    refresh?.click();
    await flush();

    // Focus moves to Refresh once the focused row is gone.
    button("test-phone")?.focus();
    devices = [];
    refresh?.click();
    await flush();
    expect(messages()).toEqual(["", "✓ Removed Synthetic Tablet"]);
    expect(document.activeElement).toBe(refresh);
  });

  it("keeps the other rows usable while the reload after a removal hangs", async () => {
    const els = harness();
    const row = (id: string): AlarmDevicesPage["devices"][number] => ({
      device_id: id, username: "test-owner", device_name: id, platform: null,
      state: "home", last_seen_at: 1_800_000_000, enrolled_at: 1_790_000_000, silent: false,
    });
    const page = (...ids: string[]): AlarmDevicesPage => ({ devices: ids.map(row), silent_device_threshold_s: 604800 });
    const hung = deferred<AlarmDevicesPage | null>();
    const fetchDevices = vi.fn<() => Promise<AlarmDevicesPage | null>>().mockReturnValue(hung.promise)
      .mockResolvedValueOnce(page("test-phone", "test-tablet"));
    const unenrollDevice = vi.fn((deviceId: string) => Promise.resolve({
      ok: true as const, device_id: deviceId, username: "test-owner", effective_armed: false,
    }));
    mounted(els, api({ fetchDevices, unenrollDevice, confirm: () => true }));
    await flush();
    const button = (id: string): HTMLButtonElement | null =>
      els.panel.querySelector(`[data-id="${id}"] .alarm-device-remove`);
    button("test-phone")?.click();
    await flush();
    expect(fetchDevices).toHaveBeenCalledTimes(2);
    expect(button("test-phone")).toBeNull();
    expect(button("test-tablet")?.disabled).toBe(false);
    button("test-tablet")?.click();
    await flush();
    expect(unenrollDevice.mock.calls).toEqual([["test-phone"], ["test-tablet"]]);
    expect(els.panel.querySelector<HTMLElement>(".alarm-devices-empty")?.hidden).toBe(false);

    // The first reload's late answer is superseded and cannot bring a removed row back.
    fetchDevices.mockResolvedValue(page());
    els.panel.querySelector<HTMLButtonElement>(".alarm-devices > button")?.click();
    hung.resolve(page("test-tablet"));
    await flush();
    expect(els.panel.querySelector(".alarm-device")).toBeNull();
  });

  it("returns keyboard focus after a removal, unless it moved elsewhere", async () => {
    const els = harness();
    const phone: AlarmDevicesPage["devices"][number] = {
      device_id: "test-phone", username: "test-owner", device_name: "Synthetic Phone", platform: null,
      state: "home", last_seen_at: 1_800_000_000, enrolled_at: 1_790_000_000, silent: false,
    };
    let result = deferred<null>();
    mounted(els, api({
      fetchDevices: () => Promise.resolve({ devices: [phone], silent_device_threshold_s: 604800 }),
      unenrollDevice: () => result.promise,
      confirm: () => true,
    }));
    await flush();
    const button = els.panel.querySelector<HTMLButtonElement>(".alarm-device-remove");
    button?.focus();
    button?.click();
    button?.blur();   // browsers drop the focus of a button that becomes disabled
    result.resolve(null);
    await flush();
    expect(document.activeElement).toBe(button);

    result = deferred<null>();
    const refresh = els.panel.querySelector<HTMLButtonElement>(".alarm-devices > button");
    const field = els.panel.querySelector("input");
    button?.click();
    field?.focus();
    result.resolve(null);
    await flush();
    expect(document.activeElement).toBe(field);
    expect(document.activeElement).not.toBe(refresh);
  });

  it("reports device load and removal failures and recovers through the refresh button", async () => {
    const els = harness();
    const page: AlarmDevicesPage = {
      devices: [{
        device_id: "test-phone", username: "test-owner", device_name: "Synthetic Phone",
        platform: "android", state: "home", last_seen_at: 1_800_000_000, enrolled_at: 1_790_000_000, silent: false,
      }],
      silent_device_threshold_s: 604800,
    };
    const fetchDevices = vi.fn((): Promise<AlarmDevicesPage | null> => Promise.resolve(page));
    fetchDevices.mockResolvedValueOnce(null);
    mounted(els, api({ fetchDevices, unenrollDevice: () => Promise.resolve(null), confirm: () => true }));
    await flush();
    const [message, removal] = els.panel.querySelectorAll(".alarm-devices > .status");
    const retry = els.panel.querySelector<HTMLButtonElement>(".alarm-devices > button");
    expect(message?.className).toBe("status err");
    expect(retry?.hidden).toBe(false);
    expect(retry?.textContent).toBe("Refresh");
    retry?.click();
    await flush();
    expect(message?.textContent).toBe("");
    expect(retry?.hidden).toBe(false);

    els.panel.querySelector<HTMLButtonElement>(".alarm-device-remove")?.click();
    await flush();
    expect(removal?.textContent).toContain("remove the device");
    const remove = els.panel.querySelector<HTMLButtonElement>('.alarm-device[data-id="test-phone"] .alarm-device-remove');
    expect(remove?.disabled).toBe(false);
  });

  it("clears the phones at once on a refusal, also while a newer refresh hangs", async () => {
    const own = { own_only: true as const, devices: [
      { device_name: "Phone A", counted: true, credential_ends_at: 1_815_552_000, credential_ending: false },
    ] };
    const roster: AlarmDevicesPage = { silent_device_threshold_s: 604800, devices: [{
      device_id: "test-phone", username: "test-owner", device_name: "Synthetic Phone", platform: null,
      state: "home", last_seen_at: 1_800_000_000, enrolled_at: 1_790_000_000, silent: false,
    }] };
    for (const [page, mount] of [
      [own, (panel: HTMLElement, fetchDevices: NonNullable<AlarmApi["fetchDevices"]>) => {
        void mountOwnAlarmDevices(panel, fetchDevices).refresh();
      }],
      [roster, (panel: HTMLElement, fetchDevices: NonNullable<AlarmApi["fetchDevices"]>) => {
        mounted({ ...harness(), panel }, api({ fetchDevices, unenrollDevice: () => Promise.resolve(null) }));
      }],
    ] as const) {
      const { panel } = harness();
      document.body.append(panel);
      const refusal = deferred<null>();
      const hung = deferred<AlarmOwnDevicesPage | AlarmDevicesPage | null>();
      const fetchDevices = vi.fn<NonNullable<AlarmApi["fetchDevices"]>>()
        .mockResolvedValueOnce(page).mockReturnValueOnce(refusal.promise.then(() => { throw new AlarmAccessError(403); })).mockReturnValueOnce(hung.promise);
      mount(panel, fetchDevices);
      await flush();
      const rows = () => panel.querySelectorAll(".alarm-device").length;
      const reload = panel.querySelector<HTMLButtonElement>(".alarm-devices > button");
      expect(rows()).toBe(1);
      reload?.click();
      reload?.click();
      panel.querySelector<HTMLButtonElement>(".alarm-device-remove")?.focus();
      refusal.resolve(null);
      await flush();
      expect([rows(), panel.querySelector(".alarm-devices .status.err") !== null]).toEqual([0, true]);
      if (page === roster) expect(document.activeElement).toBe(reload);
      expect(panel.querySelector<HTMLElement>(".alarm-devices")?.hidden).toBe(false);
      // That request was sent before the refusal, so it shows nothing. A new one does.
      hung.resolve(page);
      await flush();
      expect(rows()).toBe(0);
      fetchDevices.mockResolvedValueOnce(page);
      reload?.click();
      await flush();
      expect(rows()).toBe(1);
      panel.remove();
    }
  });

  it("takes other members' phones away at once if an answer has only the own ones", async () => {
    const roster: AlarmDevicesPage = { silent_device_threshold_s: 604800, devices: [{
      device_id: "test-phone", username: "test-guest", device_name: "Guest Phone", platform: null,
      state: "home", last_seen_at: 1_800_000_000, enrolled_at: 1_790_000_000, silent: false,
    }] };
    const own: AlarmOwnDevicesPage = { own_only: true, devices: [
      { device_name: "Phone A", counted: true, credential_ends_at: 1_815_552_000, credential_ending: false },
    ] };
    const els = harness();
    const narrowed = deferred<AlarmOwnDevicesPage>();
    const hung = deferred<AlarmDevicesPage>();
    const fetchDevices = vi.fn<NonNullable<AlarmApi["fetchDevices"]>>()
      .mockResolvedValueOnce(roster).mockReturnValueOnce(narrowed.promise).mockReturnValueOnce(hung.promise);
    mounted(els, api({ fetchDevices, unenrollDevice: () => Promise.resolve(null) }));
    await flush();
    const names = () => [...els.panel.querySelectorAll(".alarm-device-name")].map((name) => name.textContent);
    const reload = els.panel.querySelector<HTMLButtonElement>(".alarm-devices > button");
    expect(names()).toEqual(["Guest Phone"]);
    reload?.click();
    reload?.click();
    els.panel.querySelector<HTMLButtonElement>(".alarm-device-remove")?.focus();
    narrowed.resolve(own);
    await flush();
    expect(names()).toEqual(["Phone A"]);
    expect(els.panel.querySelector(".alarm-device-remove")).toBeNull();
    expect(document.activeElement).toBe(reload);
    hung.resolve(roster);   // sent before the rights went
    await flush();
    expect(names()).toEqual(["Phone A"]);
    fetchDevices.mockResolvedValueOnce(roster);
    reload?.click();
    await flush();
    expect(names()).toEqual(["Guest Phone"]);
  });

  it("shows what the rights allow for every order of two overlapping answers", async () => {
    const own: AlarmOwnDevicesPage = { own_only: true, devices: [
      { device_name: "Own", counted: true, credential_ends_at: 1_815_552_000, credential_ending: false },
    ] };
    const all: AlarmDevicesPage = { silent_device_threshold_s: 604800, devices: [{
      device_id: "test-phone", username: "test-guest", device_name: "All", platform: null,
      state: "home", last_seen_at: 1_800_000_000, enrolled_at: 1_790_000_000, silent: false,
    }] };
    const answers = { all, own, refused: "refused", failed: null } as const;
    type Answer = keyof typeof answers;
    const kinds = Object.keys(answers) as Answer[];
    const rank = { all: 2, own: 1, refused: 0 };
    const shows = (answer: Answer): string => answer === "all" ? "All" : answer === "own" ? "Own" : "error";
    for (const first of kinds) for (const second of kinds) for (const secondComesFirst of [false, true]) {
      const els = harness();
      const waiting: ((answer: Answer) => void)[] = [];
      const fetchDevices = vi.fn<NonNullable<AlarmApi["fetchDevices"]>>()
        .mockResolvedValueOnce(all)
        .mockImplementation(() => new Promise((resolve, reject) => {
          waiting.push((answer) => {
            const value = answers[answer];
            if (value === "refused") reject(new AlarmAccessError(403));
            else resolve(value);
          });
        }));
      mounted(els, api({ fetchDevices, unenrollDevice: () => Promise.resolve(null) }));
      await flush();
      const shown = (): string => els.panel.querySelector(".alarm-devices .status.err") !== null
        ? "error" : els.panel.querySelector(".alarm-device-name")?.textContent ?? "";
      const reload = els.panel.querySelector<HTMLButtonElement>(".alarm-devices > button");
      reload?.click();
      reload?.click();
      const order = `${first}, ${second}${secondComesFirst ? " (first)" : ""}`;
      if (secondComesFirst) {
        waiting[1]?.(second);
        await flush();
        expect(shown(), order).toBe(shows(second));
        waiting[0]?.(first);
        await flush();
        expect(shown(), order).toBe(shows(second));   // older than what counted
      } else {
        waiting[0]?.(first);
        await flush();
        const lowered = first === "own" || first === "refused";
        expect(shown(), order).toBe(lowered ? shows(first) : "All");
        waiting[1]?.(second);
        await flush();
        const raises = lowered && second !== "failed" && rank[second] > rank[first];
        expect(shown(), order).toBe(raises ? shows(first) : shows(second));
      }
      // A request sent now always counts.
      reload?.click();
      waiting[2]?.("all");
      await flush();
      expect(shown(), order).toBe("All");
    }
  });

  it("ignores a refusal that comes after a newer answer", async () => {
    const { panel } = harness();
    const refusal = deferred<null>();
    const fetchDevices = vi.fn<NonNullable<AlarmApi["fetchDevices"]>>()
      .mockReturnValueOnce(refusal.promise.then(() => { throw new AlarmAccessError(403); }))
      .mockResolvedValueOnce({ own_only: true, devices: [
        { device_name: "Phone A", counted: true, credential_ends_at: 1_815_552_000, credential_ending: false },
      ] });
    const own = mountOwnAlarmDevices(panel, fetchDevices);
    const first = own.refresh();
    await own.refresh();
    refusal.resolve(null);
    await first;
    expect(panel.querySelectorAll(".alarm-device")).toHaveLength(1);
    own.dispose();
  });

  it("waits for the newest initial request in own-phones views and handles promotion, periodic refresh, and removal-status clearing", async () => {
    vi.useFakeTimers();
    const { panel } = harness();
    document.body.append(panel);
    const first = deferred<AlarmOwnDevicesPage>();
    const second = deferred<AlarmOwnDevicesPage>();
    const fetchOwn = vi.fn<NonNullable<AlarmApi["fetchDevices"]>>()
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise)
      .mockResolvedValueOnce({
        silent_device_threshold_s: 604800,
        devices: [{
          device_id: "promoted-phone", username: "alex", device_name: "Promoted Phone",
          platform: "android", state: "home", last_seen_at: 1_800_000_000, enrolled_at: 1_790_000_000, silent: false,
        }],
      });
    const own = mountOwnAlarmDevices(panel, fetchOwn);
    const r1 = own.refresh();
    const r2 = own.refresh();
    // First overlapping answer must not paint while a newer request is already running.
    first.resolve({ own_only: true, devices: [
      { device_name: "Stale Phone", counted: true, credential_ends_at: 1_815_552_000, credential_ending: false },
    ] });
    await r1;
    expect(panel.querySelector(".alarm-device")).toBeNull();
    second.resolve({ own_only: true, devices: [
      { device_name: "Newest Phone", counted: true, credential_ends_at: 1_815_552_000, credential_ending: false },
    ] });
    await r2;
    expect(panel.querySelector(".alarm-device-name")?.textContent).toBe("Newest Phone");
    // Periodic timer refreshes while connected and renders the full list without error after a promotion.
    await vi.advanceTimersByTimeAsync(ALARM_POLL_SLOW_MS);
    await flush();
    expect(panel.querySelector(".status.err")).toBeNull();
    expect(panel.querySelector(".alarm-device-name")?.textContent).toBe("Promoted Phone");
    expect(panel.querySelector(".alarm-device-remove")).toBeNull();
    own.dispose();
    panel.remove();

    // In manager view, losing rights (narrower answer or refusal) clears the "Removed ..." line, and the timer polls.
    for (const loss of ["narrow", "refused"] as const) {
      const els = harness();
      const phone: AlarmDevicesPage["devices"][number] = {
        device_id: "p1", username: "owner", device_name: "Old Phone",
        platform: null, state: "home", last_seen_at: 1_800_000_000, enrolled_at: 1_790_000_000, silent: false,
      };
      const fetchDevices = vi.fn<NonNullable<AlarmApi["fetchDevices"]>>()
        .mockResolvedValueOnce({ devices: [phone], silent_device_threshold_s: 604800 })
        .mockResolvedValueOnce({ devices: [], silent_device_threshold_s: 604800 })
        .mockImplementationOnce(() => loss === "narrow"
          ? Promise.resolve({ own_only: true, devices: [] })
          : Promise.reject(new AlarmAccessError(403)));
      const handle = mounted(els, api({
        fetchDevices,
        unenrollDevice: () => Promise.resolve({ ok: true, device_id: "p1", username: "owner", effective_armed: false }),
        confirm: () => true,
      }));
      await flush();
      els.panel.querySelector<HTMLButtonElement>(".alarm-device-remove")?.click();
      await flush();
      expect(els.panel.textContent).toContain("Removed Old Phone");
      await vi.advanceTimersByTimeAsync(ALARM_POLL_SLOW_MS);
      await flush();
      expect(els.panel.textContent).not.toContain("Removed Old Phone");
      handle.dispose();
    }
  });

  it("does not repaint a removed phone's list after a refresh has failed or shown less", async () => {
    const row = (id: string): AlarmDevicesPage["devices"][number] => ({
      device_id: id, username: "test-owner", device_name: id, platform: null,
      state: "home", last_seen_at: 1_800_000_000, enrolled_at: 1_790_000_000, silent: false,
    });
    const own: AlarmOwnDevicesPage = { own_only: true, devices: [
      { device_name: "Phone A", counted: true, credential_ends_at: 1_815_552_000, credential_ending: false },
    ] };
    for (const [answer, names] of [[null, []], [own, ["Phone A"]]] as const) {
      const els = harness();
      const removal = deferred<{ ok: true; device_id: string; username: string; effective_armed: boolean }>();
      const fetchDevices = vi.fn<NonNullable<AlarmApi["fetchDevices"]>>()
        .mockResolvedValueOnce({ devices: [row("test-phone"), row("test-tablet")], silent_device_threshold_s: 604800 })
        .mockResolvedValueOnce(answer)
        .mockReturnValue(deferred<null>().promise);
      mounted(els, api({ fetchDevices, unenrollDevice: () => removal.promise, confirm: () => true }));
      await flush();
      els.panel.querySelector<HTMLButtonElement>(".alarm-device-remove")?.click();
      els.panel.querySelector<HTMLButtonElement>(".alarm-devices > button")?.click();
      await flush();
      removal.resolve({ ok: true, device_id: "test-phone", username: "test-owner", effective_armed: false });
      await flush();
      expect([...els.panel.querySelectorAll(".alarm-device-name")].map((name) => name.textContent)).toEqual(names);
      expect(els.panel.querySelector<HTMLElement>(".alarm-devices-empty")?.hidden).toBe(true);
    }
  });

  it("shows an error in the device section, and keeps the rest, when device access is denied", async () => {
    const els = harness();
    mounted(els, api({
      fetchDevices: () => Promise.reject(new AlarmAccessError(403)),
      unenrollDevice: () => Promise.resolve(null),
    }));
    await flush();
    expect(els.panel.querySelector(".alarm-devices .status.err")?.textContent).toContain("Couldn’t load presence devices");
    expect(els.panel.querySelector(".alarm-device")).toBeNull();
    expect(els.panel.hidden).toBe(false);
    expect(els.panel.querySelector("form")).not.toBeNull();
  });

  it("submits an edited threshold in seconds and omits it from unrelated saves", async () => {
    const els = harness();
    const stored = settings({ silent_device_threshold_s: 604_801 });
    const saveSettings = vi.fn((body: AlarmSettingsRequest) => Promise.resolve({ ok: true as const, ...stored, ...body }));
    mounted(els, api({
      fetchSettings: () => Promise.resolve(stored),
      saveSettings,
    }));
    await flush();
    const form = els.panel.querySelector("form");
    const threshold = form?.querySelector<HTMLInputElement>('input[min="1"][max="90"]');
    expect(threshold?.value).toBe("7");
    form?.requestSubmit();
    await flush();
    expect(saveSettings).toHaveBeenCalledTimes(1);
    expect(saveSettings.mock.calls[0]?.[0]).not.toHaveProperty("silent_device_threshold_s");
    if (threshold === undefined || threshold === null) throw new Error("Missing silent-device threshold");
    threshold.value = "91";
    form?.requestSubmit();
    expect(saveSettings).toHaveBeenCalledTimes(1);
    threshold.value = "3";
    form?.requestSubmit();
    await flush();
    expect(saveSettings).toHaveBeenLastCalledWith(expect.objectContaining({ silent_device_threshold_s: 259_200 }));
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

  it("keeps the configured watch when discovery reports a different kind for the same node", async () => {
    const saveSettings = vi.fn(api().saveSettings);
    const els = harness();
    const handle = mounted(els, api({ saveSettings }));
    handle.setDevices({ "11": device({ type: "motion", name: "Hall PIR" }) });
    await flush();
    const boxes = [...els.panel.querySelectorAll<HTMLInputElement>('input[data-node="11"]')];
    expect(boxes.map((box) => [box.dataset.kind, box.checked])).toEqual([["motion", false], ["door", true]]);
    expect(boxes[0]?.parentElement?.textContent).not.toBe(boxes[1]?.parentElement?.textContent);

    els.panel.querySelector("form")?.requestSubmit();
    await flush();
    expect(saveSettings).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      enabled_sensors: [{ node: 11, kind: "door" }],
    }));
  });

  it.each([false, true])("shows the alarm to a member with control=%s", async (control) => {
    const els = harness();
    const fetchSettings = vi.fn(api().fetchSettings);
    const fetchDevices = vi.fn(() => Promise.resolve({ silent_device_threshold_s: DAY_S, devices: [] }));
    mounted(els, api({
      fetchStatus: () => Promise.resolve(status({ last_event: record() })),
      fetchEvents: () => Promise.resolve({
        events: [record(), record({ id: "redacted", acked_at: 1_800_000_100 })], next_cursor: null,
      }),
      fetchSettings,
      fetchDevices,
      unenrollDevice: vi.fn(),
    }), control, false);
    await flush();
    expect(els.banner.hidden).toBe(false);
    expect(els.panel.querySelector(".alarm-event")).not.toBeNull();
    expect(els.panel.querySelector('[data-id="redacted"] .alarm-event-acked')?.textContent)
      .toBe("Alarm acknowledged");
    expect(els.banner.querySelector("button") !== null).toBe(control);
    expect(els.home.querySelectorAll(".alarm-mode-btn")).toHaveLength(control ? 3 : 0);
    expect(els.panel.querySelector(".alarm-event-ack") !== null).toBe(control);
    expect(els.panel.querySelector("form")).toBeNull();
    expect(els.panel.querySelector(".alarm-devices")).toBeNull();
    expect(fetchSettings).not.toHaveBeenCalled();
    expect(fetchDevices).not.toHaveBeenCalled();
  });

  it("shows read-only settings without a save button to a view-only manager", async () => {
    const els = harness();
    const fetchSettings = vi.fn<AlarmApi["fetchSettings"]>()
      .mockResolvedValueOnce(null)
      .mockResolvedValue(settings({ silent_device_threshold_s: 3 * DAY_S }));
    const saveSettings = vi.fn(api().saveSettings);
    const fetchDevices = vi.fn(() => Promise.resolve({ silent_device_threshold_s: DAY_S, devices: [] }));
    const handle = mounted(els, api({
      fetchStatus: () => Promise.resolve(status({ last_event: record() })),
      fetchEvents: () => Promise.resolve({ events: [record()], next_cursor: null }),
      fetchSettings,
      saveSettings,
      fetchDevices,
      unenrollDevice: vi.fn(),
    }), false, false, true);
    await flush();
    expect(fetchSettings).toHaveBeenCalledTimes(1);
    expect(fetchDevices).not.toHaveBeenCalled();
    expect(els.panel.querySelector(".alarm-devices")).toBeNull();
    expect(els.home.querySelectorAll(".alarm-mode-btn")).toHaveLength(0);
    expect(els.banner.querySelector("button")).toBeNull();
    expect(els.panel.querySelector(".alarm-event-ack")).toBeNull();

    const form = els.panel.querySelector<HTMLFormElement>("form.alarm-settings");
    expect(form).not.toBeNull();
    expect(form?.querySelector('button[type="submit"]')).toBeNull();
    expect(els.panel.textContent).toContain("Couldn’t load alarm settings — try again");
    const retry = [...(form?.querySelectorAll("button") ?? [])].find((btn) => btn.textContent === "Retry");
    expect(retry?.hidden).toBe(false);
    retry?.click();
    await flush();

    expect(fetchSettings).toHaveBeenCalledTimes(2);
    expect(retry?.hidden).toBe(true);
    const inputs = [...(form?.querySelectorAll<HTMLInputElement>("input") ?? [])];
    expect(inputs.length).toBeGreaterThan(0);
    expect(inputs.every((input) => input.disabled)).toBe(true);
    expect(form?.querySelector<HTMLFieldSetElement>("fieldset.alarm-sensors")?.disabled).toBe(true);
    expect(inputs[0]?.value).toBe("30");

    handle.setDevices({
      "11": device({ type: "door", name: "Front door", room: "Hall" }),
      "16": device({ type: "motion", name: "Hall PIR" }),
    });
    const checkboxes = [...(form?.querySelectorAll<HTMLInputElement>('input[type="checkbox"]') ?? [])];
    expect(checkboxes).toHaveLength(2);
    expect(checkboxes.every((box) => box.disabled)).toBe(true);

    form?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    await flush();
    expect(saveSettings).not.toHaveBeenCalled();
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

  it("refreshes on reconnect and polls slowly in manual disarm", async () => {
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
    fetchStatus.mockResolvedValue(status({ mode: "disarmed" }));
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

  it("refreshes status immediately on visible, focus and reconnect", async () => {
    const fetchStatus = vi.fn(api().fetchStatus);
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    const handle = mounted(harness(), api({ fetchStatus }));
    try {
      await flush();
      document.dispatchEvent(new Event("visibilitychange"));
      expect(fetchStatus).toHaveBeenCalledTimes(1);
      visibility.mockReturnValue("visible");
      document.dispatchEvent(new Event("visibilitychange"));
      expect(fetchStatus).toHaveBeenCalledTimes(2);
      window.dispatchEvent(new Event("focus"));
      expect(fetchStatus).toHaveBeenCalledTimes(3);
      handle.onReconnect();
      expect(fetchStatus).toHaveBeenCalledTimes(4);
      handle.dispose();
      document.dispatchEvent(new Event("visibilitychange"));
      window.dispatchEvent(new Event("focus"));
      expect(fetchStatus).toHaveBeenCalledTimes(4);
    } finally {
      visibility.mockRestore();
    }
  });

  it("clears the Disarmed selection when a status read fails after a remote arm", async () => {
    let remoteMode: AlarmMode = "disarmed";
    const fetchStatus = vi.fn<AlarmApi["fetchStatus"]>(() => Promise.resolve(status({ mode: remoteMode })));
    const els = harness();
    const handle = mounted(els, api({ fetchStatus }));
    await flush();
    expect(els.home.querySelector(".alarm-mode-btn.active")?.textContent).toBe("Disarmed");
    remoteMode = "armed";
    fetchStatus.mockResolvedValueOnce(null);
    window.dispatchEvent(new Event("focus"));
    await flush();
    expect(els.home.querySelector(".alarm-chip")?.textContent).toBe("Could not load alarm status");
    expect(els.home.querySelector(".alarm-mode-btn.active")).toBeNull();
    expect(els.home.querySelectorAll('.alarm-mode-btn[aria-pressed="false"]')).toHaveLength(3);

    handle.onReconnect();
    await flush();
    expect(els.home.querySelector('.alarm-mode-btn.active[aria-pressed="true"]')?.textContent).toBe("Armed");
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
    let latest = record({ state: "pending" });
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>((_limit, cursor) => Promise.resolve(cursor === "c1"
      ? {
        events: [record({ id: "evt-2", node: 16, kind: "motion", occurred_at: 1_799_999_999 })],
        next_cursor: null,
      } : { events: [latest], next_cursor: "c1" }));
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
    latest = record({ state: "cancelled" });
    await handle.refresh();
    expect(delay?.value).toBe("45");
    expect(els.panel.querySelectorAll(".alarm-event")).toHaveLength(2);
    expect(els.panel.querySelector(".alarm-event-state")?.textContent).toBe("Cancelled");
  });

  it.each([
    ["empty", true, []],
    ["read-only", false, [record()]],
    ["pending, cancelled or acknowledged", true, [
      record({ id: "pending", state: "pending" }),
      record({ id: "cancelled", state: "cancelled" }),
      record({ id: "acked", acked_by: "owner", acked_at: 1_800_000_100 }),
    ]],
  ] as const)("hides Acknowledge all for %s history", async (_label, canControl, events) => {
    const els = harness();
    mounted(els, api({ fetchEvents: () => Promise.resolve({ events: [...events], next_cursor: null }) }), canControl);
    await flush();
    expect(els.panel.querySelector<HTMLButtonElement>(".alarm-events-ack-all")?.hidden).toBe(true);
  });

  it("confirms the newest loaded boundary and discards stale pages while preserving newer alerts", async () => {
    const fired = record({ id: "evt-a", fire_at: 1_800_000_000 });
    const newest = record({ id: "evt-b", state: "pending", occurred_at: fired.occurred_at + 1 });
    const later = record({ ...newest, state: "fired", fire_at: newest.occurred_at + 30 });
    const acked = record({ ...fired, acked_by: "owner", acked_at: 1_800_000_100 });
    const confirm = vi.fn().mockReturnValueOnce(false);
    const pending = deferred<Response>();
    const request = vi.fn<(_url: URL, _init?: RequestInit) => Promise<Response>>(() => pending.promise);
    vi.stubGlobal("fetch", request);
    const firstPage = { events: [newest, fired], next_cursor: "older" };
    const staleHistory = deferred<AlarmEventsPage>();
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>()
      .mockResolvedValueOnce(firstPage)
      .mockResolvedValueOnce({ events: [], next_cursor: null })
      .mockImplementation((_limit, cursor) => cursor === "older" ? staleHistory.promise : Promise.resolve(firstPage));
    const fetchStatus = vi.fn<AlarmApi["fetchStatus"]>()
      .mockResolvedValueOnce(status({ last_event: newest })).mockResolvedValue(status({ last_event: later }));
    const els = harness();
    const handle = mounted(els, api({ confirm, ackAllEvents: ackAllAlarmEvents, fetchEvents, fetchStatus }));
    await flush();
    const button = els.panel.querySelector<HTMLButtonElement>(".alarm-events-ack-all");
    expect(button?.hidden).toBe(false);
    expect(button?.textContent).toBe("Acknowledge all");
    const loadMore = [...els.panel.querySelectorAll("button")].find((item) => item.textContent === "Load more");
    loadMore?.click();
    expect(fetchEvents).toHaveBeenLastCalledWith(20, "older");
    confirm.mockImplementationOnce(() => {
      fire(handle, later);
      return true;
    });
    button?.click();
    expect(confirm).toHaveBeenLastCalledWith("Acknowledge all fired alarms up to the latest event shown?");
    expect(request).not.toHaveBeenCalled();

    button?.click();
    expect(button?.disabled).toBe(true);
    button?.click();
    expect(request).toHaveBeenCalledTimes(1);
    const sent = request.mock.calls[0];
    expect(sent?.[0].pathname).toMatch(/\/alarm\/events\/ack-all$/);
    expect(sent?.[1]).toMatchObject({ method: "POST", body: JSON.stringify({ through: fired.id }) });
    expect(new Headers(sent?.[1]?.headers).get("X-Hestia-Contract-Version")).toBe("0.103.0");
    await flush();
    const statusReads = fetchStatus.mock.calls.length;
    const historyReads = fetchEvents.mock.calls.length;
    fetchEvents.mockResolvedValue({ events: [later, acked], next_cursor: null });
    pending.resolve(Response.json({ ok: true, acknowledged: 1 }));
    await flush();
    staleHistory.resolve({ events: [record({ id: "evt-older", occurred_at: fired.occurred_at - 1 })], next_cursor: null });
    await flush();
    expect(button?.disabled).toBe(false);
    expect(fetchStatus.mock.calls.length).toBeGreaterThan(statusReads);
    expect(fetchEvents.mock.calls.length).toBeGreaterThan(historyReads);
    expect(els.panel.querySelector('[data-id="evt-a"] .alarm-event-acked')?.textContent).toContain("owner");
    expect(els.panel.querySelector('[data-id="evt-b"] .alarm-event-ack')).not.toBeNull();
    expect(els.panel.querySelector('[data-id="evt-older"]')).toBeNull();
    expect(els.banner.hidden).toBe(false);
    expect(els.banner.querySelector("time")?.dateTime).toBe(new Date(later.occurred_at * 1000).toISOString());
  });

  it.each([
    { name: "empty history", events: [] },
    { name: "acknowledged first page", events: [
      record({ id: "evt-newer", occurred_at: 1_800_000_100, acked_by: "owner", acked_at: 1_800_000_101 }),
    ] },
  ])("offers bulk acknowledgement for a banner fire with $name", async ({ events }) => {
    const els = harness();
    const ackAllEvents = vi.fn<AlarmApi["ackAllEvents"]>().mockResolvedValue(null);
    const handle = mounted(els, api({
      confirm: () => true, ackAllEvents,
      fetchEvents: () => Promise.resolve({ events, next_cursor: null }),
    }));
    await flush();
    const button = els.panel.querySelector<HTMLButtonElement>(".alarm-events-ack-all");
    expect(button?.hidden).toBe(true);
    fire(handle);
    expect(button?.hidden).toBe(false);
    button?.click();
    expect(ackAllEvents).toHaveBeenCalledWith(events[0]?.id ?? "evt-1");
  });

  it.each([true, false])("keeps an older alert pending its reload when its later fire time is known=%s", async (known) => {
    const boundary = record({ id: "boundary", fire_at: 1_800_000_010 });
    const older = record({
      id: "older", occurred_at: 1_799_999_990, ...(known ? { fire_at: 1_800_000_020 } : {}),
    });
    const els = harness();
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>()
      .mockResolvedValueOnce({ events: [boundary, older], next_cursor: null });
    const reload = deferred<AlarmEventsPage>();
    fetchEvents.mockReturnValue(reload.promise);
    const ackAllEvents = vi.fn<AlarmApi["ackAllEvents"]>().mockResolvedValue({ ok: true, acknowledged: known ? 1 : 2 });
    mounted(els, api({ confirm: () => true, ackAllEvents, fetchEvents }));
    await flush();
    els.panel.querySelector<HTMLButtonElement>(".alarm-events-ack-all")?.click();
    await flush();
    expect(ackAllEvents).toHaveBeenCalledWith(boundary.id);
    expect(els.banner.hidden).toBe(false);
    expect(els.banner.querySelector("time")?.dateTime).toBe(new Date(older.occurred_at * 1000).toISOString());
    const acked = { acked_by: "owner", acked_at: 1_800_000_100 };
    reload.resolve({
      events: [{ ...boundary, ...acked }, known ? older : { ...older, ...acked }],
      next_cursor: null,
    });
    await flush();
    expect(els.banner.hidden).toBe(!known);
  });

  it("restores paging and ignores a late single acknowledgement for a row outside the new page", async () => {
    const newest = record({ id: "newest" });
    const older = record({ id: "older", occurred_at: newest.occurred_at - 1 });
    const acked = { acked_by: "owner", acked_at: 1_800_000_100 };
    const single = deferred<Awaited<ReturnType<AlarmApi["ackEvent"]>>>();
    const bulk = deferred<Awaited<ReturnType<AlarmApi["ackAllEvents"]>>>();
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>()
      .mockResolvedValueOnce({ events: [newest, older], next_cursor: null })
      .mockImplementation((_limit, cursor) => Promise.resolve(cursor === "older-page"
        ? { events: [{ ...older, ...acked }], next_cursor: null }
        : { events: [{ ...newest, ...acked }], next_cursor: "older-page" }));
    const els = harness();
    mounted(els, api({ confirm: () => true, fetchEvents, ackEvent: () => single.promise, ackAllEvents: () => bulk.promise }));
    await flush();
    els.panel.querySelector<HTMLButtonElement>('[data-id="older"] button')?.click();
    els.panel.querySelector<HTMLButtonElement>(".alarm-events-ack-all")?.click();
    bulk.resolve({ ok: true, acknowledged: 2 });
    await flush();
    single.resolve({ ok: true, event: { ...older, ...acked } });
    await flush();
    expect(els.panel.querySelector('[data-id="older"]')).toBeNull();
    const more = [...els.panel.querySelectorAll("button")].find((item) => item.textContent === "Load more");
    expect(more?.hidden).toBe(false);
    more?.click();
    await flush();
    expect(fetchEvents).toHaveBeenLastCalledWith(20, "older-page");
    expect(els.panel.querySelector('[data-id="older"] .alarm-event-acked')).not.toBeNull();
  });

  it("keeps visible history on a failed bulk reload and shows empty only after an empty response", async () => {
    const els = harness();
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>()
      .mockResolvedValueOnce({ events: [record()], next_cursor: null }).mockResolvedValue(null);
    const handle = mounted(els, api({
      confirm: () => true, fetchEvents,
      ackAllEvents: () => Promise.resolve({ ok: true, acknowledged: 1 }),
    }));
    await flush();
    els.panel.querySelector<HTMLButtonElement>(".alarm-events-ack-all")?.click();
    await flush();
    expect(els.panel.textContent).toContain("Couldn’t load alarm events");
    expect(els.panel.querySelector(".alarm-event")).not.toBeNull();
    const empty = els.panel.querySelector<HTMLElement>(".alarm-events-empty");
    expect(empty?.hidden).toBe(true);
    fetchEvents.mockResolvedValue({ events: [], next_cursor: null });
    await handle.refresh();
    expect(els.panel.querySelector(".alarm-event")).toBeNull();
    expect(empty?.hidden).toBe(false);
  });

  it("finds and shows an older unacknowledged fire on a later page after Acknowledge all", async () => {
    const boundary = record({ id: "boundary", occurred_at: 1_800_000_010, fire_at: 1_800_000_010 });
    const olderPending = record({ id: "older", occurred_at: 1_799_999_990, state: "pending" });
    const olderFired = record({ id: "older", occurred_at: 1_799_999_990, state: "fired", fire_at: 1_800_000_020 });
    const boundaryAcked = record({ ...boundary, acked_by: "owner", acked_at: 1_800_000_100 });
    let acked = false;
    const fetchStatus = vi.fn<AlarmApi["fetchStatus"]>(() => Promise.resolve(status({
      mode: "armed", effective_armed: true, last_event: acked ? boundaryAcked : boundary,
    })));
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>((_limit, cursor) => Promise.resolve(
      cursor === "page-2"
        ? { events: [acked ? olderFired : olderPending], next_cursor: null }
        : { events: [acked ? boundaryAcked : boundary], next_cursor: "page-2" },
    ));
    const ackAllEvents = vi.fn<AlarmApi["ackAllEvents"]>(() => {
      acked = true;
      return Promise.resolve({ ok: true, acknowledged: 1 });
    });
    const ackEvent = vi.fn<AlarmApi["ackEvent"]>().mockResolvedValue({
      ok: true, event: { ...olderFired, acked_by: "owner", acked_at: 1_800_000_120 },
    });
    const els = harness();
    mounted(els, api({ confirm: () => true, fetchStatus, fetchEvents, ackAllEvents, ackEvent }));
    await flush();
    expect(els.banner.querySelector("time")?.dateTime).toBe(new Date(boundary.occurred_at * 1000).toISOString());

    fetchEvents.mockClear();
    els.panel.querySelector<HTMLButtonElement>(".alarm-events-ack-all")?.click();
    await flush();
    expect(ackAllEvents).toHaveBeenCalledWith(boundary.id);
    expect(fetchEvents.mock.calls).toEqual([[20], [20, "page-2"]]);
    expect(els.banner.hidden).toBe(false);
    expect(els.banner.classList.contains("fired")).toBe(true);
    expect(els.banner.querySelector("time")?.dateTime).toBe(new Date(olderFired.occurred_at * 1000).toISOString());
    expect(els.panel.querySelector<HTMLButtonElement>(".alarm-events-ack-all")?.hidden).toBe(false);
    els.banner.querySelector<HTMLButtonElement>(".alarm-banner-ack")?.click();
    await flush();
    expect(ackEvent).toHaveBeenCalledWith(olderFired.id);
  });

  it("recovers on the next poll when the status read after Acknowledge all stalls", async () => {
    vi.useFakeTimers();
    const boundary = record({ fire_at: 1_800_000_010 });
    const acked = { ...boundary, acked_by: "owner", acked_at: 1_800_000_100 };
    const older = record({ id: "older", occurred_at: boundary.occurred_at - 1, fire_at: 1_800_000_020 });
    const stalled = deferred<AlarmStatus>();
    const fetchStatus = vi.fn<AlarmApi["fetchStatus"]>()
      .mockResolvedValueOnce(status({ last_event: boundary }))
      .mockReturnValueOnce(stalled.promise)
      .mockResolvedValue(status({ last_event: acked }));
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>()
      .mockResolvedValueOnce({ events: [boundary], next_cursor: null })
      .mockImplementation((_limit, cursor) => Promise.resolve(cursor === "page-2"
        ? { events: [older], next_cursor: null }
        : { events: [acked], next_cursor: "page-2" }));
    const els = harness();
    mounted(els, api({ confirm: () => true, fetchStatus, fetchEvents }));
    await flush();
    fetchEvents.mockClear();
    els.panel.querySelector<HTMLButtonElement>(".alarm-events-ack-all")?.click();
    await flush();
    expect(fetchStatus).toHaveBeenCalledTimes(2);
    expect(els.banner.hidden).toBe(true);

    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS);
    expect(fetchEvents.mock.calls).toEqual([[20], [20, "page-2"]]);
    expect(els.banner.querySelector("time")?.dateTime).toBe(new Date(older.occurred_at * 1000).toISOString());

    stalled.resolve(status({ mode: "disarmed" }));
    await flush();
    expect(fetchEvents).toHaveBeenCalledTimes(2);
    expect(els.banner.hidden).toBe(false);
  });

  it("does not supersede an Acknowledge all reload when a pre-write refresh returns late", async () => {
    const boundary = record();
    const stale = deferred<AlarmStatus>();
    const reload = deferred<AlarmEventsPage>();
    const fetchStatus = vi.fn<AlarmApi["fetchStatus"]>().mockResolvedValue(status());
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>()
      .mockResolvedValueOnce({ events: [boundary], next_cursor: null })
      .mockReturnValueOnce(reload.promise)
      .mockResolvedValue({ events: [], next_cursor: null });
    const els = harness();
    const handle = mounted(els, api({ confirm: () => true, fetchStatus, fetchEvents }));
    await flush();
    fetchStatus.mockReturnValueOnce(stale.promise);
    const refresh = handle.refresh();
    els.panel.querySelector<HTMLButtonElement>(".alarm-events-ack-all")?.click();
    await flush();
    expect(fetchEvents).toHaveBeenCalledTimes(2);

    stale.resolve(status({ mode: "disarmed" }));
    await refresh;
    reload.resolve({ events: [{ ...boundary, acked_at: 1_800_000_100 }], next_cursor: null });
    await flush();
    expect(fetchEvents).toHaveBeenCalledTimes(2);
    expect(els.panel.querySelector(".alarm-event-acked")).not.toBeNull();
  });

  it("ignores Load more from the old cursor when Acknowledge all replaces history", async () => {
    const boundary = record();
    const second = record({ id: "second", occurred_at: boundary.occurred_at - 1, state: "cancelled" });
    const third = record({ id: "third", occurred_at: boundary.occurred_at - 2, state: "cancelled" });
    const pageThree = { events: [third], next_cursor: null };
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>()
      .mockResolvedValueOnce({ events: [boundary], next_cursor: "page-2" })
      .mockImplementation((_limit, cursor) => Promise.resolve(cursor === "page-2"
        ? { events: [second], next_cursor: "page-3" } : pageThree));
    const els = harness();
    mounted(els, api({ confirm: () => true, fetchEvents }));
    await flush();
    const more = [...els.panel.querySelectorAll("button")].find((item) => item.textContent === "Load more");
    more?.click();
    await flush();
    expect(els.panel.querySelector('[data-id="second"]')).not.toBeNull();

    const reload = deferred<AlarmEventsPage>();
    const append = deferred<AlarmEventsPage>();
    fetchEvents.mockReturnValueOnce(reload.promise).mockReturnValueOnce(append.promise);
    els.panel.querySelector<HTMLButtonElement>(".alarm-events-ack-all")?.click();
    await flush();
    expect(fetchEvents).toHaveBeenLastCalledWith(20);
    more?.click();
    expect(fetchEvents).toHaveBeenLastCalledWith(20, "page-3");
    reload.resolve({ events: [{ ...boundary, acked_at: 1_800_000_100 }], next_cursor: "page-2" });
    await flush();
    expect(els.panel.querySelector('[data-id="second"]')).toBeNull();

    append.resolve(pageThree);
    await flush();
    expect(els.panel.querySelector('[data-id="third"]')).toBeNull();
    expect(more?.hidden).toBe(false);
    more?.click();
    await flush();
    expect(fetchEvents).toHaveBeenLastCalledWith(20, "page-2");
    expect(els.panel.querySelector('[data-id="second"]')).not.toBeNull();
  });

  it("keeps Load more available and retries recovery when the reload after Acknowledge all fails", async () => {
    vi.useFakeTimers();
    const boundary = record({ id: "boundary", occurred_at: 1_800_000_010, fire_at: 1_800_000_010 });
    const olderPending = record({ id: "older", occurred_at: 1_799_999_990, state: "pending" });
    const olderFired = record({ id: "older", occurred_at: 1_799_999_990, state: "fired", fire_at: 1_800_000_020 });
    const boundaryAcked = record({ ...boundary, acked_by: "owner", acked_at: 1_800_000_100 });
    let phase: "initial" | "failing" | "recovered" = "initial";
    const fetchStatus = vi.fn<AlarmApi["fetchStatus"]>(() => Promise.resolve(status({
      mode: "armed", effective_armed: true, last_event: phase === "initial" ? boundary : boundaryAcked,
    })));
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>((_limit, cursor) => {
      if (phase === "failing") return Promise.resolve(null);
      if (phase === "initial") {
        return Promise.resolve(cursor === "page-2"
          ? { events: [olderPending], next_cursor: null }
          : { events: [boundary], next_cursor: "page-2" });
      }
      return Promise.resolve(cursor === "page-2"
        ? { events: [olderFired], next_cursor: null }
        : { events: [boundaryAcked], next_cursor: "page-2" });
    });
    const ackAllEvents = vi.fn<AlarmApi["ackAllEvents"]>(() => {
      phase = "failing";
      return Promise.resolve({ ok: true, acknowledged: 1 });
    });
    const els = harness();
    mounted(els, api({ confirm: () => true, fetchStatus, fetchEvents, ackAllEvents }));
    await flush();
    const more = [...els.panel.querySelectorAll("button")].find((item) => item.textContent === "Load more");
    expect(more?.hidden).toBe(false);

    fetchEvents.mockClear();
    els.panel.querySelector<HTMLButtonElement>(".alarm-events-ack-all")?.click();
    await flush();
    expect(els.panel.textContent).toContain("Couldn’t load alarm events");
    expect(more?.hidden).toBe(false);
    more?.click();
    await flush();
    expect(fetchEvents).toHaveBeenLastCalledWith(20, "page-2");

    phase = "recovered";
    fetchEvents.mockClear();
    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS);
    expect(fetchEvents.mock.calls).toEqual([[20], [20, "page-2"]]);
    expect(els.panel.querySelector('[data-id="boundary"] .alarm-event-acked')?.textContent).toContain("owner");
    expect(els.banner.hidden).toBe(false);
    expect(els.banner.querySelector("time")?.dateTime).toBe(new Date(olderFired.occurred_at * 1000).toISOString());
    expect(more?.hidden).toBe(false);
  });

  it.each([
    [".alarm-event-ack", "1", "Too many requests. Try again in 1 second."],
    [".alarm-events-ack-all", "12", "Too many requests. Try again in 12 seconds."],
    [".alarm-event-ack", null, "Too many requests. Try again in a minute."],
    [".alarm-events-ack-all", null, "Too many requests. Try again in a minute."],
  ] as const)("shows rate-limit feedback for %s with Retry-After %s", async (selector, retry, message) => {
    vi.stubGlobal("fetch", () => Promise.resolve(new Response(null, {
      status: 429, headers: retry === null ? {} : { "Retry-After": retry },
    })));
    const els = harness();
    mounted(els, api({
      confirm: () => true,
      fetchEvents: () => Promise.resolve({ events: [record()], next_cursor: null }),
      fetchStatus: () => Promise.resolve(status({ last_event: record() })),
      ackEvent: ackAlarmEvent, ackAllEvents: ackAllAlarmEvents,
    }));
    await flush();
    els.panel.querySelector<HTMLButtonElement>(selector)?.click();
    await flush();
    expect(els.panel.querySelector('.status[role="status"].err')?.textContent).toBe(message);
    if (selector === ".alarm-event-ack") expect(els.banner.textContent).toContain(message);
  });

  it("reports a failed bulk acknowledgement and leaves it available to retry", async () => {
    vi.stubGlobal("fetch", () => Promise.resolve(new Response(null, { status: 503 })));
    const els = harness();
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>().mockResolvedValue({ events: [record()], next_cursor: null });
    mounted(els, api({ confirm: () => true, fetchEvents, ackAllEvents: ackAllAlarmEvents }));
    await flush();
    const button = els.panel.querySelector<HTMLButtonElement>(".alarm-events-ack-all");
    button?.click();
    await flush();
    expect(els.panel.textContent).toContain("Couldn’t acknowledge — try again");
    expect(button?.disabled).toBe(false);
    expect(button?.hidden).toBe(false);
    expect(fetchEvents).toHaveBeenCalledTimes(1);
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

  it("announces localized mode, settings, history, and history Ack errors in polite status regions", async () => {
    const els = harness();
    mounted(els, api({
      fetchStatus: () => Promise.resolve(status({ last_event: record() })),
      setMode: () => Promise.resolve(null),
      saveSettings: () => Promise.resolve(null),
      ackEvent: () => Promise.resolve(null),
      fetchEvents: vi.fn()
        .mockResolvedValueOnce({ events: [record()], next_cursor: "c1" })
        .mockResolvedValue(null),
    }), true);
    await flush();
    const feedback = [
      ...els.home.querySelectorAll(".status"),
      ...els.panel.querySelectorAll(".status"),
    ];
    expect(feedback).toHaveLength(4);
    for (const region of feedback) {
      expect.soft(region.getAttribute("role")).toBe("status");
      expect.soft(region.getAttribute("aria-live")).toBe("polite");
    }
    [...els.home.querySelectorAll("button")].find((btn) => btn.dataset.mode === "armed")?.click();
    els.panel.querySelector("form")?.requestSubmit();
    els.panel.querySelector<HTMLButtonElement>(".alarm-event-ack")?.click();
    await flush();
    expect(els.home.textContent).toContain("Couldn’t change alarm mode — try again");
    expect(els.panel.querySelector("form .status")?.textContent).toContain("Couldn’t save — try again");
    expect(els.panel.textContent).toContain("Couldn’t acknowledge — try again");
    els.banner.querySelector("button")?.click();
    await flush();
    expect(els.banner.textContent).toContain("Couldn’t acknowledge — try again");
    els.panel.querySelectorAll("button").forEach((btn) => {
      if (btn.textContent === "Load more") btn.click();
    });
    await flush();
    expect(els.panel.textContent).toContain("Couldn’t load alarm events — try again");
  });

  it("locks editing until the first settings snapshot has populated the sensors", async () => {
    const first = deferred<AlarmSettings>();
    const saveSettings = vi.fn(api().saveSettings);
    const els = harness();
    mounted(els, api({ fetchSettings: () => first.promise, saveSettings }));
    await flush();
    const fields = [...els.panel.querySelectorAll<HTMLInputElement>("form input")];
    const delay = fields[0];
    if (delay === undefined) throw new Error("Missing alarm settings inputs");
    const wasLocked = fields.every((input) => input.disabled);
    delay.value = "45";
    delay.dispatchEvent(new Event("input", { bubbles: true }));
    first.resolve(settings());
    await flush();
    expect(fields.every((input) => !input.disabled)).toBe(true);
    expect(delay.value).toBe("30");
    els.panel.querySelector("form")?.requestSubmit();
    await flush();
    expect(saveSettings).toHaveBeenCalledWith(expect.objectContaining({
      enabled_sensors: [{ node: 11, kind: "door" }],
    }));
    expect(wasLocked).toBe(true);
  });

  it("keeps a fired alert above newer pending activity until that fire is acknowledged", async () => {
    const pending = record({ id: "evt-2", node: 16, kind: "motion", state: "pending", occurred_at: 1_800_000_001 });
    const fetchStatus = vi.fn().mockResolvedValue(status({ last_event: pending }));
    const ackEvent = vi.fn(api().ackEvent);
    const els = harness();
    const handle = mounted(els, api({ fetchStatus, ackEvent }));
    await flush();
    fire(handle);
    await flush();
    expect(els.banner.classList.contains("fired")).toBe(true);
    els.banner.querySelector<HTMLButtonElement>(".alarm-banner-ack")?.click();
    await flush();
    expect(ackEvent).toHaveBeenCalledWith("evt-1");
    expect(els.banner.classList.contains("pending")).toBe(true);
  });

  it("polls for remote acks of active fires even when status shows a newer pending event", async () => {
    vi.useFakeTimers();
    const fired = record();
    const pending = record({ id: "evt-2", node: 16, kind: "motion", state: "pending", occurred_at: 1_800_000_001 });
    const fetchStatus = vi.fn().mockResolvedValue(status({ mode: "armed", effective_armed: true }));
    const fetchEvents = vi.fn().mockResolvedValue({ events: [], next_cursor: null });
    const els = harness();
    const handle = mounted(els, api({ fetchStatus, fetchEvents }));
    await flush();
    fetchEvents.mockResolvedValue({ events: [fired], next_cursor: null });
    fire(handle, fired);
    await flush();
    expect(els.banner.classList.contains("fired")).toBe(true);
    const rowAck = els.panel.querySelector<HTMLButtonElement>(".alarm-event-ack");
    rowAck?.focus();
    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS);
    expect.soft(fetchEvents).toHaveBeenCalledTimes(3);
    expect(document.activeElement).toBe(rowAck);

    fetchStatus.mockResolvedValue(status({ mode: "armed", effective_armed: true, last_event: pending }));
    fetchEvents.mockResolvedValue({
      events: [pending, record({ acked_by: "partner", acked_at: 1_800_000_002 })],
      next_cursor: null,
    });
    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS);
    expect.soft(els.banner.classList.contains("pending")).toBe(true);
    expect.soft(els.banner.querySelector(".alarm-banner-ack")).toBeNull();
    expect.soft(els.panel.querySelector('[data-id="evt-1"] .alarm-event-ack')).toBeNull();
    expect.soft(els.panel.querySelector('[data-id="evt-1"] .alarm-event-acked')?.textContent ?? "").toContain("partner");
    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS);
    expect(fetchEvents).toHaveBeenCalledTimes(4);
  });

  it("finds remote acks for fires older than the first history page", async () => {
    vi.useFakeTimers();
    const pending = record({ id: "evt-2", state: "pending", occurred_at: 1_800_000_001 });
    const fetchStatus = vi.fn().mockResolvedValue(status({ last_event: pending }));
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>()
      .mockResolvedValueOnce({ events: [], next_cursor: null })
      .mockResolvedValueOnce({ events: [record()], next_cursor: null })
      .mockResolvedValueOnce({ events: [pending], next_cursor: "older" })
      .mockResolvedValueOnce({
        events: [record({ acked_by: "partner", acked_at: 1_800_000_002 })],
        next_cursor: null,
      });
    const els = harness();
    const handle = mounted(els, api({ fetchStatus, fetchEvents }));
    await flush();
    fire(handle);
    await flush();
    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS);
    expect(fetchEvents).toHaveBeenCalledWith(20, "older");
    expect(els.banner.classList.contains("pending")).toBe(true);
    expect(els.panel.querySelector(".alarm-event-ack")).toBeNull();
  });

  it("bounds remote-ack paging to the displayed fire and a per-poll page cap", async () => {
    vi.useFakeTimers();
    const old = record({ id: "evt-old", occurred_at: 1_700_000_000 });
    const newest = record({ id: "evt-new", occurred_at: 1_800_000_100 });
    const ackedNewest = record({ id: "evt-new", occurred_at: 1_800_000_100, acked_by: "partner",
      acked_at: 1_800_000_200 });
    const fetchStatus = vi.fn().mockResolvedValue(status({ mode: "armed", effective_armed: true }));
    const history = (first: AlarmEventRecord) => (_limit?: number, cursor?: string): Promise<AlarmEventsPage> => {
      const n = cursor === undefined ? 0 : Number(cursor.slice(1));
      const event = n === 0 ? first
        : n < 10 ? record({ id: `evt-p${String(n)}`, state: "pending", occurred_at: 1_800_000_050 - n })
          : old;
      return Promise.resolve({ events: [event], next_cursor: n < 10 ? `c${String(n + 1)}` : null });
    };
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>(history(newest))
      .mockResolvedValueOnce({ events: [], next_cursor: null });
    const els = harness();
    const handle = mounted(els, api({ fetchStatus, fetchEvents }));
    await flush();
    fire(handle, old);
    fire(handle, newest);
    await flush();
    fetchEvents.mockClear();
    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS);
    expect(fetchEvents).toHaveBeenCalledTimes(1);

    fetchEvents.mockImplementation(history(ackedNewest));
    fetchEvents.mockClear();
    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS);
    expect(fetchEvents).toHaveBeenCalledTimes(3);
    expect(els.banner.classList.contains("fired")).toBe(true);
  });

  it("resumes a capped remote-ack scan on the next poll and clears a fire acked deep in history", async () => {
    vi.useFakeTimers();
    const fired = record({ id: "evt-deep", occurred_at: 1_700_000_000 });
    const pending = record({ id: "evt-2", state: "pending", occurred_at: 1_800_000_001 });
    const fetchStatus = vi.fn().mockResolvedValue(status({ mode: "armed", effective_armed: true }));
    const history = (deep: AlarmEventRecord) => (_limit?: number, cursor?: string): Promise<AlarmEventsPage> => {
      const n = cursor === undefined ? 0 : Number(cursor.slice(1));
      const event = n < 4 ? record({ id: `evt-p${String(n)}`, state: "pending", occurred_at: 1_800_000_000 - n })
        : deep;
      return Promise.resolve({ events: [event], next_cursor: n < 4 ? `c${String(n + 1)}` : null });
    };
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>(history(fired))
      .mockResolvedValueOnce({ events: [], next_cursor: null });
    const els = harness();
    const handle = mounted(els, api({ fetchStatus, fetchEvents }));
    await flush();
    fire(handle, fired);
    await flush();
    fetchStatus.mockResolvedValue(status({ mode: "armed", effective_armed: true, last_event: pending }));
    fetchEvents.mockImplementation(history(record({ id: "evt-deep", occurred_at: 1_700_000_000,
      acked_by: "partner", acked_at: 1_800_000_002 })));
    fetchEvents.mockClear();
    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS);
    expect(fetchEvents.mock.calls.map(([, cursor]) => cursor)).toEqual([undefined, "c1", "c2"]);
    expect(els.banner.classList.contains("fired")).toBe(true);
    fetchEvents.mockClear();
    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS);
    expect(fetchEvents.mock.calls.map(([, cursor]) => cursor)).toEqual(["c3", "c4"]);
    expect(els.banner.classList.contains("pending")).toBe(true);
    expect(els.banner.querySelector(".alarm-banner-ack")).toBeNull();
  });

  it("keeps a confirmed ack through delayed pre-ack status and history responses and a replayed frame", async () => {
    vi.useFakeTimers();
    const beforeAck = deferred<AlarmStatus>();
    const beforeAckHistory = deferred<AlarmEventsPage>();
    const unacked = status({ last_event: record(), effective_armed: true });
    const fetchStatus = vi.fn().mockResolvedValue(unacked);
    const fetchEvents = vi.fn().mockResolvedValue({ events: [record()], next_cursor: null });
    const els = harness();
    const handle = mounted(els, api({ fetchStatus, fetchEvents }));
    await flush();
    fetchEvents.mockReturnValueOnce(beforeAckHistory.promise);
    const pageRefresh = handle.refresh();
    await flush();
    fetchStatus.mockReturnValueOnce(beforeAck.promise);
    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS);
    expect(fetchStatus).toHaveBeenCalledTimes(3);
    els.banner.querySelector<HTMLButtonElement>("button")?.click();
    await flush();
    beforeAck.resolve(unacked);
    beforeAckHistory.resolve({ events: [record()], next_cursor: null });
    await pageRefresh;
    await flush();
    expect.soft(els.banner.hidden).toBe(true);
    expect.soft(els.panel.querySelector(".alarm-event-ack")).toBeNull();
    expect.soft(els.panel.querySelector(".alarm-event-acked")?.textContent).toContain("owner");
    fire(handle);
    expect(els.banner.hidden).toBe(true);
  });

  it("does not restore disarm-cleared events after rearming, but shows a new fire", async () => {
    const armed = status({ mode: "armed", last_event: record() });
    const fetchStatus = vi.fn().mockResolvedValue(armed);
    const els = harness();
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>().mockResolvedValue({ events: [record()], next_cursor: null });
    const handle = mounted(els, api({ fetchStatus, fetchEvents }));
    await flush();
    fetchStatus.mockResolvedValueOnce({ ...armed, mode: "disarmed" });
    els.home.querySelector<HTMLButtonElement>('[data-mode="disarmed"]')?.click();
    await flush();
    expect(els.banner.hidden).toBe(true);
    els.home.querySelector<HTMLButtonElement>('[data-mode="armed"]')?.click();
    await flush();
    handle.onReconnect();
    await flush();
    expect(els.banner.hidden).toBe(true);
    fire(handle);
    expect(els.banner.hidden).toBe(true);
    fire(handle, record({ id: "evt-2", occurred_at: 1_800_000_001 }));
    expect(els.banner.classList.contains("fired")).toBe(true);
  });

  it("sends Disarm while the Arm follow-up GET is stalled and ignores the stale Arm response", async () => {
    const stalled = deferred<AlarmStatus>();
    const afterDisarm = deferred<AlarmStatus>();
    const fetchStatus = vi.fn()
      .mockResolvedValueOnce(status())
      .mockReturnValueOnce(stalled.promise)
      .mockReturnValueOnce(afterDisarm.promise);
    const setMode = vi.fn(api().setMode);
    const els = harness();
    mounted(els, api({ fetchStatus, setMode }));
    await flush();
    els.home.querySelector<HTMLButtonElement>('[data-mode="armed"]')?.click();
    els.home.querySelector<HTMLButtonElement>('[data-mode="disarmed"]')?.click();
    await flush();
    expect(fetchStatus).toHaveBeenCalledTimes(3);
    expect(setMode.mock.calls).toEqual([["armed"], ["disarmed"]]);
    stalled.resolve(status({ mode: "armed", last_event: record() }));
    await flush();
    expect(els.home.querySelector(".alarm-chip")?.textContent).toBe("Disarmed (manual)");
    expect(els.banner.hidden).toBe(true);
    afterDisarm.resolve(status({ mode: "disarmed" }));
  });

  it("polls for pending events within five seconds when Auto starts off effectively unarmed", async () => {
    vi.useFakeTimers();
    const fetchStatus = vi.fn().mockResolvedValue(status());
    const els = harness();
    mounted(els, api({ fetchStatus }));
    await flush();
    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS - 1);
    expect(fetchStatus).toHaveBeenCalledTimes(1);
    fetchStatus.mockResolvedValue(status({
      household: "empty", effective_armed: true, last_event: record({ state: "pending" }),
    }));
    await vi.advanceTimersByTimeAsync(1);
    expect(fetchStatus).toHaveBeenCalledTimes(2);
    expect(els.banner.classList.contains("pending")).toBe(true);
  });

  it("reloads page one and its cursor when a poll supersedes the panel's status read", async () => {
    vi.useFakeTimers();
    const stale = deferred<AlarmStatus>();
    const fetchStatus = vi.fn<AlarmApi["fetchStatus"]>().mockResolvedValue(status());
    const latest = record({ id: "latest", state: "cancelled" });
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>()
      .mockResolvedValueOnce({ events: [], next_cursor: null })
      .mockResolvedValueOnce({ events: [latest], next_cursor: "older" })
      .mockResolvedValue({ events: [], next_cursor: null });
    const els = harness();
    const handle = mounted(els, api({ fetchStatus, fetchEvents }));
    await flush();
    fetchEvents.mockClear();
    fetchStatus.mockReturnValueOnce(stale.promise);
    const refresh = handle.refresh();
    await vi.advanceTimersByTimeAsync(ALARM_POLL_FAST_MS);
    expect(fetchStatus).toHaveBeenCalledTimes(3);
    expect(fetchEvents).not.toHaveBeenCalled();

    stale.resolve(status({ mode: "disarmed" }));
    await refresh;
    expect(fetchEvents.mock.calls).toEqual([[20]]);
    expect(els.home.querySelector(".alarm-chip")?.textContent).toBe("Home");
    expect(els.panel.querySelector('[data-id="latest"]')).not.toBeNull();
    const more = [...els.panel.querySelectorAll("button")].find((item) => item.textContent === "Load more");
    expect(more?.hidden).toBe(false);
    more?.click();
    await flush();
    expect(fetchEvents).toHaveBeenLastCalledWith(20, "older");
  });

  it("refreshes history on reconnect and fired frames while retaining loaded pages", async () => {
    const first = record({ state: "pending" });
    const older = record({ id: "evt-older", occurred_at: first.occurred_at - 10 });
    let latest = [first];
    const fetchEvents = vi.fn<AlarmApi["fetchEvents"]>((_limit, cursor) => Promise.resolve(cursor === "older"
      ? { events: [older], next_cursor: null }
      : { events: latest, next_cursor: "older" }));
    const els = harness();
    const handle = mounted(els, api({ fetchEvents }));
    await flush();
    [...els.panel.querySelectorAll("button")].find((button) => button.textContent === "Load more")?.click();
    await flush();
    latest = [record()];
    handle.onReconnect();
    await flush();
    expect(els.panel.querySelector('[data-id="evt-1"] .alarm-event-state')?.textContent).toBe("Fired");
    latest = [record({ id: "evt-2", occurred_at: first.occurred_at + 1 }), record()];
    fire(handle, record({ id: "evt-2" }));
    await flush();
    expect([...els.panel.querySelectorAll<HTMLElement>(".alarm-event")].map((row) => row.dataset.id))
      .toEqual(["evt-2", "evt-1", "evt-older"]);
  });

  it.each([401, 403] as const)("makes a status %s terminal across refresh entry points", async (code) => {
    vi.useFakeTimers();
    const fetchStatus = vi.fn().mockResolvedValue(status({ last_event: record() }));
    const fetchSettings = vi.fn().mockResolvedValue(null);
    const fetchEvents = vi.fn().mockResolvedValue({ events: [record()], next_cursor: "older" });
    const pendingMode = deferred<AlarmModeResult | null>();
    const setMode = vi.fn(() => pendingMode.promise);
    const els = harness();
    const handle = mounted(els, api({ fetchStatus, fetchSettings, fetchEvents, setMode }));
    await flush();
    const retry = [...els.panel.querySelectorAll("button")].find((button) => button.textContent === "Retry");
    const more = [...els.panel.querySelectorAll("button")].find((button) => button.textContent === "Load more");
    const eventReads = fetchEvents.mock.calls.length;
    const mode = els.home.querySelector<HTMLButtonElement>('[data-mode="armed"]');
    mode?.click();
    mode?.click();
    await flush();
    expect(setMode).toHaveBeenCalledTimes(1);
    fetchStatus.mockRejectedValue(new AlarmAccessError(code));
    await handle.refresh();
    expect(els.banner.hidden && els.home.hidden && els.panel.hidden).toBe(true);
    await handle.refresh();
    handle.onReconnect();
    fire(handle);
    retry?.click();
    more?.click();
    pendingMode.resolve(null);
    await vi.advanceTimersByTimeAsync(ALARM_POLL_SLOW_MS * 2);
    expect(setMode).toHaveBeenCalledTimes(1);
    expect(fetchStatus).toHaveBeenCalledTimes(2);
    expect.soft(fetchSettings).toHaveBeenCalledTimes(1);
    expect.soft(fetchEvents).toHaveBeenCalledTimes(eventReads);
  });

  it.each([
    ["mode", "Couldn’t change alarm mode", (els: ReturnType<typeof harness>) =>
      els.home.querySelector<HTMLButtonElement>('[data-mode="armed"]')?.click()],
    ["ack", "Couldn’t acknowledge", (els: ReturnType<typeof harness>) =>
      els.banner.querySelector<HTMLButtonElement>("button")?.click()],
    ["settings", "Couldn’t save — try again", (els: ReturnType<typeof harness>) =>
      els.panel.querySelector("form")?.requestSubmit()],
  ] as const)("shows real HTTP origin_required errors for %s without losing read access", async (_operation, message, act) => {
    const request = vi.fn().mockImplementation(() =>
      Promise.resolve(Response.json({ ok: false, error: "origin_required" }, { status: 403 })));
    vi.stubGlobal("fetch", request);
    const els = harness();
    mounted(els, api({
      fetchStatus: () => Promise.resolve(status({ last_event: record() })),
      setMode: setAlarmMode, ackEvent: ackAlarmEvent, saveSettings: saveAlarmSettings,
    }));
    await flush();
    act(els);
    await flush();
    expect(request).toHaveBeenCalledTimes(1);
    expect([els.home, els.banner, els.panel].every((node) => !node.hidden)).toBe(true);
    expect(document.body.textContent).toContain(message);
  });

  it("leaves the live alert text and focused Ack untouched across unchanged snapshots", async () => {
    const els = harness();
    const handle = mounted(els, api({ fetchStatus: () => Promise.resolve(status({ last_event: record() })) }));
    await flush();
    const ack = els.banner.querySelector("button");
    ack?.focus();
    const changes = vi.fn();
    const observer = new MutationObserver(changes);
    observer.observe(els.banner, { childList: true, characterData: true, subtree: true });
    try {
      fire(handle);
      await handle.refresh();
      expect(changes).not.toHaveBeenCalled();
      expect(document.activeElement).toBe(ack);
    } finally {
      observer.disconnect();
    }
  });

  it("keeps the saved settings when an older refresh finishes after Save", async () => {
    const stale = deferred<AlarmSettings>();
    const fetchSettings = vi.fn().mockResolvedValueOnce(settings()).mockReturnValueOnce(stale.promise);
    const els = harness();
    const handle = mounted(els, api({ fetchSettings }));
    await flush();
    const refresh = handle.refresh();
    await flush();
    const delay = els.panel.querySelector<HTMLInputElement>("input[type=number]");
    if (delay === null) throw new Error("Missing alarm entry delay input");
    delay.value = "45";
    delay.dispatchEvent(new Event("input", { bubbles: true }));
    els.panel.querySelector("form")?.requestSubmit();
    await flush();
    stale.resolve(settings());
    await refresh;
    expect(delay.value).toBe("45");
    expect(els.panel.textContent).toContain("Saved");
  });

  it("reconciles a fired frame while an older history page is still loading", async () => {
    const pending = record({ state: "pending" });
    const older = deferred<AlarmEventsPage>();
    const fetchEvents = vi.fn()
      .mockResolvedValueOnce({ events: [pending], next_cursor: "older" })
      .mockResolvedValueOnce({ events: [], next_cursor: null })
      .mockResolvedValue({ events: [record()], next_cursor: "older" });
    const els = harness();
    const handle = mounted(els, api({ fetchEvents }));
    await flush();
    fetchEvents.mockReturnValueOnce(older.promise);
    [...els.panel.querySelectorAll("button")].find((button) => button.textContent === "Load more")?.click();
    fire(handle);
    await flush();
    expect(els.panel.querySelector(".alarm-event-state")?.textContent).toBe("Fired");
    older.resolve({
      events: [record({ id: "evt-older", occurred_at: pending.occurred_at - 10 })], next_cursor: null,
    });
    await flush();
    expect(els.panel.querySelectorAll(".alarm-event")).toHaveLength(2);
  });

  it("styles the active alarm mode distinctly in style.css and asks before manual arm or disarm (#750)", async () => {
    const fsModule = "node:fs";
    const { readFileSync } = (await import(/* @vite-ignore */ fsModule)) as {
      readFileSync: (path: string, encoding: "utf8") => string;
    };
    const css = readFileSync("src/style.css", "utf8");
    const styleEl = document.createElement("style");
    styleEl.textContent = `${css.slice(css.indexOf("button {"), css.indexOf("#logo"))}\n`
      + css.slice(css.indexOf(".alarm-mode {"), css.indexOf(".alarm-settings"));
    document.head.append(styleEl);

    let currentMode: AlarmMode = "auto";
    const fetchStatus = vi.fn(() => Promise.resolve(status({ mode: currentMode })));
    const setMode = vi.fn<AlarmApi["setMode"]>((mode: AlarmMode) => {
      currentMode = mode;
      return Promise.resolve({ ok: true, mode, effective_armed: mode === "armed", household: "occupied" });
    });
    const confirm = vi.fn(() => false);
    const els = harness();
    try {
      mounted(els, api({ fetchStatus, setMode, confirm }), true);
      await flush();

      const btn = (mode: AlarmMode): HTMLButtonElement => {
        const found = els.home.querySelector<HTMLButtonElement>(`.alarm-mode-btn[data-mode="${mode}"]`);
        if (found === null) throw new Error(`Missing ${mode} mode button`);
        return found;
      };
      expect(getComputedStyle(btn("auto")).fontWeight).toMatch(/^(?:bold|700)$/);
      expect(getComputedStyle(btn("armed")).fontWeight).not.toMatch(/^(?:bold|700)$/);

      // Declining manual Armed or Disarmed sends no mode write.
      btn("armed").click();
      expect(confirm).toHaveBeenCalledExactlyOnceWith("Arm the alarm?");
      expect(setMode).not.toHaveBeenCalled();

      confirm.mockClear();
      btn("disarmed").click();
      expect(confirm).toHaveBeenCalledExactlyOnceWith("Disarm the alarm?");
      expect(setMode).not.toHaveBeenCalled();

      // Confirming manual Armed updates the active button; returning to Auto applies at once without asking.
      confirm.mockClear().mockReturnValue(true);
      btn("armed").click();
      await flush();
      expect(confirm).toHaveBeenCalledExactlyOnceWith("Arm the alarm?");
      expect(setMode).toHaveBeenLastCalledWith("armed");
      expect(getComputedStyle(btn("armed")).fontWeight).toMatch(/^(?:bold|700)$/);
      expect(getComputedStyle(btn("auto")).fontWeight).not.toMatch(/^(?:bold|700)$/);

      confirm.mockClear();
      btn("auto").click();
      await flush();
      expect(confirm).not.toHaveBeenCalled();
      expect(setMode).toHaveBeenLastCalledWith("auto");

      // Re-clicking Armed while a confirmed Disarmed write is still in flight still asks for confirmation.
      confirm.mockClear().mockReturnValue(true);
      btn("armed").click();
      await flush();
      const pendingDisarm = deferred<AlarmModeResult>();
      setMode.mockImplementationOnce(() => pendingDisarm.promise);
      confirm.mockClear().mockReturnValueOnce(true).mockReturnValueOnce(false);
      btn("disarmed").click();
      btn("armed").click();
      expect(confirm.mock.calls).toEqual([["Disarm the alarm?"], ["Arm the alarm?"]]);
      pendingDisarm.resolve({ ok: true, mode: "disarmed", effective_armed: false, household: "occupied" });
      await flush();
      expect(setMode).toHaveBeenLastCalledWith("disarmed");
    } finally {
      styleEl.remove();
    }
  });
});
