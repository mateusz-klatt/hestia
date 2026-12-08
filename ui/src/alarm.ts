import type {
  AlarmAckResult,
  AlarmEventRecord,
  AlarmEventsPage,
  AlarmLiveEvent,
  AlarmMemberPresence,
  AlarmModeResult,
  AlarmSensor,
  AlarmSettings,
  AlarmSettingsRequest,
  AlarmSettingsResult,
  AlarmStatus,
  DeviceInfo,
  LiveEvent,
} from "./api/types";
import { currentLocale, t } from "./i18n";
import type { MessageKey } from "./i18n/locales/en";
import { typeLabel } from "./render/format";


export type AlarmMode = AlarmStatus["mode"];

/** 401/403 from the alarm HTTP surface — the manager session is gone. */
export class AlarmAccessError extends Error {
  readonly status: 401 | 403;
  constructor(status: 401 | 403) {
    super("alarm_access_denied");
    this.name = "AlarmAccessError";
    this.status = status;
  }
}

export const ALARM_POLL_FAST_MS = 5_000;
export const ALARM_POLL_SLOW_MS = 45_000;

export interface AlarmApi {
  fetchStatus: () => Promise<AlarmStatus | null>;
  setMode: (mode: AlarmMode) => Promise<AlarmModeResult | null>;
  fetchSettings: () => Promise<AlarmSettings | null>;
  saveSettings: (body: AlarmSettingsRequest) => Promise<AlarmSettingsResult | null>;
  fetchEvents: (limit?: number, cursor?: string) => Promise<AlarmEventsPage | null>;
  ackEvent: (id: string) => Promise<AlarmAckResult | null>;
}

export interface AlarmEls {
  banner: HTMLElement;
  home: HTMLElement;
  panel: HTMLElement;
}

export interface AlarmHandle {
  handleMessage: (raw: string) => void;
  refresh: () => Promise<void>;
  setDevices: (devices: Record<string, DeviceInfo>) => void;
  onReconnect: () => void;
  dispose: () => void;
}

const EVENT_PAGE = 20;

const MODE_KEYS: Record<AlarmMode, MessageKey> = {
  auto: "alarm.mode.auto",
  armed: "alarm.mode.armed",
  disarmed: "alarm.mode.disarmed",
};

/** Manager-only surface: an alarm grant plus account administration. */
export function canShowAlarmUi(permissions: readonly string[]): boolean {
  return permissions.includes("system.manage_users") && permissions.includes("alarm.view");
}

export function canControlAlarmUi(permissions: readonly string[]): boolean {
  return canShowAlarmUi(permissions) && permissions.includes("alarm.control");
}

export function occupancyChipKey(status: Pick<AlarmStatus, "mode" | "household">): MessageKey {
  if (status.mode === "armed") return "alarm.chip.armed";
  if (status.mode === "disarmed") return "alarm.chip.disarmed";
  if (status.household === "occupied") return "alarm.chip.home";
  if (status.household === "empty") return "alarm.chip.away";
  return "alarm.chip.unknown";
}

export function sensorLabel(node: number, kind: AlarmSensor["kind"], devices: Record<string, DeviceInfo>): string {
  const info = devices[String(node)];
  if (info === undefined) return `${typeLabel(kind)} #${String(node)}`;
  const name = info.name?.trim();
  const label = name !== undefined && name !== "" ? name : `${typeLabel(info.type)} #${String(node)}`;
  const room = info.room?.trim();
  return room !== undefined && room !== "" ? `${label} · ${room}` : label;
}

function memberLine(member: AlarmMemberPresence): string {
  const key: MessageKey = member.presence === "home"
    ? "alarm.member.home"
    : member.presence === "away"
      ? "alarm.member.away"
      : "alarm.member.unknown";
  return t(key, { user: member.username });
}

function formatTs(epochS: number): string {
  return new Date(epochS * 1000).toLocaleString(currentLocale(), {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

function el<K extends keyof HTMLElementTagNameMap>(tag: K, className?: string): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (className !== undefined) node.className = className;
  return node;
}

function discoverySensors(devices: Record<string, DeviceInfo>): AlarmSensor[] {
  const sensors: AlarmSensor[] = [];
  for (const [id, info] of Object.entries(devices)) {
    const node = Number(id);
    if (!Number.isInteger(node)) continue;
    if (info.type === "door") sensors.push({ node, kind: "door" });
    else if (info.type === "motion") sensors.push({ node, kind: "motion" });
  }
  return sensors.sort((a, b) => a.node - b.node);
}

function mergeSensors(enabled: AlarmSensor[], devices: Record<string, DeviceInfo>): AlarmSensor[] {
  const byNode = new Map<number, AlarmSensor>();
  for (const sensor of discoverySensors(devices)) byNode.set(sensor.node, sensor);
  for (const sensor of enabled) {
    if (!byNode.has(sensor.node)) byNode.set(sensor.node, sensor);
  }
  return [...byNode.values()].sort((a, b) => a.node - b.node);
}

function parseLiveAlarm(raw: string): AlarmLiveEvent | null {
  let msg: LiveEvent;
  try {
    msg = JSON.parse(raw) as LiveEvent;
  } catch {
    return null;
  }
  return msg.type === "alarm" ? msg : null;
}

function hhmm(value: string): string {
  return value.length >= 5 ? value.slice(0, 5) : value;
}

function bannerKeyOf(event: Pick<AlarmEventRecord, "id" | "state">): string {
  return `${event.id}:${event.state}`;
}

function pollDelayMs(status: AlarmStatus | null): number {
  if (status === null) return ALARM_POLL_SLOW_MS;
  const pending = status.last_event !== null && status.last_event.state === "pending";
  return status.effective_armed || pending ? ALARM_POLL_FAST_MS : ALARM_POLL_SLOW_MS;
}

export function mountAlarm(els: AlarmEls, api: AlarmApi, canControl: boolean): AlarmHandle {
  let devices: Record<string, DeviceInfo> = {};
  let nextCursor: string | null = null;
  let eventsLoading = false;
  let lastSettings: AlarmSettings | null = null;
  let lastStatus: AlarmStatus | null = null;
  let settingsLoaded = false;
  let settingsDirty = false;
  let disposed = false;
  let statusGen = 0;
  let modeQueue: Promise<void> = Promise.resolve();
  let pollTimer: ReturnType<typeof setTimeout> | null = null;
  let bannerPaintKey: string | null = null;
  let bannerEventId: string | null = null;
  const eventsById = new Map<string, AlarmEventRecord>();
  let eventIds: string[] = [];
  const enabledNodes = new Set<number>();

  els.banner.hidden = true;
  els.home.hidden = false;
  els.panel.hidden = false;

  const chip = el("span", "alarm-chip");
  chip.dataset.state = "unknown";
  const members = el("span", "alarm-members");
  const modeGroup = el("div", "alarm-mode");
  modeGroup.setAttribute("role", "group");
  modeGroup.setAttribute("aria-label", t("alarm.mode.label"));
  const modeBtns = new Map<AlarmMode, HTMLButtonElement>();
  const modeStatus = el("span", "status");
  for (const mode of ["auto", "armed", "disarmed"] as const) {
    const btn = el("button", "alarm-mode-btn");
    btn.type = "button";
    btn.dataset.mode = mode;
    btn.textContent = t(MODE_KEYS[mode]);
    btn.disabled = !canControl;
    btn.addEventListener("click", () => {
      if (!canControl || btn.disabled || isDisposed()) return;
      queueMode(mode);
    });
    modeBtns.set(mode, btn);
    modeGroup.appendChild(btn);
  }
  els.home.replaceChildren(chip, members, modeGroup, modeStatus);

  const panelTitle = el("h2");
  panelTitle.textContent = t("alarm.settings.title");
  const form = el("form", "alarm-settings");
  const delay = el("input");
  delay.type = "number";
  delay.min = "0";
  delay.max = "600";
  delay.step = "1";
  delay.required = true;
  const quietStart = el("input");
  quietStart.type = "time";
  quietStart.required = true;
  const quietEnd = el("input");
  quietEnd.type = "time";
  quietEnd.required = true;
  const stale = el("input");
  stale.type = "number";
  stale.min = "60";
  stale.max = "604800";
  stale.step = "1";
  stale.required = true;
  const sensorBox = el("fieldset", "alarm-sensors");
  const sensorLegend = el("legend");
  sensorLegend.textContent = t("alarm.settings.sensors");
  sensorBox.appendChild(sensorLegend);
  const saveBtn = el("button");
  saveBtn.type = "submit";
  saveBtn.textContent = t("alarm.settings.save");
  saveBtn.disabled = true;
  const retryBtn = el("button");
  retryBtn.type = "button";
  retryBtn.textContent = t("alarm.settings.retry");
  retryBtn.hidden = true;
  const formStatus = el("span", "status");
  const fields: { caption: MessageKey; input: HTMLInputElement }[] = [
    { caption: "alarm.settings.entryDelay", input: delay },
    { caption: "alarm.settings.quietStart", input: quietStart },
    { caption: "alarm.settings.quietEnd", input: quietEnd },
    { caption: "alarm.settings.stale", input: stale },
  ];
  const markDirty = (): void => {
    settingsDirty = true;
  };
  for (const field of fields) {
    const label = el("label", "alarm-field");
    const caption = el("span");
    caption.textContent = t(field.caption);
    field.input.disabled = !canControl;
    field.input.addEventListener("input", markDirty);
    label.append(caption, field.input);
    form.appendChild(label);
  }
  form.append(sensorBox, saveBtn, retryBtn, formStatus);

  const eventsTitle = el("h3");
  eventsTitle.textContent = t("alarm.events.title");
  const eventsList = el("ol", "alarm-events");
  const eventsEmpty = el("p", "alarm-events-empty");
  eventsEmpty.textContent = t("alarm.events.empty");
  eventsEmpty.hidden = true;
  const eventsStatus = el("span", "status");
  const loadMore = el("button");
  loadMore.type = "button";
  loadMore.textContent = t("alarm.events.loadMore");
  loadMore.hidden = true;
  els.panel.replaceChildren(panelTitle, form, eventsTitle, eventsList, eventsEmpty, eventsStatus, loadMore);

  const bannerTitle = el("strong", "alarm-banner-title");
  const bannerSensor = el("span", "alarm-banner-sensor");
  const bannerTime = el("time", "alarm-banner-time");
  bannerTime.dir = "ltr";
  const bannerAck = el("button", "alarm-banner-ack");
  bannerAck.type = "button";
  bannerAck.textContent = t("alarm.banner.ack");
  const bannerError = el("span", "status");
  bannerAck.addEventListener("click", () => {
    if (bannerEventId !== null) void ackId(bannerEventId);
  });

  function isDisposed(): boolean {
    return disposed;
  }

  async function callApi<T>(fn: () => Promise<T | null>): Promise<T | null> {
    try {
      return await fn();
    } catch (err) {
      if (err instanceof AlarmAccessError) revoke();
      return null;
    }
  }

  function revoke(): void {
    if (disposed) return;
    disposed = true;
    if (pollTimer !== null) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
    hideBanner();
    els.home.hidden = true;
    els.panel.hidden = true;
    els.home.replaceChildren();
    els.panel.replaceChildren();
  }

  function armPoll(): void {
    if (isDisposed()) return;
    if (pollTimer !== null) clearTimeout(pollTimer);
    pollTimer = setTimeout(() => {
      pollTimer = null;
      void refreshStatus();
    }, pollDelayMs(lastStatus));
  }

  function paintMode(mode: AlarmMode): void {
    for (const [value, btn] of modeBtns) {
      const active = value === mode;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    }
  }

  function hideBanner(): void {
    els.banner.hidden = true;
    els.banner.replaceChildren();
    els.banner.className = "";
    bannerPaintKey = null;
    bannerEventId = null;
    bannerError.textContent = "";
    bannerError.className = "status";
  }

  function paintBanner(event: Pick<AlarmEventRecord, "id" | "kind" | "node" | "state">, at: number): void {
    if (event.state !== "pending" && event.state !== "fired") {
      hideBanner();
      return;
    }
    const pending = event.state === "pending";
    const key = bannerKeyOf(event);
    bannerTitle.textContent = t(pending ? "alarm.banner.pending" : "alarm.banner.title");
    bannerSensor.textContent = sensorLabel(event.node, event.kind, devices);
    bannerTime.dateTime = new Date(at * 1000).toISOString();
    bannerTime.textContent = formatTs(at);
    bannerEventId = event.id;
    if (key === bannerPaintKey && !els.banner.hidden) return;
    bannerPaintKey = key;
    bannerError.textContent = "";
    bannerError.className = "status";
    els.banner.hidden = false;
    els.banner.className = pending ? "alarm-banner pending" : "alarm-banner fired";
    els.banner.setAttribute("role", "alert");
    const nodes: HTMLElement[] = [bannerTitle, bannerSensor, bannerTime];
    if (!pending && canControl) nodes.push(bannerAck);
    nodes.push(bannerError);
    els.banner.replaceChildren(...nodes);
  }

  function paintChip(status: AlarmStatus): void {
    const key = occupancyChipKey(status);
    chip.textContent = t(key);
    chip.dataset.state = status.mode === "auto" ? status.household : status.mode;
    members.textContent = status.members.map(memberLine).join(" · ");
    paintMode(status.mode);
  }

  function applyStatus(status: AlarmStatus): void {
    paintChip(status);
    if (status.mode === "disarmed") {
      hideBanner();
      return;
    }
    const last = status.last_event;
    if (last !== null && (last.state === "pending" || (last.state === "fired" && last.acked_at === null))) {
      paintBanner(last, last.occurred_at);
    } else {
      hideBanner();
    }
  }

  function renderSensors(settings: AlarmSettings): void {
    enabledNodes.clear();
    for (const sensor of settings.enabled_sensors) enabledNodes.add(sensor.node);
    const sensors = mergeSensors(settings.enabled_sensors, devices);
    const checks = el("div", "alarm-sensor-list");
    if (sensors.length === 0) {
      const empty = el("p");
      empty.textContent = t("alarm.settings.emptySensors");
      sensorBox.replaceChildren(sensorLegend, empty);
      return;
    }
    for (const sensor of sensors) {
      const label = el("label", "alarm-sensor");
      const box = el("input");
      box.type = "checkbox";
      box.checked = enabledNodes.has(sensor.node);
      box.disabled = !canControl;
      box.dataset.node = String(sensor.node);
      box.dataset.kind = sensor.kind;
      box.addEventListener("change", markDirty);
      const caption = el("span");
      caption.textContent = sensorLabel(sensor.node, sensor.kind, devices);
      label.append(box, caption);
      checks.appendChild(label);
    }
    sensorBox.replaceChildren(sensorLegend, checks);
  }

  function eventStateKey(state: AlarmEventRecord["state"]): MessageKey {
    if (state === "pending") return "alarm.events.state.pending";
    if (state === "fired") return "alarm.events.state.fired";
    return "alarm.events.state.cancelled";
  }

  function eventRow(event: AlarmEventRecord): HTMLLIElement {
    const row = el("li", "alarm-event");
    row.dataset.id = event.id;
    const when = el("time", "alarm-event-time");
    when.dateTime = new Date(event.occurred_at * 1000).toISOString();
    when.dir = "ltr";
    when.textContent = formatTs(event.occurred_at);
    const kind = el("span", "alarm-event-kind");
    kind.textContent = t(event.kind === "door" ? "alarm.events.kind.door" : "alarm.events.kind.motion");
    const sensor = el("span", "alarm-event-sensor");
    sensor.textContent = sensorLabel(event.node, event.kind, devices);
    const state = el("span", "alarm-event-state");
    state.textContent = t(eventStateKey(event.state));
    row.append(when, kind, sensor, state);
    if (event.acked_by !== null) {
      const acked = el("span", "alarm-event-acked");
      acked.textContent = t("alarm.events.ackedBy", { user: event.acked_by });
      row.appendChild(acked);
    } else if (event.state === "fired" && canControl) {
      const ack = el("button", "alarm-event-ack");
      ack.type = "button";
      ack.textContent = t("alarm.events.ack");
      ack.addEventListener("click", () => {
        void ackId(event.id);
      });
      row.appendChild(ack);
    }
    return row;
  }

  function paintEventsList(): void {
    eventsList.replaceChildren();
    for (const id of eventIds) {
      const event = eventsById.get(id);
      if (event !== undefined) eventsList.appendChild(eventRow(event));
    }
    const empty = eventIds.length === 0;
    eventsEmpty.hidden = !empty;
    loadMore.hidden = nextCursor === null;
  }

  function applyAckedEvent(event: AlarmEventRecord): void {
    eventsById.set(event.id, event);
    if (!eventIds.includes(event.id)) eventIds = [event.id, ...eventIds];
    const row = eventsList.querySelector(`li[data-id="${event.id}"]`);
    if (row !== null) row.replaceWith(eventRow(event));
    else paintEventsList();
    if (bannerEventId === event.id) hideBanner();
  }

  function reconcileEvents(page: AlarmEventsPage, append: boolean): void {
    if (append) {
      for (const event of page.events) {
        if (!eventsById.has(event.id)) eventIds.push(event.id);
        eventsById.set(event.id, event);
      }
      nextCursor = page.next_cursor;
    } else {
      const incomingIds = new Set(page.events.map((event) => event.id));
      const extra = eventIds.filter((id) => !incomingIds.has(id));
      for (const event of page.events) eventsById.set(event.id, event);
      eventIds = [...page.events.map((event) => event.id), ...extra];
      if (extra.length === 0) nextCursor = page.next_cursor;
    }
    paintEventsList();
  }

  async function ackId(id: string): Promise<void> {
    const result = await callApi(() => api.ackEvent(id));
    if (isDisposed()) return;
    if (result === null) {
      bannerError.textContent = t("alarm.events.ackError");
      bannerError.className = "status err";
      eventsStatus.textContent = t("alarm.events.ackError");
      eventsStatus.className = "status err";
      return;
    }
    bannerError.textContent = "";
    eventsStatus.textContent = "";
    applyAckedEvent(result.event);
  }

  async function refreshStatus(): Promise<void> {
    if (isDisposed()) return;
    const gen = ++statusGen;
    const status = await callApi(() => api.fetchStatus());
    if (isDisposed() || gen !== statusGen) return;
    if (status === null) {
      chip.textContent = t("alarm.loadError");
      chip.dataset.state = "error";
      armPoll();
      return;
    }
    lastStatus = status;
    applyStatus(status);
    armPoll();
  }

  async function refreshSettings(): Promise<void> {
    const settings = await callApi(() => api.fetchSettings());
    if (isDisposed()) return;
    if (settings === null) {
      formStatus.textContent = t("alarm.settings.loadError");
      formStatus.className = "status err";
      retryBtn.hidden = false;
      if (!settingsLoaded) saveBtn.disabled = true;
      return;
    }
    settingsLoaded = true;
    retryBtn.hidden = true;
    if (formStatus.textContent === t("alarm.settings.loadError")) {
      formStatus.textContent = "";
      formStatus.className = "status";
    }
    saveBtn.disabled = !canControl;
    if (settingsDirty) return;
    lastSettings = settings;
    delay.value = String(settings.entry_delay_s);
    quietStart.value = settings.quiet_hours.start;
    quietEnd.value = settings.quiet_hours.end;
    stale.value = String(settings.presence_stale_s);
    renderSensors(settings);
  }

  async function refreshEvents(append: boolean): Promise<void> {
    if (eventsLoading) return;
    eventsLoading = true;
    try {
      const cursor = append ? (nextCursor ?? undefined) : undefined;
      const page = cursor !== undefined ? await callApi(() => api.fetchEvents(EVENT_PAGE, cursor)) : await callApi(() => api.fetchEvents(EVENT_PAGE));
      if (isDisposed()) return;
      if (page === null) {
        eventsStatus.textContent = t("alarm.events.error");
        eventsStatus.className = "status err";
        return;
      }
      eventsStatus.textContent = "";
      eventsStatus.className = "status";
      reconcileEvents(page, append);
    } finally {
      eventsLoading = false;
    }
  }

  async function refresh(): Promise<void> {
    await refreshStatus();
    await refreshSettings();
    await refreshEvents(false);
  }

  async function writeMode(mode: AlarmMode): Promise<void> {
    if (isDisposed()) return;
    const result = await callApi(() => api.setMode(mode));
    if (isDisposed()) return;
    if (result === null) {
      modeStatus.textContent = t("alarm.mode.error");
      modeStatus.className = "status err";
      return;
    }
    modeStatus.textContent = "";
    modeStatus.className = "status";
    paintMode(result.mode);
    if (result.mode === "disarmed") hideBanner();
    await refreshStatus();
  }

  function queueMode(mode: AlarmMode): void {
    modeQueue = modeQueue.then(() => writeMode(mode), () => writeMode(mode));
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!canControl || !settingsLoaded || isDisposed()) return;
    void (async () => {
      const sensors: AlarmSensor[] = [...sensorBox.querySelectorAll<HTMLInputElement>("input[type=checkbox]")]
        .filter((box) => box.checked)
        .flatMap((box) => {
          const node = Number(box.dataset.node);
          const kind = box.dataset.kind;
          if (!Number.isInteger(node) || (kind !== "door" && kind !== "motion")) return [];
          return [{ node, kind }];
        });
      const body: AlarmSettingsRequest = {
        entry_delay_s: Number(delay.value),
        quiet_hours: { start: hhmm(quietStart.value), end: hhmm(quietEnd.value) },
        presence_stale_s: Number(stale.value),
        enabled_sensors: sensors,
      };
      const saved = await callApi(() => api.saveSettings(body));
      if (isDisposed()) return;
      formStatus.textContent = saved === null ? t("alarm.settings.error") : t("alarm.settings.saved");
      formStatus.className = saved === null ? "status err" : "status ok";
      if (saved !== null) {
        lastSettings = saved;
        settingsDirty = false;
        renderSensors(saved);
      }
    })();
  });

  retryBtn.addEventListener("click", () => {
    void refreshSettings();
  });

  loadMore.addEventListener("click", () => {
    void refreshEvents(true);
  });

  void refresh();

  return {
    handleMessage: (raw: string): void => {
      if (isDisposed()) return;
      const live = parseLiveAlarm(raw);
      if (live === null) return;
      paintBanner({ id: live.id, kind: live.kind, node: live.node, state: "fired" }, live.ts);
      void refreshStatus();
    },
    refresh,
    setDevices: (next: Record<string, DeviceInfo>): void => {
      devices = next;
      if (lastSettings !== null && !settingsDirty) renderSensors(lastSettings);
    },
    onReconnect: (): void => {
      void refreshStatus();
    },
    dispose: revoke,
  };
}
