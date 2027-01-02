/** Automation rules in plain words, for the list of rules and the names in the rule form. */
import type { DeviceInfo, Rule, RuleAction, Trigger } from "./api/types";
import { currentLocale, t } from "./i18n";
import { tempScale } from "./prefs";
import { coverPercent } from "./render/cover";
import { channelLabel, deviceLabel } from "./render/devices";

export type Devices = Record<string, DeviceInfo>;

type Fields = Record<string, unknown>;

const OPERATORS: Record<string, string> = { eq: "=", ne: "≠", gt: ">", ge: "≥", lt: "<", le: "≤" };

/** Localized Mon..Sun short weekday names (backend order: Mon=0..Sun=6).
 *  2024-01-01 is a Monday; format it + the next 6 days in the app's locale. */
export function dayNames(): string[] {
  // timeZone:"UTC" so a UTC-midnight date formats on its OWN day — without it a west-of-UTC browser
  // would render the previous weekday, shifting every label off-by-one against the Mon=0..Sun=6 index.
  const fmt = new Intl.DateTimeFormat(currentLocale(), { weekday: "short", timeZone: "UTC" });
  return Array.from({ length: 7 }, (_, i) => fmt.format(new Date(Date.UTC(2024, 0, 1 + i))));
}

/** Localized label for a household state (`occupied` | `empty` | `any`); an unknown one stays as it is. */
export function householdStateLabel(state: string): string {
  switch (state) {
    case "occupied":
      return t("rule.householdState.occupied");
    case "empty":
      return t("rule.householdState.empty");
    case "any":
      return t("rule.householdState.any");
    default:
      return state;
  }
}

export function sunEventLabel(event: string): string {
  if (event === "sunrise") return t("rule.sun.sunrise");
  return event === "sunset" ? t("rule.sun.sunset") : event;
}

function triggerTypeText(type: string): string {
  switch (type) {
    case "scene":
      return t("audit.action.scene");
    case "state":
      return t("rule.trig.state");
    case "time":
      return t("budget.receipts.time");
    case "sun":
      return `${t("rule.sun.sunrise")} / ${t("rule.sun.sunset")}`;
    case "presence":
      return "MAC (Wi-Fi)"; // only for a saved rule: a phone in the DHCP lease file
    case "household":
      return `${t("rule.householdState.occupied")} / ${t("rule.householdState.empty")}`;
    default:
      return type;
  }
}

/** The name of a trigger type in the form, while `<option value>` stays the wire token. */
export function triggerTypeLabel(type: string): string {
  const text = triggerTypeText(type);
  return text.charAt(0).toLocaleUpperCase(currentLocale()) + text.slice(1);
}

/** A device by its name, or by its node number while it has none or isn't known. */
function deviceText(node: number, endpoint: unknown, devices: Devices): string {
  const id = String(node);
  const info = Object.hasOwn(devices, id) ? devices[id] : undefined;
  if (typeof endpoint !== "number") {
    return info === undefined ? `${t("tbl.node")} ${id}` : deviceLabel(id, info);
  }
  const ep = String(endpoint);
  if (info === undefined) return `${t("tbl.node")} ${id}${t("auto.trig.gang", { ep })}`;
  const name = info.endpoint_names?.[ep]?.trim() ?? "";
  return name === "" ? channelLabel(id, info, ep) : `${deviceLabel(id, info)}, ${name}`;
}

function daysText(days: unknown): string {
  if (!Array.isArray(days)) return "";
  const names = dayNames();
  return ` (${days.map((day) => names[day as number] ?? String(day)).join(", ")})`;
}

const onOffText = (on: boolean): string => t(on ? "ctl.on" : "ctl.off");

/** A temperature as the rule has it, in °C like in the form: another scale would need rounding. */
const degreesText = (celsius: number): string => `${String(celsius)}°${tempScale() === "C" ? "" : "C"}`;

/** A yes/no state in words: on, open, motion. `null` for everything else. */
function binaryText(field: string, value: unknown): string | null {
  if (field === "door") {
    if (value === "open") return t("state.open");
    return value === "closed" ? t("state.closed") : null;
  }
  if (typeof value !== "boolean") return null;
  if (field === "motion") return t(value ? "state.motion" : "state.noMotion");
  return field === "switch" || field === "thermostat_on" ? onOffText(value) : null;
}

function comparisonText(field: string, op: string, value: unknown): string {
  if (op === "eq" || op === "ne") {
    const text = binaryText(field, value);
    // "≠ On" isn't "Off": it also holds while the device has not reported anything yet.
    if (text !== null) return op === "ne" ? `≠ ${text}` : text;
  }
  const degrees = field === "temperature" || field === "setpoint";
  let label = field;
  if (field === "temperature") label = t("user.temperature");
  if (field === "setpoint") label = t("audit.action.setpoint");
  return `${label} ${OPERATORS[op] ?? op} ${degrees && typeof value === "number" ? degreesText(value) : String(value)}`;
}

function predicateText(p: Fields, devices: Devices): string {
  const compared = comparisonText(String(p.field), String(p.op), p.value);
  return typeof p.node !== "number" ? compared : `${deviceText(p.node, p.endpoint, devices)}: ${compared}`;
}

/** What starts the rule. The rule is cast from JSON, so an unknown future type shows its raw name. */
export function triggerText(trigger: Trigger, devices: Devices): string {
  switch (trigger.type) {
    case "scene":
      return `${deviceText(trigger.node, undefined, devices)}: ${t("audit.action.scene")} ${String(trigger.scene_id)}`;
    case "state":
      return predicateText(trigger, devices);
    case "time":
      return t("auto.trig.time", { time: trigger.at, days: daysText(trigger.days) });
    case "sun": {
      const offset = trigger.offset_min;
      const shift = offset === 0 ? "" : ` ${offset > 0 ? "+" : "−"}${String(Math.abs(offset))} min`;
      return `${sunEventLabel(trigger.event)}${shift}${daysText(trigger.days)}`;
    }
    case "presence":
      return `${trigger.mac} ${trigger.event}`;
    case "cron":
      return t("auto.trig.cron", { expr: trigger.expr });
    case "household":
      return householdStateLabel(trigger.state);
    default:
      return (trigger as { type: string }).type;
  }
}

/** Like a trigger, a condition of an unknown future type shows its raw name; a state comparison has no type. */
function conditionText(c: Fields, devices: Devices): string {
  switch (c.type ?? "state") {
    case "state":
      return predicateText(c, devices);
    case "time_window":
      return `${String(c.start)}–${String(c.end)}${daysText(c.days)}`;
    case "household":
      return householdStateLabel(String(c.state));
    default:
      return String(c.type);
  }
}

/** All conditions must hold; `—` when there are none. */
export function conditionsText(conditions: Rule["conditions"], devices: Devices): string {
  return conditions.length === 0 ? "—" : conditions.map((c) => conditionText(c, devices)).join(" · ");
}

/** The server saves the parameters of an action unchecked. Its command takes a whole number from 0 to `max`. */
const fits = (value: unknown, max: number): value is number =>
  typeof value === "number" && Number.isInteger(value) && value >= 0 && value <= max;

function coverText(value: number): string {
  if (value === 99) return t("state.raised");
  return value === 0 ? t("state.lowered") : `${String(coverPercent(value))}%`;
}

function levelText(value: number): string {
  if (value === 99) return t("ctl.on");
  return value === 0 ? t("ctl.off") : `${String(value)}%`;
}

/** The setpoint as the server sends it: in tenths of a degree, where Python rounds a half to the even number. */
function setpointTenths(celsius: number): number {
  const exact = celsius * 10;
  const rounded = Math.round(exact);
  return rounded - exact === 0.5 && rounded % 2 !== 0 ? rounded - 1 : rounded;
}

function setpointText(celsius: number): string | null {
  const tenths = setpointTenths(celsius);
  return fits(tenths, 0xffff) ? degreesText(tenths / 10) : null; // the command has two bytes for it
}

/** The new state an action sets, or `null` when it can't be told in words. */
function actionValue(action: RuleAction): string | null {
  const { on, celsius, value } = action;
  switch (action.op) {
    case "switch":
    case "thermostat_power":
      return typeof on === "boolean" ? onOffText(on) : null;
    case "thermostat":
      return typeof celsius === "number" ? setpointText(celsius) : null;
    case "cover":
      return fits(value, 99) ? coverText(value) : null;
    case "level":
      return fits(value, 99) ? levelText(value) : null;
    default:
      return null;
  }
}

function lightsText(channels: unknown, devices: Devices): string | null {
  if (!Array.isArray(channels) || channels.length === 0) return null;
  const parts: string[] = [];
  for (const pair of channels) {
    if (!Array.isArray(pair) || pair.length !== 2) return null;
    const [node, value] = pair as [unknown, unknown];
    if (!fits(node, 0xff) || !fits(value, 99)) return null;
    parts.push(`${deviceText(node, undefined, devices)}: ${levelText(value)}`);
  }
  return parts.join(" · ");
}

function actionText(action: RuleAction, devices: Devices): string {
  if (action.op === "ir" && typeof action.button === "string") return `${t("audit.action.ir")}: ${action.button}`;
  if (action.op === "lights") return lightsText(action.channels, devices) ?? action.op;
  const value = actionValue(action);
  // Only a switch has channels, the other commands ignore this field. No channel means the whole device.
  const endpoint = action.op === "switch" ? action.endpoint ?? null : null;
  if (value === null || !fits(action.node, 0xff) || !(endpoint === null || fits(endpoint, 0xff))) return action.op;
  return `${deviceText(action.node, endpoint, devices)}: ${value}`;
}

/** Which device the rule changes, and to what. */
export function actionsText(actions: Rule["actions"], devices: Devices): string {
  return actions.map((action) => actionText(action, devices)).join(" · ");
}
