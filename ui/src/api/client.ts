import { AlarmAccessError, type AlarmRateLimit } from "../alarm";
import type {
  AlarmAckAllResult,
  AlarmAckResult,
  AlarmDevicesPage,
  AlarmOwnDevicesPage,
  AlarmDeviceUnenrollResult,
  AlarmEventsPage,
  AlarmMemberLeaveOutResult,
  AlarmPresenceHistory,
  AlarmPresenceHistoryConsent,
  AlarmModeResult,
  AlarmSettings,
  AlarmSettingsRequest,
  AlarmSettingsResult,
  AlarmStatus,
  AuditEvent,
  ControlOp,
  ControlResult,
  DbStats,
  Discovery,
  AssistantDevices,
  InactiveDevices,
  NamePayload,
  NameResult,
  Rf433Device,
  Rule,
  RuleResult,
  SceneOp,
  SceneResult,
  UserAccount,
  UserSettings,
} from "./types";
import { t } from "../i18n";
import type { GrantSelection, UserGrants } from "../grant_editor";
import type { InactiveOutcome, InactiveTarget } from "../inactive";

/**
 * The API root, derived from the page URL so it works at any mount point.
 *
 * The JSON API lives at `<prefix>/api/`. The app may be served at the root
 * (`hestia.klatt.ie/` or `host/hestia/`) or — as a retired alias — at `…/ui/`.
 * So resolve relative to the page's directory, dropping a trailing `ui/`
 * segment: correct for a bare host root (`/api/`), a reverse-proxy subpath
 * (`/hestia/api/`), AND the legacy `…/ui/` mount (`…/api/`). A fixed `../api/`
 * would break at the root — it drops the proxy prefix. Pure (takes the page
 * href) so it is unit-testable.
 */
export function apiBase(pageHref: string): URL {
  const dir = new URL(".", pageHref); // the page's directory (drops any filename)
  return dir.pathname.endsWith("/ui/") ? new URL("../api/", dir) : new URL("api/", dir);
}

const CONTRACT_HEADER = "X-Hestia-Contract-Version";
export const DISCOVERY_CONTRACT_VERSION = "0.137.0";
/** SSE + alarm HTTP opt-in. Alarm frames are omitted below this version. */
export const ALARM_CONTRACT_VERSION = "0.90.0";
/** Alarm settings with silent_device_threshold_s, plus the presence-device list and unenroll. */
export const ALARM_DEVICES_CONTRACT_VERSION = "0.94.0";
const ALARM_ACK_ALL_CONTRACT_VERSION = "0.103.0";
/** The version of each automation, for `expected_version`. */
const AUTOMATION_VERSION_CONTRACT_VERSION = "0.123.0";
/** Why Auto mode is idle and whom it doesn't count (alarm status), and leaving a member out. */
export const ALARM_MEMBERS_CONTRACT_VERSION = "0.104.0";
const PRESENCE_HISTORY_CONTRACT_VERSION = "0.106.0";
/** When each presence device's credential ends, and the journal rows of the warnings about it. */
const ALARM_CREDENTIAL_CONTRACT_VERSION = "0.107.0";
/** Members without system.manage_users may read their own phones from GET /api/alarm/devices (#555). */
export const ALARM_OWN_DEVICES_CONTRACT_VERSION = "0.128.0";
/** Optional multi_channel flag on GET/POST /api/assistant-devices (#597). */
export const ASSISTANT_MULTI_CHANNEL_CONTRACT_VERSION = "0.132.0";
/** Optional 3-state channel_mode on GET/POST /api/assistant-devices (#769). */
export const ASSISTANT_CHANNELS_CONTRACT_VERSION = "0.143.0";
export type AssistantChannelMode = "one" | "two" | "unknown";
/** Optional klima.aliases on GET /api/inactive-devices when HESTIA_KLIMA_IR_ALIASES is configured. */
const INACTIVE_KLIMA_ALIASES_CONTRACT_VERSION = "0.108.0";

/** Resolve an API path (e.g. "discovery", "events") against the page-derived base. */
export function apiUrl(path: string): URL {
  return new URL(path, apiBase(document.baseURI));
}

/** Resolve `/api/events` with the negotiated contract version query parameter (browser EventSource
 *  cannot send custom headers; pre-0.62.0 servers ignore unknown query parameters). */
export function eventsUrl(): URL {
  const target = apiUrl("events");
  target.searchParams.set("contract_version", ALARM_CONTRACT_VERSION);
  return target;
}

/**
 * GET `/api/discovery`; `null` on ANY load failure — a non-2xx response, a
 * rejected fetch (offline / network error) or an invalid-JSON body. Callers
 * treat `null` as "show the failed-load status"; never letting this reject
 * keeps `void refresh()` from becoming an unhandled rejection and lets Refresh
 * recover once connectivity returns.
 */
export async function fetchDiscovery(): Promise<Discovery | null> {
  try {
    let response = await fetch(apiUrl("discovery"), {
      headers: { [CONTRACT_HEADER]: DISCOVERY_CONTRACT_VERSION },
    });
    if (response.status === 400) {
      const body = await readJsonBody(response);
      if (body.error !== "contract_version_invalid") return null;
      response = await fetch(apiUrl("discovery"));
    }
    return response.ok ? ((await response.json()) as Discovery) : null;
  } catch {
    return null;
  }
}

async function readJsonBody(response: Response): Promise<{ ok?: boolean; error?: string }> {
  try {
    return (await response.json()) as { ok?: boolean; error?: string };
  } catch {
    return {}; // non-JSON / empty body
  }
}

/**
 * POST `/api/control` with one allowlisted device op. Never rejects: a
 * non-2xx, a `{ok:false}` body, a malformed body or a network error all map to
 * `{ ok:false, error }` so the caller can surface a status without try/catch.
 */
export async function postControl(op: ControlOp): Promise<ControlResult> {
  try {
    const response = await fetch(apiUrl("control"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(op),
    });
    const body = await readJsonBody(response);
    if (response.ok && body.ok === true) return { ok: true };
    return { ok: false, error: body.error ?? t("rule.error", { status: response.status }) };
  } catch {
    return { ok: false, error: t("rule.errGeneric") };
  }
}

/** POST `/api/ir` to transmit a saved Flipper signal (`{file, button}`); normalised like postControl. */
export async function postIr(file: string, button: string): Promise<ControlResult> {
  try {
    const response = await fetch(apiUrl("ir"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ file, button }),
    });
    const body = await readJsonBody(response);
    if (response.ok && body.ok === true) return { ok: true };
    return { ok: false, error: body.error ?? t("rule.error", { status: response.status }) };
  } catch {
    return { ok: false, error: t("rule.errGeneric") };
  }
}

/**
 * POST `/api/name` to set a node's label/room, confirm its type, or label a
 * multi-gang endpoint. Returns the raw response body so a failure can be shown
 * verbatim; never rejects (network error → `{ok:false, status:0}`). A success
 * makes the server publish `discovery_changed`, so the SSE stream re-syncs the
 * row — no manual refresh needed here.
 */
export async function postName(payload: NamePayload): Promise<NameResult> {
  try {
    const response = await fetch(apiUrl("name"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    return { ok: response.ok, status: response.status, body: await response.text() };
  } catch {
    return { ok: false, status: 0, body: t("rule.errGeneric") };
  }
}

/** GET `/api/automations`; the rule list, or `null` on any load failure. */
export async function fetchAutomations(): Promise<Rule[] | null> {
  try {
    const response = await fetch(apiUrl("automations"), {
      headers: { [CONTRACT_HEADER]: AUTOMATION_VERSION_CONTRACT_VERSION },
    });
    if (!response.ok) return null;
    const data = (await response.json()) as { automations?: Rule[] };
    return data.automations ?? [];
  } catch {
    return null;
  }
}

/** GET `/api/audit`; the audit event list, or `null` on any load failure. */
export async function fetchAudit(): Promise<AuditEvent[] | null> {
  try {
    const response = await fetch(apiUrl("audit"), { headers: { [CONTRACT_HEADER]: ALARM_CREDENTIAL_CONTRACT_VERSION } });
    if (!response.ok) return null;
    const data = (await response.json()) as { events?: AuditEvent[] };
    return data.events ?? [];
  } catch {
    return null;
  }
}

/** GET `/api/rf433`; discovered 433 MHz devices, or `null` on any load failure. */
export async function fetchRf433(): Promise<Rf433Device[] | null> {
  try {
    const response = await fetch(apiUrl("rf433"));
    if (!response.ok) return null;
    const data = (await response.json()) as { devices?: Rf433Device[] };
    return data.devices ?? [];
  } catch {
    return null;
  }
}

/** GET `/api/db/stats`; SQLite file size + table counts, or `null` on any load failure. */
export async function fetchDbStats(): Promise<DbStats | null> {
  try {
    const response = await fetch(apiUrl("db/stats"));
    return response.ok ? ((await response.json()) as DbStats) : null;
  } catch {
    return null;
  }
}

/** GET `/api/settings`; the server-persisted user settings, or `null` on any load failure. */
export async function fetchSettings(): Promise<UserSettings | null> {
  try {
    const response = await fetch(apiUrl("settings"));
    return response.ok ? ((await response.json()) as UserSettings) : null;
  } catch {
    return null;
  }
}

/** POST `/api/settings` to best-effort sync local-first user settings to the server. */
export async function saveSettings(settings: Partial<UserSettings>): Promise<boolean> {
  try {
    const response = await fetch(apiUrl("settings"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(settings),
    });
    return response.ok;
  } catch {
    return false;
  }
}

/** GET `/api/rooms/icons`; the shared room→emoji map, or `null` on any load failure. */
export async function fetchRoomIcons(): Promise<Record<string, string> | null> {
  try {
    const response = await fetch(apiUrl("rooms/icons"));
    return response.ok ? ((await response.json()) as Record<string, string>) : null;
  } catch {
    return null;
  }
}

/** POST `/api/rooms/icons` to set or clear one shared room emoji. */
export async function saveRoomIcon(room: string, icon: string): Promise<boolean> {
  try {
    const response = await fetch(apiUrl("rooms/icons"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ room, icon }),
    });
    return response.ok;
  } catch {
    return false;
  }
}

/** What is opted out of the house-wide "all" sweeps: whole nodes + single gangs (node → gang set). */
export interface WholeHomeState {
  excludedNodes: Set<number>;
  excludedEndpoints: Map<number, Set<number>>;
}

/** GET `/api/whole-home`; the whole-home opt-out config, or `null` on failure. */
export async function fetchWholeHome(): Promise<WholeHomeState | null> {
  try {
    const response = await fetch(apiUrl("whole-home"));
    if (!response.ok) return null;
    const data = (await response.json()) as {
      excluded_nodes?: number[];
      excluded_endpoints?: Record<string, number[]>;
    };
    return {
      excludedNodes: new Set(data.excluded_nodes ?? []),
      excludedEndpoints: new Map(
        Object.entries(data.excluded_endpoints ?? {}).map(([node, eps]) => [Number(node), new Set(eps)]),
      ),
    };
  } catch {
    return null;
  }
}

/** POST `/api/whole-home` to opt one device — or, with `ep`, one GANG of a multi-gang switch — in
 *  (`exclude=false`) / out (`true`) of the "all" sweeps. */
export async function setWholeHomeExclude(node: number, exclude: boolean, ep?: number): Promise<boolean> {
  try {
    const response = await fetch(apiUrl("whole-home"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(ep === undefined ? { node, exclude } : { node, exclude, ep }),
    });
    return response.ok;
  } catch {
    return false;
  }
}

/** GET `/api/inactive-devices`; what discovery leaves out, or `null` on failure. */
export async function fetchInactive(): Promise<InactiveDevices | null> {
  try {
    let response = await fetch(apiUrl("inactive-devices"), {
      headers: { [CONTRACT_HEADER]: INACTIVE_KLIMA_ALIASES_CONTRACT_VERSION },
    });
    if (response.status === 400) {
      const body = await readJsonBody(response);
      if (body.error !== "contract_version_invalid") return null;
      response = await fetch(apiUrl("inactive-devices"));
    }
    return response.ok ? ((await response.json()) as InactiveDevices) : null;
  } catch {
    return null;
  }
}

/** POST `/api/inactive-devices`. `alarm` = refused, because the alarm uses this sensor. */
export async function setInactive(target: InactiveTarget, inactive: boolean): Promise<InactiveOutcome> {
  try {
    const response = await fetch(apiUrl("inactive-devices"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target, inactive }),
    });
    if (response.ok) return "ok";
    const body = (await response.json()) as { error?: string };
    return body.error === "alarm_sensor_in_use" ? "alarm" : "failed";
  } catch {
    return "failed";
  }
}

/** GET `/api/assistant-devices`; what an admin may allow assistants to control, or `null` on failure. */
export async function fetchAssistantDevices(): Promise<AssistantDevices | null> {
  try {
    let response = await fetch(apiUrl("assistant-devices"), {
      headers: { [CONTRACT_HEADER]: ASSISTANT_CHANNELS_CONTRACT_VERSION },
    });
    if (response.status === 400) {
      const body = await readJsonBody(response);
      if (body.error !== "contract_version_invalid") return null;
      response = await fetch(apiUrl("assistant-devices"), {
        headers: { [CONTRACT_HEADER]: ASSISTANT_MULTI_CHANNEL_CONTRACT_VERSION },
      });
    }
    return response.ok ? ((await response.json()) as AssistantDevices) : null;
  } catch {
    return null;
  }
}

/** POST `/api/assistant-devices`. `alarm` = refused, because the alarm uses this device. */
export async function setAssistantDevice(target: InactiveTarget, allowed: boolean): Promise<InactiveOutcome> {
  try {
    const response = await fetch(apiUrl("assistant-devices"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target, allowed }),
    });
    if (response.ok) return "ok";
    const body = (await response.json()) as { error?: string };
    return body.error === "alarm_sensor_in_use" ? "alarm" : "failed";
  } catch {
    return "failed";
  }
}

/** POST `/api/assistant-devices` (`multi_channel`, contract 0.132.0). */
export async function setAssistantMultiChannel(target: number, multi_channel: boolean): Promise<InactiveOutcome> {
  try {
    const response = await fetch(apiUrl("assistant-devices"), {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        [CONTRACT_HEADER]: ASSISTANT_MULTI_CHANNEL_CONTRACT_VERSION,
      },
      body: JSON.stringify({ target, multi_channel }),
    });
    return response.ok ? "ok" : "failed";
  } catch {
    return "failed";
  }
}

/** POST `/api/assistant-devices` (`channel_mode`, contract 0.143.0). */
export async function setAssistantChannelMode(
  target: number,
  channel_mode: AssistantChannelMode,
): Promise<InactiveOutcome> {
  try {
    const response = await fetch(apiUrl("assistant-devices"), {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        [CONTRACT_HEADER]: ASSISTANT_CHANNELS_CONTRACT_VERSION,
      },
      body: JSON.stringify({ target, channel_mode }),
    });
    return response.ok ? "ok" : "failed";
  } catch {
    return "failed";
  }
}

/** POST `/api/scene` to run a house-wide scene; `null` on any load/send failure. `value` is the wire
 *  `cover` position 0-99 for the `blinds_set` op (the whole-home slider; the UI applies its perceptual
 *  blind-scale curve before sending) and is omitted for the other scenes. */
export async function postScene(op: SceneOp, value?: number): Promise<SceneResult | null> {
  try {
    const response = await fetch(apiUrl("scene"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(value === undefined ? { op } : { op, value }),
    });
    return response.ok ? ((await response.json()) as SceneResult) : null;
  } catch {
    return null;
  }
}

async function postRuleJson(path: string, payload: unknown): Promise<RuleResult> {
  try {
    const response = await fetch(apiUrl(path), {
      method: "POST",
      headers: { "Content-Type": "application/json", [CONTRACT_HEADER]: AUTOMATION_VERSION_CONTRACT_VERSION },
      body: JSON.stringify(payload),
    });
    let body: RuleResult["body"] = null;
    try {
      body = (await response.json()) as RuleResult["body"];
    } catch {
      /* empty / non-JSON body (e.g. 503/504) */
    }
    return { ok: response.ok, status: response.status, body };
  } catch {
    return { ok: false, status: 0, body: null };
  }
}

/** POST `/api/automations` to save a rule (server-side `Rule.from_dict` validates). */
export function postRule(payload: unknown): Promise<RuleResult> {
  return postRuleJson("automations", payload);
}

/** POST `/api/automations/delete` to remove a rule by id, but only if it still has the given version. */
export function deleteRule(id: string, version?: string): Promise<RuleResult> {
  return postRuleJson("automations/delete", version === undefined ? { id } : { id, expected_version: version });
}

export interface WhoAmI {
  user: string | null; // the logged-in username, or null when auth is disabled
  role: string | null; // the RBAC role (admin|operator|viewer), or null when auth is disabled
}

/**
 * GET `/api/whoami`: `{user, role}` on 200 (both null when auth is off), or `null` on 401 / any failure.
 * The app uses `null` as "not logged in → show the login form"; a null role means "auth off → full access".
 */
export async function whoami(): Promise<WhoAmI | null> {
  try {
    const response = await fetch(apiUrl("whoami"));
    return response.ok ? ((await response.json()) as WhoAmI) : null;
  } catch {
    return null;
  }
}

/** POST `/api/login`; `true` on success (the response sets the session cookie). Never rejects. */
export async function login(user: string, password: string): Promise<boolean> {
  try {
    const response = await fetch(apiUrl("login"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ user, password }),
    });
    return response.ok;
  } catch {
    return false;
  }
}

/**
 * POST `/api/logout` (revokes the session server-side and clears the cookie). `true` only when the
 * server confirmed the logout; on a 503 `logout_unavailable` (or any other failure) the cookie is kept
 * and the session is still valid, so the caller must stay signed in and show an error. Never rejects.
 */
export async function logout(): Promise<boolean> {
  try {
    const response = await fetch(apiUrl("logout"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    return response.ok;
  } catch {
    return false;
  }
}

// ---- user management (#PR-D) ---------------------------------------------

/** The outcome of a user-management mutation: success, or a server-supplied error string (English) we
 *  surface only as a fallback — the UI validates the common cases client-side with localized text. */
export interface MutationResult {
  ok: boolean;
  error: string | null;
}

async function postUser(path: string, payload: unknown): Promise<MutationResult> {
  try {
    const response = await fetch(apiUrl(path), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (response.ok) return { ok: true, error: null };
    let error: string | null = null;
    try {
      const body = (await response.json()) as { error?: unknown };
      if (typeof body.error === "string") error = body.error;
    } catch {
      /* non-JSON error body */
    }
    return { ok: false, error };
  } catch {
    return { ok: false, error: null };
  }
}

/** POST `/api/me/password` — the signed-in user changes their OWN password (server verifies current). */
export function changeOwnPassword(current: string, newPassword: string): Promise<MutationResult> {
  return postUser("me/password", { current, new: newPassword });
}

/** GET `/api/users` (admin) — every account's metadata (no hashes), or `null` on 401 / any failure. */
export async function fetchUsers(): Promise<UserAccount[] | null> {
  try {
    const response = await fetch(apiUrl("users"));
    if (!response.ok) return null;
    const body = (await response.json()) as { users?: unknown };
    return Array.isArray(body.users) ? (body.users as UserAccount[]) : null;
  } catch {
    return null;
  }
}

/** GET `/api/users/grants` — direct and effective catalog grants for one account. */
export async function fetchUserGrants(username: string): Promise<UserGrants | null> {
  try {
    const response = await fetch(apiUrl(`users/grants?username=${encodeURIComponent(username)}`));
    if (!response.ok) return null;
    return (await response.json()) as UserGrants;
  } catch {
    return null;
  }
}

/** POST `/api/users/grants` — replace direct grants, activating the custom catalog on the first edit. */
export function saveUserGrants(username: string, grants: GrantSelection[]): Promise<MutationResult> {
  return postUser("users/grants", { username, grants });
}

/** POST `/api/users` (admin) — create a new account. */
export function addUser(username: string, password: string, role: string): Promise<MutationResult> {
  return postUser("users", { username, password, role });
}

/** POST `/api/users/role` (admin) — change another user's role. */
export function setUserRole(username: string, role: string): Promise<MutationResult> {
  return postUser("users/role", { username, role });
}

/** POST `/api/users/disabled` (admin) — enable/disable another account. */
export function setUserDisabled(username: string, disabled: boolean): Promise<MutationResult> {
  return postUser("users/disabled", { username, disabled });
}

/** POST `/api/users/reset-password` (admin) — set a new password for another user. */
export function resetUserPassword(username: string, newPassword: string): Promise<MutationResult> {
  return postUser("users/reset-password", { username, new: newPassword });
}

function throwIfAlarmDenied(response: Response): void {
  if (response.status === 401 || response.status === 403) {
    throw new AlarmAccessError(response.status);
  }
}

async function alarmGet<T>(path: string, version: string = ALARM_CONTRACT_VERSION): Promise<T | null> {
  try {
    const response = await fetch(apiUrl(path), { headers: { [CONTRACT_HEADER]: version } });
    throwIfAlarmDenied(response);
    return response.ok ? ((await response.json()) as T) : null;
  } catch (err) {
    if (err instanceof AlarmAccessError) throw err;
    return null;
  }
}

function sendAlarmMutation(
  path: string, method: "PUT" | "POST", body: unknown, version: string = ALARM_CONTRACT_VERSION,
): Promise<Response> {
  return fetch(apiUrl(path), {
    method,
    headers: { "Content-Type": "application/json", [CONTRACT_HEADER]: version },
    body: JSON.stringify(body),
  });
}

async function alarmMutate<T>(
  path: string, method: "PUT" | "POST", body: unknown, version?: string,
): Promise<T | null> {
  try {
    const response = await sendAlarmMutation(path, method, body, version);
    return response.ok ? ((await response.json()) as T) : null;
  } catch {
    return null;
  }
}

/** GET `/api/alarm/status` — occupancy, mode, last event. */
export function fetchAlarmStatus(): Promise<AlarmStatus | null> {
  return alarmGet<AlarmStatus>("alarm/status", ALARM_MEMBERS_CONTRACT_VERSION);
}

/** PUT `/api/alarm/mode` — auto / armed / disarmed. */
export function setAlarmMode(mode: "auto" | "armed" | "disarmed"): Promise<AlarmModeResult | null> {
  return alarmMutate<AlarmModeResult>("alarm/mode", "PUT", { mode });
}

/** GET `/api/alarm/settings`. */
export function fetchAlarmSettings(): Promise<AlarmSettings | null> {
  return alarmGet<AlarmSettings>("alarm/settings", ALARM_DEVICES_CONTRACT_VERSION);
}

/** PUT `/api/alarm/settings` — partial on the wire; the UI sends the full form. */
export function saveAlarmSettings(body: AlarmSettingsRequest): Promise<AlarmSettingsResult | null> {
  return alarmMutate<AlarmSettingsResult>("alarm/settings", "PUT", body, ALARM_DEVICES_CONTRACT_VERSION);
}

/** GET `/api/alarm/devices` — full list for managers, own phones only for members from 0.128.0. */
export function fetchAlarmDevices(): Promise<AlarmDevicesPage | AlarmOwnDevicesPage | null> {
  return alarmGet<AlarmDevicesPage | AlarmOwnDevicesPage>("alarm/devices", ALARM_OWN_DEVICES_CONTRACT_VERSION);
}

/** POST `/api/alarm/devices/unenroll` — remove a device from the presence quorum. */
export function unenrollAlarmDevice(deviceId: string): Promise<AlarmDeviceUnenrollResult | null> {
  return alarmMutate<AlarmDeviceUnenrollResult>(
    "alarm/devices/unenroll", "POST", { device_id: deviceId }, ALARM_DEVICES_CONTRACT_VERSION,
  );
}

/** POST `/api/alarm/members/leave-out` — let Auto arm without a member, or take that back. */
export function leaveAlarmMemberOut(username: string, leftOut: boolean): Promise<AlarmMemberLeaveOutResult | null> {
  return alarmMutate<AlarmMemberLeaveOutResult>(
    "alarm/members/leave-out", "POST", { username, left_out: leftOut }, ALARM_MEMBERS_CONTRACT_VERSION,
  );
}

/** GET `/api/alarm/presence/history` — the last 7 days, for those who agreed to it. */
export function fetchPresenceHistory(): Promise<AlarmPresenceHistory | null> {
  return alarmGet<AlarmPresenceHistory>("alarm/presence/history", PRESENCE_HISTORY_CONTRACT_VERSION);
}

/** PUT or DELETE `/api/alarm/presence/history/consent` — the signed-in person agrees, or deletes their history. */
export async function setPresenceHistoryConsent(accepted: boolean): Promise<AlarmPresenceHistoryConsent | null> {
  try {
    const response = await fetch(apiUrl("alarm/presence/history/consent"), {
      method: accepted ? "PUT" : "DELETE",
      headers: { [CONTRACT_HEADER]: PRESENCE_HISTORY_CONTRACT_VERSION },
    });
    return response.ok ? ((await response.json()) as AlarmPresenceHistoryConsent) : null;
  } catch {
    return null;
  }
}

/** GET `/api/alarm/events` — newest-first page. */
export async function fetchAlarmEvents(limit = 20, cursor?: string): Promise<AlarmEventsPage | null> {
  try {
    const target = apiUrl("alarm/events");
    target.searchParams.set("limit", String(limit));
    if (cursor !== undefined && cursor !== "") target.searchParams.set("cursor", cursor);
    const response = await fetch(target, { headers: { [CONTRACT_HEADER]: ALARM_ACK_ALL_CONTRACT_VERSION } });
    throwIfAlarmDenied(response);
    return response.ok ? ((await response.json()) as AlarmEventsPage) : null;
  } catch (err) {
    if (err instanceof AlarmAccessError) throw err;
    return null;
  }
}

/** POST `/api/alarm/events/ack` — fired events only. */
export function ackAlarmEvent(id: string): Promise<AlarmAckResult | AlarmRateLimit | null> {
  return alarmAcknowledge<AlarmAckResult>("alarm/events/ack", { id });
}

export function ackAllAlarmEvents(through: string): Promise<AlarmAckAllResult | AlarmRateLimit | null> {
  return alarmAcknowledge<AlarmAckAllResult>("alarm/events/ack-all", { through }, ALARM_ACK_ALL_CONTRACT_VERSION);
}

async function alarmAcknowledge<T>(path: string, body: unknown, version?: string): Promise<T | AlarmRateLimit | null> {
  try {
    const response = await sendAlarmMutation(path, "POST", body, version);
    if (response.status === 429) {
      const retry = response.headers.get("Retry-After");
      const seconds = retry !== null && /^\d+$/.test(retry) ? Number(retry) : NaN;
      return { retryAfter: Number.isSafeInteger(seconds) ? seconds : null };
    }
    return response.ok ? ((await response.json()) as T) : null;
  } catch {
    return null;
  }
}
