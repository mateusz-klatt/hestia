import type {
  AlarmAckAllResult,
  AlarmAckResult,
  AlarmDevicesResponse,
  AlarmDeviceUnenrollResult,
  AlarmEventRecord,
  AlarmEventsPage,
  AlarmLiveEvent,
  AlarmMemberLeaveOutResult,
  AlarmMemberPresence,
  AlarmModeResult,
  AlarmOwnPresenceDevice,
  AlarmPresenceDevice,
  AlarmSensor,
  AlarmSettings,
  AlarmSettingsRequest,
  AlarmSettingsResult,
  AlarmStatus,
  AlarmUncountedMember,
  DeviceInfo,
  LiveEvent,
} from "./api/types";
import { currentLocale, t, tPlural } from "./i18n";
import type { MessageKey } from "./i18n/locales/en";
import { typeLabel } from "./render/format";


export type AlarmMode = AlarmStatus["mode"];

/** 401/403 from an alarm read. */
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

export interface AlarmRateLimit {
  retryAfter: number | null;
}

export interface AlarmApi {
  fetchStatus: () => Promise<AlarmStatus | null>;
  setMode: (mode: AlarmMode) => Promise<AlarmModeResult | null>;
  fetchSettings: () => Promise<AlarmSettings | null>;
  saveSettings: (body: AlarmSettingsRequest) => Promise<AlarmSettingsResult | null>;
  fetchEvents: (limit?: number, cursor?: string) => Promise<AlarmEventsPage | null>;
  ackEvent: (id: string) => Promise<AlarmAckResult | AlarmRateLimit | null>;
  ackAllEvents: (through: string) => Promise<AlarmAckAllResult | AlarmRateLimit | null>;
  /** Contract 0.94.0 presence-device management; from 0.128.0 also read-only own phones for members. */
  fetchDevices?: () => Promise<AlarmDevicesResponse | null>;
  unenrollDevice?: (deviceId: string) => Promise<AlarmDeviceUnenrollResult | null>;
  /** Contract 0.104.0: let Auto arm without a member who is no longer counted, or take that back. */
  leaveMemberOut?: (username: string, leftOut: boolean) => Promise<AlarmMemberLeaveOutResult | null>;
  /** Confirms a bulk acknowledgement, an unenroll, or leaving a member out and back; defaults to `window.confirm`. */
  confirm?: (message: string) => boolean;
}

export const DAY_S = 86_400;
export const SILENT_MIN_DAYS = 1;
export const SILENT_MAX_DAYS = 90;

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
const HISTORY_SCAN_PAGES = 3;

const MODE_KEYS: Record<AlarmMode, MessageKey> = {
  auto: "alarm.mode.auto",
  armed: "alarm.mode.armed",
  disarmed: "alarm.mode.disarmed",
};

export function canShowAlarmUi(permissions: readonly string[]): boolean {
  return permissions.includes("alarm.view");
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

const IDLE_KEYS: Record<string, MessageKey> = {
  no_device: "alarm.idle.noDevice",
  silent_devices: "alarm.idle.silentDevices",
  location_unknown: "alarm.idle.locationUnknown",
  member_not_counted: "alarm.idle.memberNotCounted",
};

/** Why Auto mode cannot arm, from `auto_idle_reason`; a newer server's reason reads generically. */
export function autoIdleText(reason: string): string {
  return t(IDLE_KEYS[reason] ?? "alarm.idle.other");
}

const UNCOUNTED_KEYS: Record<string, MessageKey> = {
  missing: "alarm.uncounted.missing",
  held: "alarm.uncounted.held",
  left_out: "alarm.uncounted.leftOut",
  never_counted: "alarm.uncounted.neverCounted",
};

/** What it means that Auto doesn't count this member; a newer server's status reads generically. */
function uncountedText(status: string): string {
  return t(UNCOUNTED_KEYS[status] ?? "alarm.uncounted.other");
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

function statusRegion(): HTMLSpanElement {
  const region = el("span", "status");
  region.setAttribute("role", "status");
  region.setAttribute("aria-live", "polite");
  return region;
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

function sensorKey(sensor: AlarmSensor): string {
  return `${String(sensor.node)}:${sensor.kind}`;
}

function mergeSensors(enabled: AlarmSensor[], devices: Record<string, DeviceInfo>): AlarmSensor[] {
  const byKey = new Map(discoverySensors(devices).map((sensor) => [sensorKey(sensor), sensor]));
  for (const sensor of enabled) {
    byKey.set(sensorKey(sensor), sensor);
  }
  return [...byKey.values()].sort((a, b) => a.node - b.node);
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

type AlertEvent = Pick<AlarmEventRecord, "id" | "kind" | "node" | "occurred_at" | "fire_at"> & {
  state: "pending" | "fired";
};

function newestFirst(
  a: Pick<AlarmEventRecord, "id" | "occurred_at">,
  b: Pick<AlarmEventRecord, "id" | "occurred_at">,
): number {
  // Event IDs are hex. Use the same binary tie-break as SQLite.
  return b.occurred_at - a.occurred_at || (a.id < b.id ? 1 : a.id > b.id ? -1 : 0);
}

class AlarmActivity {
  mode: AlarmMode | null = null;
  private pending: AlertEvent | null = null;
  private readonly fired = new Map<string, AlertEvent>();
  private readonly acknowledgements = new Map<string, AlarmEventRecord>();
  private readonly clearedIds = new Set<string>();
  private disarmedAt = -Infinity;

  get alert(): AlertEvent | null {
    if (this.mode === "disarmed") return null;
    return [...this.fired.values()].sort(newestFirst)[0] ?? this.pending;
  }

  setMode(mode: AlarmMode): void {
    this.mode = mode;
    if (mode !== "disarmed") return;
    if (this.pending !== null) this.clearedIds.add(this.pending.id);
    for (const id of this.fired.keys()) this.clearedIds.add(id);
    this.pending = null;
    this.fired.clear();
  }

  reconcile(status: AlarmStatus): void {
    const event = status.last_event;
    this.setMode(status.mode);
    this.pending = null;
    if (status.mode === "disarmed") {
      this.disarmedAt = Math.max(this.disarmedAt, status.mode_set_at);
      if (event !== null) this.clearedIds.add(event.id);
    }
    if (event === null) return;
    this.reconcileEvent(event);
    if (event.state === "pending" && status.mode !== "disarmed"
      && !this.isCleared(event) && !this.fired.has(event.id)) {
      this.pending = { ...event, state: "pending" };
    }
  }

  reconcileEvent(event: AlarmEventRecord): AlarmEventRecord {
    const confirmed = this.confirmAck(event);
    if (event.state === "cancelled") {
      this.clearedIds.add(event.id);
      this.fired.delete(event.id);
      if (this.pending?.id === event.id) this.pending = null;
    }
    if (confirmed.state === "fired" && this.mode !== null && this.mode !== "disarmed") {
      this.recordFire({ ...confirmed, state: "fired" });
    }
    return confirmed;
  }

  recordFire(event: AlertEvent): void {
    if (this.isCleared(event)) return;
    this.fired.set(event.id, { ...this.fired.get(event.id), ...event });
    if (this.pending?.id === event.id) this.pending = null;
  }

  confirmAck(event: AlarmEventRecord): AlarmEventRecord {
    if (event.acked_at !== null) {
      this.acknowledgements.set(event.id, event);
      this.fired.delete(event.id);
      if (this.pending?.id === event.id) this.pending = null;
    }
    return this.acknowledgements.get(event.id) ?? event;
  }

  firedIdsThrough(through: Pick<AlertEvent, "id" | "occurred_at" | "fire_at">): string[] {
    return [...this.fired.values()].filter((event) => event.id === through.id
      || (newestFirst(through, event) <= 0 && typeof event.fire_at === "number"
        && typeof through.fire_at === "number" && event.fire_at <= through.fire_at))
      .map((event) => event.id);
  }

  clearFires(ids: string[]): void {
    for (const id of ids) {
      this.clearedIds.add(id);
      this.fired.delete(id);
    }
  }

  reconcileScan(events: AlarmEventRecord[]): AlarmEventRecord[] {
    const resolved = [];
    for (const event of events) {
      const wasFired = this.fired.has(event.id);
      const confirmed = this.reconcileEvent(event);
      if (wasFired && !this.fired.has(event.id)) resolved.push(confirmed);
    }
    return resolved;
  }

  canRecoverBefore(event: AlarmEventRecord): boolean {
    return this.mode !== "disarmed" && event.occurred_at > this.disarmedAt;
  }

  /** Whether the displayed fire is older than `event`, i.e. still behind this history page. */
  alertOlderThan(event: AlarmEventRecord): boolean {
    const alert = this.alert;
    return alert?.state === "fired" && newestFirst(alert, event) > 0;
  }

  private isCleared(event: Pick<AlarmEventRecord, "id" | "occurred_at">): boolean {
    return this.clearedIds.has(event.id) || this.acknowledgements.has(event.id)
      || event.occurred_at <= this.disarmedAt;
  }
}

/** A device text with the moment in place of `{time}`. */
function deviceTime(className: string, key: "alarm.devices.lastSeen" | "alarm.devices.endsAt", epochS: number): HTMLElement {
  const text = el("span", className);
  const when = el("time");
  when.dateTime = new Date(epochS * 1000).toISOString();
  when.dir = "ltr";
  when.textContent = formatTs(epochS);
  const [before = "", after = ""] = t(key, { time: "\u0000" }).split("\u0000");
  text.append(before, when, after);
  return text;
}

function ownDeviceRow(device: AlarmOwnPresenceDevice): HTMLLIElement {
  const row = el("li", "alarm-device");
  row.dataset.silent = device.counted ? "false" : "true";
  const name = el("bdi", "alarm-device-name");
  name.textContent = device.device_name;
  row.append(name, deviceTime("alarm-device-ends", "alarm.devices.endsAt", device.credential_ends_at));
  if (device.credential_ending) {
    const badge = el("span", "alarm-device-ending");
    badge.textContent = t("alarm.devices.pairAgain");
    row.appendChild(badge);
  }
  if (!device.counted) {
    const badge = el("span", "alarm-device-silent");
    badge.textContent = t("alarm.devices.silent");
    row.appendChild(badge);
  }
  return row;
}

function presenceDeviceRow(device: AlarmPresenceDevice): HTMLLIElement {
  const row = el("li", "alarm-device");
  row.dataset.id = device.device_id;
  row.dataset.silent = device.silent ? "true" : "false";
  const name = el("bdi", "alarm-device-name");
  name.textContent = device.device_name;
  const user = el("bdi", "alarm-device-user");
  user.textContent = device.username;
  const meta = el("span", "alarm-device-meta");
  meta.textContent = device.platform === null ? "—" : device.platform === "ios" ? "iOS" : "Android";
  const seen = device.last_seen_at === null
    ? Object.assign(el("span", "alarm-device-seen"), { textContent: t("alarm.devices.neverSeen") })
    : deviceTime("alarm-device-seen", "alarm.devices.lastSeen", device.last_seen_at);
  row.append(name, user, meta, seen);
  if (device.credential_ends_at !== undefined) {
    row.appendChild(deviceTime("alarm-device-ends", "alarm.devices.endsAt", device.credential_ends_at));
  }
  if (device.credential_ending === true) {
    const badge = el("span", "alarm-device-ending");
    badge.textContent = t("alarm.devices.pairAgain");
    row.appendChild(badge);
  }
  if (device.silent) {
    const badge = el("span", "alarm-device-silent");
    badge.textContent = t("alarm.devices.silent");
    row.appendChild(badge);
  }
  return row;
}

/** What an answer lets the person see: nothing, their own phones, or everybody's. */
const DEVICE_ACCESS = { none: 0, own: 1, all: 2 } as const;
type DeviceAccess = keyof typeof DEVICE_ACCESS;

/** Asks for the phones. `null` is no answer, which says nothing about the rights. */
async function askDevices(
  fetchDevices: NonNullable<AlarmApi["fetchDevices"]>,
): Promise<{ page: AlarmDevicesResponse | null; access: DeviceAccess | null }> {
  try {
    const page = await fetchDevices();
    return { page, access: page === null ? null : "own_only" in page ? "own" : "all" };
  } catch {
    return { page: null, access: "none" };
  }
}

/**
 * Which answer counts if requests overlap. Never one that is older than the last that counted. Less access counts at
 * once. More access counts only from a request sent after it went down. Anything else has to be the newest request.
 */
class DeviceAnswers {
  private asked = 0;
  private answered = 0;
  private access: number;
  private loweredAt = 0;

  constructor(initial: DeviceAccess = "all") {
    this.access = DEVICE_ACCESS[initial];
  }

  next(): number {
    return ++this.asked;
  }

  accept(request: number, answer: DeviceAccess | null): boolean {
    if (request < this.answered) return false;
    const access = answer === null ? this.access : DEVICE_ACCESS[answer];
    const lower = access < this.access;
    if (!lower && request !== this.asked) return false;
    if (access > this.access && request <= this.loweredAt) return false;
    if (lower) this.loweredAt = this.asked;
    this.answered = request;
    this.access = access;
    return true;
  }
}

/** The own phones of a member who reports presence but may not see the alarm: read-only, without the rest of the page. */
export function mountOwnAlarmDevices(
  panel: HTMLElement, fetchDevices: NonNullable<AlarmApi["fetchDevices"]>,
): { refresh: () => Promise<void>; dispose: () => void } {
  const section = el("section", "alarm-devices");
  const title = el("h2");
  title.textContent = t("alarm.devices.title");
  const list = el("ul", "alarm-device-list");
  const empty = el("p", "alarm-devices-empty");
  empty.textContent = t("alarm.devices.empty");
  empty.hidden = true;
  const status = statusRegion();
  const reload = el("button");
  reload.type = "button";
  reload.textContent = t("common.refresh");
  reload.addEventListener("click", () => { void refresh(); });
  section.append(title, list, empty, status, reload);
  panel.replaceChildren(section);
  panel.hidden = false;
  const answers = new DeviceAnswers("own");
  let active = false;
  let stopped = false;

  function isStopped(): boolean {
    return stopped;
  }

  async function refresh(): Promise<void> {
    if (isStopped()) return;
    active = true;
    const request = answers.next();
    const { page, access } = await askDevices(fetchDevices);
    if (isStopped() || !answers.accept(request, access)) return;
    // Show only what the last answer allows; after a promotion the server sends the full list.
    const rows = page === null
      ? []
      : "own_only" in page
        ? page.devices.map(ownDeviceRow)
        : page.devices.map(presenceDeviceRow);
    list.replaceChildren(...rows);
    empty.hidden = page === null || rows.length !== 0;
    status.textContent = page === null ? t("alarm.devices.loadError") : "";
    status.className = page === null ? "status err" : "status";
  }

  function refreshIfVisible(): void {
    if (!panel.isConnected) {
      dispose();
      return;
    }
    if (active && panel.parentElement?.hidden !== true) void refresh();
  }

  function onVisible(): void {
    if (document.visibilityState === "visible") refreshIfVisible();
  }

  const timer = setInterval(refreshIfVisible, ALARM_POLL_SLOW_MS);
  window.addEventListener("focus", refreshIfVisible);
  document.addEventListener("visibilitychange", onVisible);

  function dispose(): void {
    if (stopped) return;
    stopped = true;
    clearInterval(timer);
    window.removeEventListener("focus", refreshIfVisible);
    document.removeEventListener("visibilitychange", onVisible);
  }

  return { refresh, dispose };
}

export function mountAlarm(
  els: AlarmEls,
  api: AlarmApi,
  { canControl, canManage, canViewSettings = canManage, canViewOwnDevices = false }: {
    canControl: boolean;
    canManage: boolean;
    canViewSettings?: boolean;
    canViewOwnDevices?: boolean;
  },
): AlarmHandle {
  const showSettings = canManage || canViewSettings;
  const activity = new AlarmActivity();
  let devices: Record<string, DeviceInfo> = {};
  let nextCursor: string | null = null;
  let olderEventsGen: number | null = null;
  let checkingRemoteAcks = false;
  // Where the bounded remote-ack scan for the displayed fire resumes on the next poll.
  let ackScan: { alertId: string; cursor: string } | null = null;
  let historyRecovery: { cursor: string | null; running: boolean } | null = null;
  let lastSettings: AlarmSettings | null = null;
  let settingsDirty = false;
  let settingsSaving = false;
  let stopped = false;
  let statusConfirmed = false;
  let statusGen = 0;
  // Live fires, confirmed mode writes and new recovery scans invalidate prior status reads.
  let appliedStatusGen = 0;
  /** A choice about a member without a clear answer. The first status asked for after it says whether it was saved. */
  let unclearChoice: { username: string; leftOut: boolean; statusGen: number } | null = null;
  let settingsGen = 0;
  let eventsGen = 0;
  let resetEventsGen = 0;
  let replaceHistory = false;
  let modeQueue: Promise<void> = Promise.resolve();
  let modeTarget: AlarmMode | null = null;
  let modeWrites = 0;
  let pollTimer: ReturnType<typeof setTimeout> | null = null;
  let bannerPaintKey: string | null = null;
  let bannerEventId: string | null = null;
  const eventsById = new Map<string, AlarmEventRecord>();

  els.banner.hidden = true;
  els.home.hidden = false;
  els.panel.hidden = false;

  const chip = el("span", "alarm-chip");
  chip.dataset.state = "unknown";
  const idleReason = el("span", "alarm-idle");
  idleReason.hidden = true;
  const members = el("span", "alarm-members");
  const uncounted = el("section", "alarm-uncounted");
  uncounted.hidden = true;
  const uncountedTitle = el("h3");
  uncountedTitle.textContent = t("alarm.uncounted.title");
  const uncountedList = el("ul", "alarm-device-list");
  const uncountedStatus = statusRegion();
  // Choosing Auto while it is on ends no hold, so say what does.
  const startAfresh = el("p", "alarm-device-meta");
  startAfresh.textContent = t("alarm.uncounted.startAfresh", {
    disarmed: t("alarm.mode.disarmed"), auto: t("alarm.mode.auto"),
  });
  uncounted.append(uncountedTitle, uncountedList, startAfresh);
  let uncountedPaintKey = "";
  let nobodyCounted = false;
  let leavingOut = false;
  const leaveMemberOut = canManage ? api.leaveMemberOut : undefined;
  const confirm = api.confirm ?? ((message: string): boolean => window.confirm(message));
  const modeGroup = el("div", "alarm-mode");
  modeGroup.setAttribute("role", "group");
  modeGroup.setAttribute("aria-label", t("alarm.mode.label"));
  const modeBtns = new Map<AlarmMode, HTMLButtonElement>();
  const modeStatus = statusRegion();
  for (const mode of ["auto", "armed", "disarmed"] as const) {
    const btn = el("button", "alarm-mode-btn");
    btn.type = "button";
    btn.dataset.mode = mode;
    btn.textContent = t(MODE_KEYS[mode]);
    btn.setAttribute("aria-pressed", "false");
    btn.addEventListener("click", () => {
      if (mode !== "auto" && (modeTarget ?? activity.mode) !== mode) {
        const prompt = mode === "armed" ? "alarm.mode.armConfirm" : "alarm.mode.disarmConfirm";
        if (!confirm(t(prompt))) return;
      }
      queueMode(mode);
    });
    modeBtns.set(mode, btn);
    modeGroup.appendChild(btn);
  }
  els.home.replaceChildren(
    chip, idleReason, members, ...(canControl ? [modeGroup, modeStatus] : []), uncounted,
    ...(leaveMemberOut === undefined ? [] : [uncountedStatus]),
  );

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
  const silent = el("input");
  silent.type = "number";
  silent.min = String(SILENT_MIN_DAYS);
  silent.max = String(SILENT_MAX_DAYS);
  silent.step = "1";
  const sensorBox = el("fieldset", "alarm-sensors");
  sensorBox.disabled = true;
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
  const formStatus = statusRegion();
  const fields: { caption: MessageKey; input: HTMLInputElement }[] = [
    { caption: "alarm.settings.entryDelay", input: delay },
    { caption: "alarm.settings.quietStart", input: quietStart },
    { caption: "alarm.settings.quietEnd", input: quietEnd },
    { caption: "alarm.settings.stale", input: stale },
    { caption: "alarm.settings.silentThreshold", input: silent },
  ];
  // The silent threshold is shown only once the server returns it (contract 0.94.0).
  let silentLabel: HTMLLabelElement | null = null;
  const markDirty = (): void => {
    if (canEditSettings()) settingsDirty = true;
  };
  for (const field of fields) {
    const label = el("label", "alarm-field");
    const caption = el("span");
    caption.textContent = t(field.caption);
    field.input.disabled = true;
    field.input.addEventListener("input", markDirty);
    label.append(caption, field.input);
    form.appendChild(label);
    if (field.input === silent) {
      silentLabel = label;
      label.hidden = true;
    }
  }
  form.append(sensorBox, ...(canManage ? [saveBtn] : []), retryBtn, formStatus);

  const eventsTitle = el("h3");
  eventsTitle.textContent = t("alarm.events.title");
  const eventsList = el("ol", "alarm-events");
  const eventsEmpty = el("p", "alarm-events-empty");
  eventsEmpty.textContent = t("alarm.events.empty");
  eventsEmpty.hidden = true;
  const eventsStatus = statusRegion();
  const eventAckStatus = statusRegion();
  const ackAll = el("button", "alarm-events-ack-all");
  ackAll.type = "button";
  ackAll.textContent = t("alarm.events.ackAll");
  ackAll.hidden = true;
  const loadMore = el("button");
  loadMore.type = "button";
  loadMore.textContent = t("alarm.events.loadMore");
  loadMore.hidden = true;
  const devicesApi = canManage && api.fetchDevices !== undefined && api.unenrollDevice !== undefined
    ? { fetch: api.fetchDevices, unenroll: api.unenrollDevice }
    : canViewOwnDevices && api.fetchDevices !== undefined
      ? { fetch: api.fetchDevices, unenroll: undefined }
      : null;
  const devicesSection = el("section", "alarm-devices");
  const devicesTitle = el("h3");
  devicesTitle.textContent = t("alarm.devices.title");
  const devicesList = el("ul", "alarm-device-list");
  const devicesEmpty = el("p", "alarm-devices-empty");
  devicesEmpty.textContent = t("alarm.devices.empty");
  devicesEmpty.hidden = true;
  const devicesStatus = statusRegion();
  const removalStatus = statusRegion();
  const devicesRefresh = el("button");
  devicesRefresh.type = "button";
  devicesRefresh.textContent = t("common.refresh");
  devicesRefresh.addEventListener("click", () => { void refreshDevices(); });
  devicesSection.append(devicesTitle, devicesList, devicesEmpty, devicesStatus, removalStatus, devicesRefresh);
  devicesSection.hidden = true;
  const deviceAnswers = new DeviceAnswers(canManage ? "all" : "own");
  let devicesTimer: ReturnType<typeof setInterval> | null = null;
  let devicesPaintKey: string | null = null;
  let shownDevices: AlarmPresenceDevice[] = [];
  let removing = false;
  els.panel.replaceChildren(
    ...(showSettings ? [panelTitle, form] : []), ...(devicesApi === null ? [] : [devicesSection]),
    eventsTitle, ackAll, eventsList, eventsEmpty, eventAckStatus, eventsStatus, loadMore,
  );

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

  function isStopped(): boolean {
    return stopped;
  }

  async function callApi<T>(operation: "read" | "write", fn: () => Promise<T | null>): Promise<T | null> {
    if (stopped) return null;
    try {
      return await fn();
    } catch (err) {
      if (operation === "read" && err instanceof AlarmAccessError) revoke();
      return null;
    }
  }

  function revoke(): void {
    if (stopped) return;
    stopped = true;
    window.removeEventListener("focus", refreshOnFocus);
    document.removeEventListener("visibilitychange", refreshOnVisible);
    if (pollTimer !== null) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
    if (devicesTimer !== null) {
      clearInterval(devicesTimer);
      devicesTimer = null;
    }
    hideBanner();
    els.home.hidden = true;
    els.panel.hidden = true;
    els.home.replaceChildren();
    els.panel.replaceChildren();
  }

  function armPoll(): void {
    if (stopped) return;
    if (pollTimer !== null) clearTimeout(pollTimer);
    pollTimer = setTimeout(() => {
      armPoll();
      void pollActivity();
    }, activity.mode === "disarmed" ? ALARM_POLL_SLOW_MS : ALARM_POLL_FAST_MS);
  }

  function paintMode(mode: AlarmMode | null): void {
    for (const [value, btn] of modeBtns) {
      const active = value === mode;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    }
  }

  function hideBanner(): void {
    if (els.banner.hidden) return;
    els.banner.hidden = true;
    els.banner.replaceChildren();
    els.banner.className = "";
    bannerPaintKey = null;
    bannerEventId = null;
    bannerError.textContent = "";
    bannerError.className = "status";
  }

  function paintBanner(): void {
    const event = activity.alert;
    ackAll.hidden = !canControl || (event?.state !== "fired" && ![...eventsById.values()].some(canAckEvent));
    if (event === null) {
      hideBanner();
      return;
    }
    const pending = event.state === "pending";
    const key = `${event.id}:${event.state}`;
    const sensor = sensorLabel(event.node, event.kind, devices);
    if (bannerSensor.textContent !== sensor) bannerSensor.textContent = sensor;
    const time = new Date(event.occurred_at * 1000).toISOString();
    if (bannerTime.dateTime !== time) {
      bannerTime.dateTime = time;
      bannerTime.textContent = formatTs(event.occurred_at);
    }
    if (key === bannerPaintKey) return;
    bannerEventId = event.id;
    bannerPaintKey = key;
    bannerTitle.textContent = t(pending ? "alarm.banner.pending" : "alarm.banner.title");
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

  function paintIdleReason(reason: string | null): void {
    idleReason.textContent = reason === null ? "" : autoIdleText(reason);
    idleReason.hidden = reason === null;
  }

  function paintChip(status: Pick<AlarmStatus, "mode" | "household" | "auto_idle_reason">): void {
    const key = occupancyChipKey(status);
    chip.textContent = t(key);
    chip.dataset.state = status.mode === "auto" ? status.household : status.mode;
    paintIdleReason(status.auto_idle_reason ?? null);
    paintMode(status.mode);
  }

  /** Whether a manager can still leave this member out, or take that back. */
  function canChoose(member: AlarmUncountedMember, leftOut: boolean): boolean {
    if (!leftOut) return member.status === "left_out";
    return !nobodyCounted && (member.status === "missing" || member.status === "held");
  }

  function uncountedRow(member: AlarmUncountedMember): HTMLLIElement {
    const row = el("li", "alarm-device");
    row.dataset.username = member.username;
    row.dataset.status = member.status;
    const name = el("bdi", "alarm-device-name");
    name.textContent = member.username;
    const meaning = el("span", "alarm-device-meta");
    meaning.textContent = nobodyCounted ? t("alarm.uncounted.other") : uncountedText(member.status);
    row.append(name, meaning);
    const leftOut = member.status === "left_out";
    if (leaveMemberOut !== undefined && canChoose(member, !leftOut)) {
      const toggle = el("button", "alarm-device-remove");
      toggle.type = "button";
      toggle.textContent = t(leftOut ? "alarm.uncounted.restore" : "alarm.uncounted.leaveOut");
      toggle.disabled = leavingOut;
      toggle.addEventListener("click", () => { void setLeftOut(member.username, !leftOut); });
      row.appendChild(toggle);
    }
    return row;
  }

  function uncountedButton(username: string | undefined): HTMLButtonElement | undefined {
    return [...uncountedList.querySelectorAll("button")]
      .find((button) => button.closest("li")?.dataset.username === username);
  }

  /** Auto's count only matters in Auto, and with nobody counted Auto can't arm whoever is left out. */
  function paintUncounted(shown: AlarmUncountedMember[], nobody = false): void {
    nobodyCounted = nobody;
    uncounted.hidden = shown.length === 0;
    startAfresh.hidden = nobody || !shown.some((member) => member.status === "held");
    // Keep unchanged rows, so clicks and focus survive the next poll.
    const key = JSON.stringify([nobody, shown]);
    if (key === uncountedPaintKey) return;
    uncountedPaintKey = key;
    const active = document.activeElement;
    const focused = uncountedList.contains(active) ? active?.closest("li")?.dataset.username : undefined;
    uncountedList.replaceChildren(...shown.map(uncountedRow));
    if (focused !== undefined) uncountedButton(focused)?.focus();
  }

  function setLeavingOut(active: boolean): void {
    leavingOut = active;
    for (const button of uncountedList.querySelectorAll("button")) button.disabled = active;
  }

  /** Says that a choice wasn't saved, unless the list shows it or there is nothing left to choose. */
  function judgeChoice(shown: AlarmUncountedMember[]): void {
    if (unclearChoice === null || appliedStatusGen < unclearChoice.statusGen) return;
    const { username, leftOut } = unclearChoice;
    unclearChoice = null;
    if (!shown.some((member) => member.username === username && canChoose(member, leftOut))) return;
    uncountedStatus.textContent = t("alarm.uncounted.error");
    uncountedStatus.className = "status err";
  }

  async function setLeftOut(username: string, leftOut: boolean): Promise<void> {
    if (leaveMemberOut === undefined || leavingOut) return;
    const question = leftOut ? "alarm.uncounted.leaveOutConfirm" : "alarm.uncounted.restoreConfirm";
    if (!confirm(t(question, { user: username }))) return;
    const hadFocus = uncountedButton(username) === document.activeElement;
    uncountedStatus.textContent = "";
    uncountedStatus.className = "status";
    unclearChoice = null;
    setLeavingOut(true);
    const result = await callApi("write", () => leaveMemberOut(username, leftOut));
    if (isStopped()) return;
    setLeavingOut(false);
    if (result === null) unclearChoice = { username, leftOut, statusGen: statusGen + 1 };
    // Disabling the button drops keyboard focus; hand it back unless it moved elsewhere.
    if (hadFocus && document.activeElement === document.body) uncountedButton(username)?.focus();
    // Also after a refusal: the member may be counted again by now.
    void refreshStatus();
  }

  function canEditSettings(): boolean {
    return canManage && lastSettings !== null && !settingsSaving && !stopped;
  }

  function updateSettingsLock(): void {
    const locked = !canEditSettings();
    for (const { input } of fields) input.disabled = locked;
    sensorBox.disabled = locked;
    for (const box of sensorBox.querySelectorAll<HTMLInputElement>("input[type=checkbox]")) {
      box.disabled = locked;
    }
    saveBtn.disabled = locked;
  }

  function renderSensors(settings: AlarmSettings): void {
    const enabledSensors = new Set(settings.enabled_sensors.map(sensorKey));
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
      box.checked = enabledSensors.has(sensorKey(sensor));
      box.disabled = !canEditSettings();
      box.dataset.node = String(sensor.node);
      box.dataset.kind = sensor.kind;
      box.addEventListener("change", markDirty);
      const caption = el("span");
      const matchingDevice = devices[String(sensor.node)]?.type === sensor.kind;
      caption.textContent = sensorLabel(sensor.node, sensor.kind, matchingDevice ? devices : {});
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

  function canAckEvent(event: AlarmEventRecord): boolean {
    return canControl && event.state === "fired" && event.acked_at === null && event.acked_by === null;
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
    if (event.acked_by !== null || event.acked_at !== null) {
      const acked = el("span", "alarm-event-acked");
      acked.textContent = event.acked_by === null
        ? t("audit.action.alarm_acked")
        : t("alarm.events.ackedBy", { user: event.acked_by });
      row.appendChild(acked);
    } else if (canAckEvent(event)) {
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
    const records = [...eventsById.values()].sort(newestFirst);
    eventsList.replaceChildren(...records.map(eventRow));
    if (records.length !== 0) eventsEmpty.hidden = true;
    loadMore.hidden = nextCursor === null;
  }

  function invalidateEventReads(): void {
    resetEventsGen = ++eventsGen;
    olderEventsGen = null;
  }

  function reconcileEvents(page: AlarmEventsPage, append: boolean): void {
    if (!append && replaceHistory) {
      // Load more could have used the old cursor while this replacement was in flight.
      invalidateEventReads();
      eventsById.clear();
      replaceHistory = false;
    }
    const incomingIds = new Set(page.events.map((event) => event.id));
    // Keep the cursor for older pages when the newest page only covers part of the list.
    if (append || [...eventsById.keys()].every((id) => incomingIds.has(id))) {
      nextCursor = page.next_cursor;
    }
    for (const event of page.events) {
      const confirmed = activity.reconcileEvent(event);
      const previous = eventsById.get(event.id);
      if (confirmed.state === "pending" && previous !== undefined && previous.state !== "pending") continue;
      eventsById.set(event.id, confirmed);
    }
    paintBanner();
    paintEventsList();
    eventsEmpty.hidden = eventsById.size !== 0;
  }

  function showAckError(result: AlarmRateLimit | null, id?: string): void {
    const message = result === null
      ? t("alarm.events.ackError")
      : result.retryAfter === null
        ? t("alarm.events.ackRetryMinute")
        : tPlural("alarm.events.ackRetrySeconds", result.retryAfter);
    if (bannerEventId === id) {
      bannerError.textContent = message;
      bannerError.className = "status err";
    }
    eventAckStatus.textContent = message;
    eventAckStatus.className = "status err";
  }

  async function ackId(id: string): Promise<void> {
    if (!canControl) return;
    const resetGen = replaceHistory ? null : resetEventsGen;
    const result = await callApi("write", () => api.ackEvent(id));
    if (stopped) return;
    if (result === null || "retryAfter" in result) {
      showAckError(result, id);
      return;
    }
    eventAckStatus.textContent = "";
    const existing = eventsById.get(id);
    const confirmed = activity.confirmAck({ ...existing, ...result.event });
    if (resetGen === resetEventsGen || existing !== undefined) eventsById.set(id, confirmed);
    paintBanner();
    paintEventsList();
  }

  async function acknowledgeAll(): Promise<void> {
    if (stopped || ackAll.hidden || ackAll.disabled) return;
    const candidates: Pick<AlertEvent, "id" | "occurred_at" | "fire_at">[] =
      [...eventsById.values()].filter((event) => event.state === "fired");
    const alert = activity.alert;
    if (alert?.state === "fired") candidates.push(alert);
    const through = candidates.sort(newestFirst)[0];
    if (through === undefined) return;
    const firedIds = activity.firedIdsThrough(through);
    if (!confirm(t("alarm.events.ackAllConfirm"))) return;
    ackAll.disabled = true;
    eventAckStatus.textContent = "";
    const result = await callApi("write", () => api.ackAllEvents(through.id));
    if (isStopped()) return;
    ackAll.disabled = false;
    if (result === null || "retryAfter" in result) {
      showAckError(result);
      return;
    }
    // Replace cached history on a successful reload. Pre-write reads may still be in flight.
    activity.clearFires(firedIds);
    invalidateEventReads();
    beginRecovery();
    replaceHistory = true;
    eventsEmpty.hidden = true;
    paintBanner();
    paintEventsList();
    void refreshStatus();
  }

  async function readStatus(): Promise<number | null> {
    if (stopped) return null;
    const gen = ++statusGen;
    const status = await callApi("read", api.fetchStatus);
    if (isStopped() || gen <= appliedStatusGen) return null;
    appliedStatusGen = gen;
    statusConfirmed = status !== null;
    if (status === null) {
      chip.textContent = t("alarm.loadError");
      chip.dataset.state = "error";
      paintIdleReason(null);
      paintUncounted([]);
      paintMode(null);
      return gen;
    }
    const wasDisarmed = activity.mode === "disarmed";
    activity.reconcile(status);
    if (wasDisarmed !== (status.mode === "disarmed")) armPoll();
    paintChip(status);
    members.textContent = status.members.map(memberLine).join(" · ");
    const notCounted = status.mode === "auto" ? status.uncounted_members ?? [] : [];
    paintUncounted(notCounted, status.members.length === 0);
    judgeChoice(notCounted);
    const event = status.last_event;
    if (event !== null && event.acked_at !== null) {
      const previous = eventsById.get(event.id);
      if (previous?.acked_at === null) {
        eventsById.set(event.id, { ...previous, ...event });
        paintEventsList();
      }
    }
    paintBanner();
    return gen;
  }

  async function refreshStatus(): Promise<void> {
    const gen = await readStatus();
    if (gen === appliedStatusGen && statusConfirmed) void recoverFires();
  }

  function populateSettings(settings: AlarmSettings): void {
    delay.value = String(settings.entry_delay_s);
    quietStart.value = settings.quiet_hours.start;
    quietEnd.value = settings.quiet_hours.end;
    stale.value = String(settings.presence_stale_s);
    const threshold = settings.silent_device_threshold_s;
    silent.defaultValue = threshold === undefined ? "" : String(Math.round(threshold / DAY_S));
    silent.value = silent.defaultValue;
    silent.required = threshold !== undefined;
    if (silentLabel !== null) silentLabel.hidden = threshold === undefined;
    renderSensors(settings);
    lastSettings = settings;
  }

  async function refreshSettings(): Promise<void> {
    if (!showSettings || stopped || settingsSaving) return;
    const gen = ++settingsGen;
    const settings = await callApi("read", api.fetchSettings);
    if (isStopped() || gen !== settingsGen) return;
    if (settings === null) {
      formStatus.textContent = t("alarm.settings.loadError");
      formStatus.className = "status err";
      retryBtn.hidden = false;
      return;
    }
    retryBtn.hidden = true;
    if (formStatus.textContent === t("alarm.settings.loadError")) {
      formStatus.textContent = "";
      formStatus.className = "status";
    }
    if (!settingsDirty) populateSettings(settings);
    updateSettingsLock();
  }

  async function refreshEvents(append: boolean): Promise<AlarmEventsPage | null> {
    if (stopped || (append && (olderEventsGen !== null || nextCursor === null))) return null;
    const gen = append ? eventsGen : ++eventsGen;
    if (append) olderEventsGen = gen;
    try {
      const cursor = append ? nextCursor : null;
      const page = await callApi("read", () => cursor === null
        ? api.fetchEvents(EVENT_PAGE)
        : api.fetchEvents(EVENT_PAGE, cursor));
      if (isStopped() || (append ? gen < resetEventsGen : gen !== eventsGen)) return null;
      if (page === null) {
        eventsStatus.textContent = t("alarm.events.error");
        eventsStatus.className = "status err";
        return null;
      }
      eventsStatus.textContent = "";
      eventsStatus.className = "status";
      reconcileEvents(page, append);
      return page;
    } finally {
      if (append && olderEventsGen === gen) olderEventsGen = null;
    }
  }

  async function pollActivity(): Promise<void> {
    await refreshStatus();
    if (stopped || checkingRemoteAcks || activity.alert?.state !== "fired") return;
    checkingRemoteAcks = true;
    try {
      await refreshRemoteAcks();
    } finally {
      checkingRemoteAcks = false;
    }
  }

  function reconcileScannedEvents(events: AlarmEventRecord[]): void {
    const resolved = activity.reconcileScan(events);
    let updated = false;
    for (const event of resolved) {
      if (!eventsById.has(event.id)) continue;
      eventsById.set(event.id, event);
      updated = true;
    }
    paintBanner();
    if (updated) paintEventsList();
  }

  async function recoverFires(): Promise<void> {
    const scan = historyRecovery;
    if (stopped || scan === null || scan.running) return;
    scan.running = true;
    try {
      // Start with the visible history page, then continue from the cursor on later polls.
      for (let pages = 0; pages < HISTORY_SCAN_PAGES; pages += 1) {
        const cursor = scan.cursor;
        const page = cursor === null
          ? await refreshEvents(false)
          : await callApi("read", () => api.fetchEvents(EVENT_PAGE, cursor));
        if (isStopped() || historyRecovery !== scan || page === null || !statusConfirmed) return;
        if (cursor !== null) reconcileScannedEvents(page.events);
        const oldest = page.events.at(-1);
        const next = page.next_cursor;
        if (oldest === undefined || next === null || next === cursor || !activity.canRecoverBefore(oldest)) {
          historyRecovery = null;
          return;
        }
        scan.cursor = next;
      }
    } finally {
      scan.running = false;
    }
  }

  // Register the scan before requesting status so a later successful read can resume it.
  function beginRecovery(): void {
    appliedStatusGen = ++statusGen;
    historyRecovery = { cursor: null, running: false };
    ackScan = null;
  }

  async function refreshRemoteAcks(): Promise<void> {
    // Page only until the displayed fire, at most HISTORY_SCAN_PAGES per poll. A scan
    // that hits the cap resumes from its cursor on the next poll for the same fire;
    // older hidden fires are checked once they become the displayed alert.
    const alertId = activity.alert?.id;
    const resetGen = resetEventsGen;
    let cursor = ackScan !== null && ackScan.alertId === alertId ? ackScan.cursor : undefined;
    ackScan = null;
    for (let pages = 1; ; pages += 1) {
      const page = await callApi("read", () => api.fetchEvents(EVENT_PAGE, cursor));
      if (stopped || page === null || resetGen !== resetEventsGen) return;
      reconcileScannedEvents(page.events);
      const oldest = page.events.at(-1);
      const next = page.next_cursor ?? undefined;
      if (oldest === undefined || next === undefined || next === cursor || !activity.alertOlderThan(oldest)) return;
      if (pages >= HISTORY_SCAN_PAGES) {
        if (alertId !== undefined && activity.alert?.id === alertId) ackScan = { alertId, cursor: next };
        return;
      }
      cursor = next;
    }
  }

  async function refresh(recover = false): Promise<void> {
    if (stopped) return;
    if (recover) beginRecovery();
    const gen = await readStatus();
    if (isStopped()) return;
    const updates: Promise<unknown>[] = [refreshSettings(), refreshDevices()];
    const canRecover = gen === appliedStatusGen && statusConfirmed;
    // A superseded status read still needs page one unless recovery is already fetching it.
    const scanCoversFirstPage = historyRecovery?.cursor === null && (historyRecovery.running || canRecover);
    if (!scanCoversFirstPage) updates.push(refreshEvents(false));
    if (canRecover) updates.push(recoverFires());
    await Promise.all(updates);
  }

  function deviceRow(device: AlarmPresenceDevice): HTMLLIElement {
    const row = presenceDeviceRow(device);
    const remove = el("button", "alarm-device-remove");
    remove.type = "button";
    remove.textContent = t("alarm.devices.unenroll");
    remove.disabled = removing;
    remove.addEventListener("click", () => {
      void unenroll(device);
    });
    row.appendChild(remove);
    return row;
  }

  function removeButtons(): HTMLButtonElement[] {
    return [...devicesList.querySelectorAll<HTMLButtonElement>(".alarm-device-remove")];
  }

  function rowButton(deviceId: string | undefined): HTMLButtonElement | undefined {
    return removeButtons().find((button) => button.closest<HTMLElement>(".alarm-device")?.dataset.id === deviceId);
  }

  function paintDevices(devices: AlarmPresenceDevice[]): void {
    // Keep unchanged rows, so clicks and focus survive a reload that brings nothing new.
    const key = JSON.stringify(devices);
    if (key === devicesPaintKey) return;
    devicesPaintKey = key;
    shownDevices = devices;
    const focused = removeButtons().find((button) => button === document.activeElement);
    const focusedId = focused?.closest<HTMLElement>(".alarm-device")?.dataset.id;
    devicesList.replaceChildren(...devices.map(deviceRow));
    devicesEmpty.hidden = devices.length !== 0;
    if (focused !== undefined) (rowButton(focusedId) ?? devicesRefresh).focus();
  }

  function paintOwnDevices(devices: AlarmOwnPresenceDevice[]): void {
    const key = JSON.stringify({ own_only: true, devices });
    if (key === devicesPaintKey) return;
    clearDevices();
    devicesPaintKey = key;
    devicesList.replaceChildren(...devices.map(ownDeviceRow));
    devicesEmpty.hidden = devices.length !== 0;
  }

  function clearDevices(): void {
    const hadFocus = devicesList.contains(document.activeElement);
    devicesPaintKey = null;
    shownDevices = [];
    devicesList.replaceChildren();
    devicesEmpty.hidden = true;
    if (hadFocus) devicesRefresh.focus();
  }

  function setRemoving(active: boolean): void {
    removing = active;
    for (const button of removeButtons()) button.disabled = active;
  }

  async function refreshDevices(): Promise<void> {
    if (stopped || devicesApi === null) return;
    const request = deviceAnswers.next();
    // Losing device management must not hide the rest of the alarm panel.
    const { page, access } = await askDevices(devicesApi.fetch);
    if (isStopped() || !deviceAnswers.accept(request, access)) return;
    if (access === "none" || access === "own") {
      removalStatus.textContent = "";
      removalStatus.className = "status";
    }
    devicesSection.hidden = false;
    if (page === null) {
      // The rights may have changed meanwhile, so nothing stays that no answer has confirmed.
      clearDevices();
      devicesStatus.textContent = t("alarm.devices.loadError");
      devicesStatus.className = "status err";
      return;
    }
    devicesStatus.textContent = "";
    devicesStatus.className = "status";
    if ("own_only" in page) paintOwnDevices(page.devices);
    else paintDevices(page.devices);
  }

  async function unenroll(device: AlarmPresenceDevice): Promise<void> {
    if (devicesApi?.unenroll === undefined || stopped || removing) return;
    const doUnenroll = devicesApi.unenroll;
    const question = t("alarm.devices.unenrollConfirm", { device: device.device_name, user: device.username });
    // Always warn: occupancy can change between the last reload and the write.
    if (!confirm(`${question}\n\n${t("alarm.devices.unenrollArmWarning")}`)) return;
    const hadFocus = rowButton(device.device_id) === document.activeElement;
    removalStatus.textContent = "";
    removalStatus.className = "status";
    setRemoving(true);
    const result = await callApi("write", () => doUnenroll(device.device_id));
    if (isStopped()) return;
    // Released as soon as the write settles: a reload that hangs must not lock the other rows.
    setRemoving(false);
    if (result === null) {
      removalStatus.textContent = t("alarm.devices.unenrollError");
      removalStatus.className = "status err";
    } else {
      removalStatus.textContent = t("alarm.devices.unenrolled", { device: device.device_name });
      removalStatus.className = "status ok";
      // A refresh meanwhile may have failed or shown less: only a list that still has the phone loses it here.
      if (shownDevices.some((shown) => shown.device_id === device.device_id)) {
        paintDevices(shownDevices.filter((shown) => shown.device_id !== device.device_id));
      }
      void refreshStatus();
    }
    // Disabling or removing the row's button drops keyboard focus; hand it back unless it moved elsewhere.
    const active = document.activeElement;
    if (hadFocus && (active === document.body || devicesList.contains(active))) {
      (rowButton(device.device_id) ?? devicesRefresh).focus();
    }
    await refreshDevices();
  }

  async function writeMode(mode: AlarmMode): Promise<void> {
    if (stopped) return;
    const result = await callApi("write", () => api.setMode(mode));
    if (isStopped()) return;
    if (result === null) {
      modeStatus.textContent = t("alarm.mode.error");
      modeStatus.className = "status err";
      return;
    }
    modeStatus.textContent = "";
    modeStatus.className = "status";
    appliedStatusGen = statusGen;
    const wasDisarmed = activity.mode === "disarmed";
    activity.setMode(result.mode);
    if (wasDisarmed !== (result.mode === "disarmed")) armPoll();
    paintChip(result);
    paintBanner();
    void refreshStatus();
  }

  function queueMode(mode: AlarmMode): void {
    modeTarget = mode;
    modeWrites += 1;
    const run = (): Promise<void> => writeMode(mode).finally(() => {
      modeWrites -= 1;
      if (modeWrites === 0) modeTarget = null;
    });
    modeQueue = modeQueue.then(run, run);
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!canEditSettings() || !silent.checkValidity()) return;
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
      // Sent only when edited, so an unrelated save never overwrites a newer stored value.
      if (lastSettings?.silent_device_threshold_s !== undefined && silent.value !== silent.defaultValue) {
        body.silent_device_threshold_s = Number(silent.value) * DAY_S;
      }
      settingsSaving = true;
      settingsGen += 1;
      updateSettingsLock();
      const saved = await callApi("write", () => api.saveSettings(body));
      if (stopped) return;
      settingsSaving = false;
      formStatus.textContent = saved === null ? t("alarm.settings.error") : t("alarm.settings.saved");
      formStatus.className = saved === null ? "status err" : "status ok";
      if (saved !== null) {
        populateSettings(saved);
        settingsDirty = false;
        retryBtn.hidden = true;
        void refreshDevices();
      }
      updateSettingsLock();
    })();
  });

  retryBtn.addEventListener("click", () => {
    void refreshSettings();
  });

  loadMore.addEventListener("click", () => {
    void refreshEvents(true);
  });
  ackAll.addEventListener("click", () => {
    void acknowledgeAll();
  });

  function refreshActivity(): void {
    void refreshStatus();
    void refreshEvents(false);
  }

  function refreshOnFocus(): void {
    void refreshStatus();
    void refreshDevices();
  }

  function refreshOnVisible(): void {
    if (document.visibilityState === "visible") refreshOnFocus();
  }

  window.addEventListener("focus", refreshOnFocus);
  document.addEventListener("visibilitychange", refreshOnVisible);
  if (devicesApi !== null) {
    devicesTimer = setInterval(() => {
      void refreshDevices();
    }, ALARM_POLL_SLOW_MS);
  }
  armPoll();
  void refresh(true);

  return {
    handleMessage: (raw: string): void => {
      if (stopped) return;
      const live = parseLiveAlarm(raw);
      if (live === null) return;
      activity.recordFire({ id: live.id, kind: live.kind, node: live.node, occurred_at: live.ts, state: "fired" });
      paintBanner();
      appliedStatusGen = statusGen;
      refreshActivity();
    },
    refresh,
    setDevices: (next: Record<string, DeviceInfo>): void => {
      if (stopped) return;
      devices = next;
      if (lastSettings !== null && !settingsDirty) renderSensors(lastSettings);
      paintBanner();
    },
    onReconnect: (): void => {
      if (stopped) return;
      beginRecovery();
      void refreshStatus();
    },
    dispose: revoke,
  };
}
