// DEV-ONLY API mock so `npm run dev` renders the whole app without a backend ("frontend-only", per the
// responsive-layout check). Activated by `?mock` on the dev server. This module is imported ONLY from
// the `import.meta.env.DEV` branch in main.ts, so a production `vite build` (DEV === false) dead-eliminates
// that branch and never bundles this file — it can never affect the shipped app.
import type { AlarmEventRecord, Discovery, Rule } from "../api/types";
import { dateKey, shiftDay } from "../calendar-model";
import type { CalendarEvent, CalendarPayload } from "../calendar-model";
import { device, discovery } from "../fixtures";

const rule = (id: string, parts: Pick<Rule, "trigger" | "conditions" | "actions">): Rule =>
  ({ id, enabled: true, modes: ["proxy", "standalone"], debounce: 0, ...parts });

const RULES: Rule[] = [
  rule("lampa-dzien", {
    trigger: { type: "household", state: "occupied" },
    conditions: [{ type: "time_window", start: "07:00", end: "21:00" }],
    actions: [{ op: "switch", node: 6, on: true }],
  }),
  rule("roleta-zachod", {
    trigger: { type: "sun", event: "sunset", offset_min: -15, days: [0, 4] },
    conditions: [],
    actions: [{ op: "cover", node: 8, value: 0 }, { op: "switch", node: 12, endpoint: 2, on: false }],
  }),
  rule("stary-telefon", {
    trigger: { type: "presence", mac: "aa:bb:cc:dd:ee:ff", event: "arrive" },
    conditions: [{ node: 11, field: "door", op: "eq", value: "closed" }],
    actions: [{ op: "thermostat", node: 9, celsius: 21 }],
  }),
];

// Deliberately long, multi-word room + device names (the registry, not i18n) to stress the room cards and
// device rows the way real Polish names do; the locale switch stresses the UI chrome (tabs, mode names…).
const RICH: Discovery = discovery(
  {
    "5": device({ type: "light", confidence: "confirmed", level: 60, room: "Salon z aneksem kuchennym", name: "Lampa sufitowa nad stołem" }),
    "6": device({ type: "light", confidence: "confirmed", switch: true, room: "Salon z aneksem kuchennym", name: "Kinkiet przy kanapie" }),
    "7": device({ type: "plug", confidence: "confirmed", switch: false, room: "Gabinet", name: "Ładowarka do laptopa" }),
    "8": device({ type: "blind", confidence: "confirmed", level: 40, room: "Sypialnia rodziców", name: "Roleta okno południowe" }),
    "9": device({
      type: "thermostat", confidence: "confirmed", setpoint: 21, thermostat_on: true, temperature: 20.5,
      room: "Pokój dziecięcy na poddaszu", name: "Termostat przy grzejniku",
    }),
    "10": device({ type: "motion", confidence: "inferred", motion: false, room: "Przedpokój", name: "Czujnik ruchu" }),
    "11": device({ type: "door", confidence: "confirmed", door: "closed", room: "Wejście główne", name: "Kontaktron drzwi" }),
    "12": device({
      type: "light", confidence: "confirmed", endpoints: { "1": true, "2": false }, endpoint_names: { "1": "Lewy", "2": "Prawy" },
      room: "Łazienka", name: "Oświetlenie dwuobwodowe",
    }),
  },
  {
    globals: {
      crib_temp: 22.6, crib_humidity: 48, crib_temp_ts: "2026-06-22T08:00:00Z", crib_battery_ok: null,
      outdoor_temp: 27.2, outdoor_humidity: 42,
      outdoor_temp_ts: "2026-06-22T08:00:00Z", outdoor_battery_ok: true,
    },
    klima: {
      file: "/ext/infrared/klima.ir",
      power_on: { cool: [18, 20, 22, 24], heat: [20, 22, 24], auto: [22], dry: [20], fan: [22] },
      presets: ["off"],
    },
    klima_state: { power: true, mode: "cool", temp: 21 },
    ir_buttons: [{ label: "TV ⏻", file: "/ext/infrared/tv.ir", button: "Power" }],
  },
);

// Hand-picked rows that exercise every display-time humanizer (actor/action/result localization +
// detail value substitution): a physical 2-gang transition, a per-channel control, a door close, a
// setpoint, a scene, a dimmer level, a login, a plug toggle.
const AUDIT = {
  events: [
    { id: 108, ts: 1717590000, actor: "device", action: "endpoints", target: "12",
      detail: "{'1': True, '2': False}", result: "reported" },
    { id: 107, ts: 1717589400, actor: "mateusz", action: "switch", target: "12",
      detail: '{"endpoint": 1, "node": 12, "on": true}', result: "ok" },
    { id: 106, ts: 1717588800, actor: "device", action: "door", target: "11",
      detail: "closed", result: "reported" },
    { id: 105, ts: 1717588200, actor: "mateusz", action: "thermostat", target: "9",
      detail: '{"node": 9, "celsius": 22}', result: "ok" },
    { id: 104, ts: 1717587600, actor: "automation:wieczorny-scenariusz", action: "scene",
      target: "wieczorny-scenariusz", detail: null, result: "fired" },
    { id: 103, ts: 1717587000, actor: "mateusz", action: "level", target: "8",
      detail: '{"node": 8, "value": 40}', result: "ok" },
    { id: 102, ts: 1717586400, actor: "mateusz", action: "login", target: "dashboard",
      detail: null, result: "ok" },
    { id: 101, ts: 1717585800, actor: "device", action: "switch", target: "7",
      detail: "False", result: "reported" },
  ],
};

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
}

const today = dateKey(new Date());
let calendarEvents: CalendarEvent[] = [{
  id: "demo-family", group_id: "family", revision: 1, deleted: false,
  payload: { summary: "Rodzinny spacer", location: "Park", description: "Czas dla nas.",
    start: { date: today }, end: { date: shiftDay(today, 1) } },
}];

const alarmStatus: {
  mode: "auto" | "armed" | "disarmed";
  mode_set_by: string | null;
  mode_set_at: number;
  effective_armed: boolean;
  household: "occupied" | "empty" | "unknown";
  members: { username: string; presence: "home" | "away" | "unknown" }[];
  last_event: null | {
    id: string; node: number; kind: "door" | "motion"; occurred_at: number;
    state: "pending" | "fired" | "cancelled"; acked_by: string | null; acked_at: number | null;
  };
} = {
  mode: "auto",
  mode_set_by: null as string | null,
  mode_set_at: 0,
  effective_armed: false,
  household: "occupied" as const,
  members: [
    { username: "owner", presence: "home" as const },
    { username: "partner", presence: "away" as const },
  ],
  last_event: null as null | {
    id: string; node: number; kind: "door" | "motion"; occurred_at: number;
    state: "pending" | "fired" | "cancelled"; acked_by: string | null; acked_at: number | null;
  },
};
const alarmSettings = {
  entry_delay_s: 30,
  quiet_hours: { start: "23:00", end: "06:00" },
  presence_stale_s: 86400,
  enabled_sensors: [{ node: 11, kind: "door" as const }, { node: 10, kind: "motion" as const }],
};
const alarmEvents: AlarmEventRecord[] = [
  {
    id: "evt-mock-1", node: 11, kind: "door" as const, occurred_at: 1717588800,
    state: "fired", acked_by: null, acked_at: null, fire_at: 1717588830,
  },
];

const ROUTES: Record<string, () => Response> = {
  whoami: () => jsonResponse({ user: "owner", role: "admin" }),
  "me/capabilities": () => jsonResponse({
    user: "owner",
    actor_tag: "o".repeat(43),
    installation_permissions: [
      "system.manage_users", "alarm.view", "alarm.control",
      "calendar.view", "calendar.edit", "ioc.view", "ioc.control",
    ],
    own_budget: null,
    delegated_receipts: null,
    household_available: false,
  }),
  discovery: () => jsonResponse(RICH),
  calendars: () => jsonResponse({ enabled: true, groups: [{ id: "family" }], events: calendarEvents,
    status: { endpoints: [
      { id: "wife-icloud", group_id: "family", enabled: true, last_success: Date.now() / 1000, last_error: null },
      { id: "my-google", group_id: "family", enabled: true, last_success: Date.now() / 1000, last_error: null },
    ], pending: [] } }),
  settings: () => jsonResponse({ locale: null, temp_scale: null, theme: null }),
  "rooms/icons": () => jsonResponse({ "Salon z aneksem kuchennym": "🛋️", "Łazienka": "🛁" }),
  audit: () => jsonResponse(AUDIT),
  automations: () => jsonResponse({ automations: RULES }),
  rf433: () => jsonResponse({ devices: [] }),
  "db/stats": () => jsonResponse({ file_bytes: 196608, tables: { nodes: 8, automations: 0, users: 3, audit: 8 } }),
  "alarm/status": () => jsonResponse(alarmStatus),
  "alarm/settings": () => jsonResponse(alarmSettings),
  "alarm/events": () => jsonResponse({ events: alarmEvents, next_cursor: null }),
  users: () => jsonResponse({
    users: [
      { username: "mateusz", role: "admin", disabled: false },
      { username: "anna", role: "operator", disabled: false },
      { username: "gosc", role: "viewer", disabled: true },
    ],
  }),
};

/** Patch fetch + EventSource so every `/api/*` call resolves from the fixtures above. */
export function installMock(): void {
  const realFetch = window.fetch.bind(window);
  window.fetch = (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const match = /\/api\/(.+?)\/?(?:\?|$)/.exec(url);
    const key = match?.[1];
    if ((key === "calendars/events" || key === "calendars/events/delete") && typeof init?.body === "string") {
      const body = JSON.parse(init.body) as { group: string; id?: string; revision?: number; payload?: CalendarPayload };
      if (key === "calendars/events/delete") calendarEvents = calendarEvents.filter((item) => item.id !== body.id);
      else if (body.payload !== undefined) {
        const event: CalendarEvent = { id: body.id ?? `demo-${String(Date.now())}`, group_id: body.group,
          revision: (body.revision ?? 0) + 1, deleted: false, payload: body.payload };
        calendarEvents = [...calendarEvents.filter((item) => item.id !== event.id), event];
      }
      return Promise.resolve(jsonResponse({ ok: true }));
    }
    if (key === "alarm/mode" && typeof init?.body === "string") {
      const body = JSON.parse(init.body) as { mode?: "auto" | "armed" | "disarmed" };
      if (body.mode === "auto" || body.mode === "armed" || body.mode === "disarmed") alarmStatus.mode = body.mode;
      return Promise.resolve(jsonResponse({
        ok: true, mode: alarmStatus.mode, effective_armed: alarmStatus.mode === "armed", household: alarmStatus.household,
      }));
    }
    if (key === "alarm/settings" && typeof init?.body === "string") {
      const body = JSON.parse(init.body) as Partial<typeof alarmSettings>;
      if (typeof body.entry_delay_s === "number") alarmSettings.entry_delay_s = body.entry_delay_s;
      if (body.quiet_hours !== undefined) alarmSettings.quiet_hours = body.quiet_hours;
      if (typeof body.presence_stale_s === "number") alarmSettings.presence_stale_s = body.presence_stale_s;
      if (body.enabled_sensors !== undefined) alarmSettings.enabled_sensors = body.enabled_sensors;
      return Promise.resolve(jsonResponse({ ok: true, ...alarmSettings }));
    }
    if (key === "alarm/events/ack" && typeof init?.body === "string") {
      const body = JSON.parse(init.body) as { id?: string };
      const event = alarmEvents.find((item) => item.id === body.id);
      if (event === undefined) return Promise.resolve(new Response(JSON.stringify({ ok: false }), { status: 404 }));
      event.acked_by = "owner";
      event.acked_at = Date.now() / 1000;
      alarmStatus.last_event = event;
      return Promise.resolve(jsonResponse({ ok: true, event }));
    }
    if (key === "alarm/events/ack-all" && typeof init?.body === "string") {
      const body = JSON.parse(init.body) as { through?: string };
      const boundary = alarmEvents.find((event) => event.id === body.through);
      if (boundary === undefined) {
        return Promise.resolve(Response.json({ ok: false, error: "alarm_event_missing" }, { status: 404 }));
      }
      if (boundary.state !== "fired") {
        return Promise.resolve(Response.json({ ok: false, error: "alarm_event_not_fired" }, { status: 409 }));
      }
      const now = Date.now() / 1000;
      let acknowledged = 0;
      for (const event of alarmEvents) {
        if (event.state !== "fired" || event.acked_at !== null
          || event.occurred_at > boundary.occurred_at
          || (event.occurred_at === boundary.occurred_at && event.id > boundary.id)
          || (event.id !== boundary.id && (typeof event.fire_at !== "number"
            || typeof boundary.fire_at !== "number" || event.fire_at > boundary.fire_at))) continue;
        event.acked_by = "owner";
        event.acked_at = now;
        acknowledged += 1;
      }
      alarmStatus.last_event = alarmEvents[0] ?? null;
      return Promise.resolve(jsonResponse({ ok: true, acknowledged }));
    }
    const handler = key !== undefined ? ROUTES[key] : undefined;
    if (handler !== undefined) return Promise.resolve(handler());
    if (key !== undefined && (init?.method ?? "GET") !== "GET") return Promise.resolve(jsonResponse({ ok: true }));
    return realFetch(input, init);
  };
  // Stub EventSource so the live snapshot loads on "open" without a noisy reconnect to a dead /api/events.
  class MockEventSource extends EventTarget {
    constructor() {
      super();
      setTimeout(() => this.dispatchEvent(new Event("open")), 0);
    }
    close(): void {
      /* no-op */
    }
  }
  (window as unknown as { EventSource: typeof EventSource }).EventSource =
    MockEventSource as unknown as typeof EventSource;
}
