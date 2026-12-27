import type { DeviceInfo } from "../api/types";
import { t } from "../i18n";
import type { MessageKey } from "../i18n/locales/en";
import { tempScale } from "../prefs";
import { coverPercent } from "./cover";

/** A binary on/off live state as an icon + the localised word (🟢 On / ⚪ Off) — language-neutral
 *  glyph for the wife-friendly view, plus the translated word so it reads in the chosen language. */
export function onOff(on: boolean): string {
  return on ? `🟢 ${t("ctl.on")}` : `⚪ ${t("ctl.off")}`;
}

const TYPE_KEYS: Record<string, MessageKey> = {
  light: "type.light", blind: "type.blind", thermostat: "type.thermostat", plug: "type.plug",
  motion: "type.motion", door: "type.door", water: "type.water", smoke: "type.smoke", unknown: "type.unknown",
};

/** The localised device-type name (light/blind/…); falls back to the raw value for an unmapped type. */
export function typeLabel(type: string): string {
  const key = Object.hasOwn(TYPE_KEYS, type) ? TYPE_KEYS[type] : undefined;
  return key !== undefined ? t(key) : type;
}

function inUserScale(celsius: number, digits: (value: number) => string): string {
  switch (tempScale()) {
    case "F":
      return `${digits((celsius * 9) / 5 + 32)}°F`;
    case "K":
      return `${digits(celsius + 273.15)} K`;
    default:
      return `${digits(celsius)}°`;
  }
}

/**
 * A temperature (sensors report °C) in the user's chosen scale; `—` when null. Celsius keeps the
 * bare "°" (the default convention, so existing displays are unchanged); Fahrenheit / Kelvin show
 * an explicit unit since they're an opt-in.
 */
export function fmtTemp(value: number | null): string {
  return value === null ? "—" : inUserScale(value, (number) => number.toFixed(1));
}

/** The same without rounding, for a temperature that a rule compares with or sets. Twelve digits are more than
 *  anybody enters; they only cut off the error of the conversion (68.35999999999999 for 68.36). */
export function fmtTempExact(celsius: number): string {
  return inUserScale(celsius, (number) => String(Number(number.toPrecision(12))));
}

/** Relative humidity (%RH) → whole percent; `—` when null. */
export function fmtHumidity(value: number | null): string {
  return value === null ? "—" : `${String(Math.round(value))}%`;
}

/** A relative "now / Ns / Nm / Nh ago" age for an epoch-ms instant — localised, shared by the heatmap
 *  rows' "last seen" and the crib/outdoor freshness badges so both read identically in any language. */
export function relAgo(ms: number, now: number = Date.now()): string {
  const s = Math.floor((now - ms) / 1000);
  if (s < 2) return t("time.now");
  if (s < 60) return t("time.secondsAgo", { n: s });
  const m = Math.floor(s / 60);
  if (m < 60) return t("time.minutesAgo", { n: m });
  return t("time.hoursAgo", { n: Math.floor(m / 60) });
}

/** No sample for this long → flag the reading as stale. Generous enough to clear every feeder's cadence
 *  (local 433 ~per-minute, Open-Meteo ~per-10-min, niania ~per-90s) without false alarms, while still
 *  catching a sensor that has gone silent (dead battery / out of range / camera offline). */
const STALE_MS = 15 * 60_000;

/**
 * The freshness (+ optional battery) line under a sensor reading: e.g. `2m ago` (· `🪫 low` when a 433
 * sensor reports a low battery; pass `batteryOk = null` for sensors without a battery flag, e.g. the
 * mains baby-monitor). `warn` is true when the reading is stale OR the battery is low, so the tile can be
 * visually flagged. A sensor that has never sampled (no ts) yields an empty line — the "—" value already
 * says "no reading". `now` is injectable for deterministic tests.
 */
export function freshnessMeta(
  tsIso: string | null,
  batteryOk: boolean | null,
  now: number = Date.now(),
): { text: string; warn: boolean } {
  const parts: string[] = [];
  let stale = false;
  if (tsIso !== null) {
    const ms = Date.parse(tsIso);
    if (!Number.isNaN(ms)) {
      parts.push(relAgo(ms, now));
      stale = now - ms > STALE_MS;
    }
  }
  const low = batteryOk === false;
  if (low) parts.push(`🪫 ${t("dev.battLow")}`);
  return { text: parts.join(" · "), warn: stale || low };
}

/**
 * Battery level (%) for nodes that report one; `—` for mains (no report).
 * A value above 100 is the Z-Wave low-battery sentinel (e.g. 0xff) — show
 * "low" rather than a bogus "255%".
 */
export function battFmt(pct: number | null): string {
  if (pct === null) return "—";
  if (pct > 100) return t("dev.battLow"); // Z-Wave low-battery sentinel (e.g. 0xff) → a word, not "255 %"
  return `${String(pct)}%`;
}

/** True when a reported battery is low (<20 %) or the >100 sentinel. */
export function battLow(pct: number | null): boolean {
  return pct !== null && (pct > 100 || pct < 20);
}

/** Grace after a thermostat SET before its silence counts as "not responding" — must clear the
 *  confirm-debounce (~40 s, Keemple-aligned) + the GET poll round-trip + margin, else ⚠ would flash
 *  in the gap before the confirm poll lands. */
const THERMOSTAT_CONFIRM_GRACE_MS = 50_000;

/**
 * A thermostat is "not responding" when we sent it a command but no device frame has arrived SINCE
 * (the confirm poll went unanswered) and the grace window has passed. In confirm-only mode a healthy
 * idle TRV and a dead one are both silent, so time-alone can't tell them apart — this keys off
 * "commanded, but never heard back", which only a genuinely unreachable device sustains.
 */
export function thermostatNotResponding(info: DeviceInfo, now: number = Date.now()): boolean {
  const cmd = info.thermostat_last_cmd;
  if (cmd === null) return false; // never commanded → nothing to confirm
  const cmdMs = cmd * 1000;
  if (now - cmdMs < THERMOSTAT_CONFIRM_GRACE_MS) return false; // still inside the confirm window
  const seen = info.last_seen === null ? 0 : Date.parse(info.last_seen);
  return !(seen > cmdMs); // a report landed AFTER the command → it responded; otherwise it's silent
}

/**
 * Type-aware live-state ("stan") text. Uses `!== null` throughout so a blind at
 * 0 % or a switch that is `false` still renders — only an unseen field is `—`.
 */
export function stateStr(info: DeviceInfo): string {
  switch (info.type) {
    case "blind":
      if (info.level === null) return "—";
      if (info.level >= 99) return t("state.raised"); // fully open → a word, not "99 %"
      if (info.level <= 0) return t("state.lowered"); // fully closed → a word, not "0 %"
      return `▣ ${String(coverPercent(info.level))}%`; // partially open → the perceptual openness %
    case "thermostat": {
      // measured temp + setpoint in the user's scale (C/F/K) — the device/backend stay Celsius.
      let s = "";
      if (info.temperature !== null) s += fmtTemp(info.temperature);
      if (info.setpoint !== null) s += `${s.length > 0 ? " → " : "→ "}${fmtTemp(info.setpoint)}`;
      if (info.thermostat_on !== null) s += `${s.length > 0 ? " " : ""}${onOff(info.thermostat_on)}`;
      if (thermostatNotResponding(info)) s += `${s.length > 0 ? " " : ""}⚠`; // commanded but never confirmed
      return s.length > 0 ? s : "—";
    }
    case "light": {
      if (info.endpoints !== null) {
        const eps = Object.keys(info.endpoints);
        if (eps.length > 1) return ""; // multi-gang: each channel renders as its own sub-row
        const first = eps[0];
        if (first === undefined) return "—";
        return onOff(info.endpoints[first] === true);
      }
      return info.switch === null ? "—" : onOff(info.switch);
    }
    case "plug": {
      const parts: string[] = [];
      if (info.switch !== null) parts.push(onOff(info.switch)); // most important first
      if (info.power_w !== null) parts.push(`${String(info.power_w)} W`);
      if (info.energy_kwh !== null) parts.push(`${String(info.energy_kwh)} kWh`);
      if (info.voltage_v !== null) parts.push(`${String(info.voltage_v)} V`);
      return parts.length > 0 ? parts.join(" · ") : "—";
    }
    case "door":
      // icon + localised word; an unexpected value falls back to the raw string (textContent-safe).
      if (info.door === null) return "—";
      if (info.door === "open") return `🔓 ${t("state.open")}`;
      if (info.door === "closed") return `🔒 ${t("state.closed")}`;
      return info.door;
    case "motion":
      // PIR: icon + localised word, null until it has reported.
      if (info.motion === null) return "—";
      return info.motion ? `🏃 ${t("state.motion")}` : `🧍 ${t("state.noMotion")}`;
    default:
      // smoke / water / unknown — no numeric state yet
      return "—";
  }
}
