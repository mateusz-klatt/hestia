/** Automation rules in plain words, for the list of rules and the names in the rule form. */
import type { DeviceInfo, Rule, RuleAction, Trigger } from "./api/types";
import { currentLocale, t } from "./i18n";
import { coverPercent } from "./render/cover";
import { channelLabel, deviceLabel } from "./render/devices";
import { fmtTemp } from "./render/format";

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
    const text = binaryText(field, op === "ne" && typeof value === "boolean" ? !value : value);
    if (text !== null) return op === "ne" && typeof value !== "boolean" ? `≠ ${text}` : text;
  }
  const degrees = field === "temperature" || field === "setpoint";
  let label = field;
  if (field === "temperature") label = t("user.temperature");
  if (field === "setpoint") label = t("audit.action.setpoint");
  return `${label} ${OPERATORS[op] ?? op} ${degrees && typeof value === "number" ? fmtTemp(value) : String(value)}`;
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

/** All conditions must hold; `—` when there are none. */
export function conditionsText(conditions: Rule["conditions"], devices: Devices): string {
  const texts = conditions.map((condition) => {
    const c = condition as Fields;
    if (c.type === "time_window") return `${String(c.start)}–${String(c.end)}${daysText(c.days)}`;
    return c.type === "household" ? householdStateLabel(String(c.state)) : predicateText(c, devices);
  });
  return texts.length === 0 ? "—" : texts.join(" · ");
}

function coverText(value: number): string {
  if (value >= 99) return t("state.raised");
  return value <= 0 ? t("state.lowered") : `${String(coverPercent(value))}%`;
}

function levelText(value: number): string {
  if (value >= 99) return t("ctl.on");
  return value <= 0 ? t("ctl.off") : `${String(value)}%`;
}

/** The new state an action sets, or `null` when it can't be told in words. */
function actionValue(action: RuleAction): string | null {
  if (action.op === "switch" || action.op === "thermostat_power") {
    return typeof action.on === "boolean" ? onOffText(action.on) : null;
  }
  if (action.op === "thermostat") return typeof action.celsius === "number" ? fmtTemp(action.celsius) : null;
  if (typeof action.value !== "number") return null;
  if (action.op === "cover") return coverText(action.value);
  return action.op === "level" ? levelText(action.value) : null;
}

function actionText(action: RuleAction, devices: Devices): string {
  if (action.op === "ir" && typeof action.button === "string") return `${t("audit.action.ir")}: ${action.button}`;
  const value = actionValue(action);
  if (value === null || typeof action.node !== "number") return action.op;
  return `${deviceText(action.node, action.endpoint, devices)}: ${value}`;
}

/** Which device the rule changes, and to what. */
export function actionsText(actions: Rule["actions"], devices: Devices): string {
  return actions.map((action) => actionText(action, devices)).join(" · ");
}
