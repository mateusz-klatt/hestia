import type { DeviceInfo, Discovery, Globals, Summary } from "../api/types";
import { t } from "../i18n";
import { battFmt, battLow, fmtHumidity, fmtTemp, freshnessMeta, onOff, stateStr, typeLabel } from "./format";

/** The globals-header DOM the crib/outdoor tiles write into — a subset shared by `DeviceView` (read-only
 *  render) and `LiveView` (live controller), so either can be passed to `renderGlobals` structurally. */
export interface GlobalsView {
  crib: HTMLElement;
  cribHumidity: HTMLElement;
  cribMeta: HTMLElement;
  outdoor: HTMLElement;
  outdoorHumidity: HTMLElement;
  outdoorMeta: HTMLElement;
}

/** The DOM nodes the discovery view writes into (queried once in `main.ts`). */
export interface DeviceView extends GlobalsView {
  hdrText: HTMLElement;
  rows: HTMLElement;
}

/** Paint the crib humidity companion (" · 48%"): hidden and cleared when null (e.g. Tuya route,
 *  humidity-less packet, or pre-0.62.0 server), shown with a localised tooltip/aria-label otherwise. */
export function paintCribHumidity(el: HTMLElement, humidity: number | null): void {
  if (humidity === null) {
    el.textContent = "";
    el.hidden = true;
    el.title = "";
    el.removeAttribute("aria-label");
    return;
  }
  const formatted = fmtHumidity(humidity);
  const label = t("globals.cribHumidity", { humidity: formatted });
  el.textContent = ` · ${formatted}`;
  el.hidden = false;
  el.title = label;
  el.setAttribute("aria-label", label);
}

/** Paint one freshness/battery badge from a sample ts (+ optional battery flag): muted "N ago", red+bold
 *  (`warn`) when stale or low; empty + no tooltip until the sensor has sampled. Shared by the snapshot
 *  render and the live controller's 1 Hz tick. */
export function paintMeta(
  el: HTMLElement,
  tsIso: string | null,
  batteryOk: boolean | null,
  now: number = Date.now(),
): void {
  const meta = freshnessMeta(tsIso, batteryOk, now);
  el.textContent = meta.text;
  el.classList.toggle("warn", meta.warn);
  el.title = meta.text === "" ? "" : t("tbl.lastSeen");
}

/**
 * A `<td>` whose text is set via `textContent` — XSS-safe by construction.
 * `label` becomes `data-label`, which the mobile card layout surfaces as the
 * cell's heading (the `<thead>` is hidden at narrow widths — see style.css).
 */
function cell(text: string, className?: string, label?: string): HTMLTableCellElement {
  const td = document.createElement("td");
  td.textContent = text;
  if (className !== undefined) td.className = className;
  if (label !== undefined) td.dataset.label = label;
  return td;
}

function statusSpan(): HTMLSpanElement {
  const s = document.createElement("span");
  s.className = "status";
  return s;
}

/** Inferred type. A CONFIRMED type just shows the type name in green (the `.confirmed` colour IS the
 *  signal — no "(confirmed)" word, no permanently-disabled button); an unconfirmed one keeps its
 *  confidence note in parentheses + a "✓ confirm" button (disabled while the type is still unknown).
 *  Wired by the registry binder. */
function typeCell(info: DeviceInfo, device: string): HTMLTableCellElement {
  const td = document.createElement("td");
  td.dataset.label = t("tbl.inferredType");
  const confirmed = info.confidence === "confirmed";
  const span = document.createElement("span");
  const label = typeLabel(info.type) || "?";
  span.textContent = confirmed ? label : `${label} (${info.confidence || "?"})`;
  if (confirmed) span.className = "confirmed";
  td.append(span);
  if (!confirmed) {
    // The confirm button is only useful while a type is still inferred; on a confirmed row it would only
    // ever be a disabled control, so it's omitted to declutter the table (operator request).
    const confirm = document.createElement("button");
    confirm.type = "button";
    confirm.className = "confirm";
    confirm.textContent = t("dev.confirm");
    confirm.setAttribute("aria-label", `${device} — ${t("dev.confirm")}`);
    confirm.disabled = info.type === "" || info.type === "unknown";
    td.append(" ", confirm);
  }
  td.append(statusSpan());
  return td;
}

/** How a screen reader should refer to a device: its name, or its node id while it has none. */
export function deviceLabel(node: string, info: DeviceInfo): string {
  const name = info.name?.trim() ?? "";
  return name === "" ? `${t("tbl.node")} ${node}` : name;
}

/** The same for one channel of a multi-gang switch. */
export function channelLabel(node: string, info: DeviceInfo, ep: string): string {
  return `${deviceLabel(node, info)} ${t("dev.channel", { ep }).replace("↳ ", "")}`;
}

/** An editable label cell: `<input class="name|room">` + Save + a status span. */
function editCell(field: "name" | "room", value: string, device: string): HTMLTableCellElement {
  const td = document.createElement("td");
  const column = field === "name" ? t("tbl.name") : t("tbl.room");
  td.dataset.label = column;
  const input = document.createElement("input");
  input.className = field;
  input.setAttribute("aria-label", `${device} — ${column}`);
  input.value = value;
  const save = document.createElement("button");
  save.type = "button";
  save.className = `save-${field}`;
  save.textContent = t("dev.save");
  save.setAttribute("aria-label", `${device} — ${column} — ${t("dev.save")}`);
  td.append(input, save, statusSpan());
  return td;
}

/**
 * The "stan" cell: a `.stanval` span carrying live-state text (patched in place
 * by SSE) plus a `.scene-badge` span for transient scene-press badges. Keeping
 * them separate lets a state patch update the value without wiping the badge.
 */
function stanCell(info: DeviceInfo): HTMLTableCellElement {
  const td = document.createElement("td");
  td.className = "stan";
  td.dataset.label = t("tbl.state");
  const val = document.createElement("span");
  val.className = "stanval";
  val.textContent = stateStr(info);
  const badge = document.createElement("span");
  badge.className = "scene-badge";
  td.append(val, badge);
  return td;
}

/** One device row: node / last seen / battery / inferred type / stan / name / room. */
export function deviceRow(node: string, info: DeviceInfo): HTMLTableRowElement {
  const tr = document.createElement("tr");
  const device = deviceLabel(node, info);
  tr.dataset.node = node;
  tr.dataset.type = info.type;
  tr.appendChild(cell(node, undefined, t("tbl.node")));
  tr.appendChild(cell("—", "seen", t("tbl.lastSeen"))); // last seen — static until SSE (PR-3) drives it
  tr.appendChild(cell(battFmt(info.battery), battLow(info.battery) ? "batt low" : "batt", t("tbl.battery")));
  tr.appendChild(typeCell(info, device));
  tr.appendChild(stanCell(info));
  tr.appendChild(cell("", "actions", t("tbl.actions"))); // akcje — control buttons wired by the live decorator (PR-4a)
  tr.appendChild(editCell("name", info.name ?? "", device)); // name + Save — wired by the registry binder (PR-4b)
  tr.appendChild(editCell("room", info.room ?? "", device));
  return tr;
}

/** An editable per-endpoint label cell: `<input class="ep-name">` + Save + status. */
function epNameCell(name: string, channel: string): HTMLTableCellElement {
  const td = document.createElement("td");
  td.dataset.label = t("tbl.name");
  const input = document.createElement("input");
  input.className = "ep-name";
  input.setAttribute("aria-label", `${channel} — ${t("tbl.name")}`);
  input.value = name;
  const save = document.createElement("button");
  save.type = "button";
  save.className = "save-ep-name";
  save.textContent = t("dev.save");
  save.setAttribute("aria-label", `${channel} — ${t("tbl.name")} — ${t("dev.save")}`);
  td.append(input, save, statusSpan());
  return td;
}

/** A per-endpoint sub-row of a multi-gang switch (label + on/off + editable name). */
function subRow(node: string, ep: string, on: boolean, name: string, label: string): HTMLTableRowElement {
  const tr = document.createElement("tr");
  const channel = t("dev.channel", { ep });
  tr.className = "subrow";
  tr.dataset.node = node; // shares its parent's node id so SSE can address it…
  tr.dataset.ep = ep; // …and data-ep makes the individual channel addressable
  tr.appendChild(cell("")); // node
  tr.appendChild(cell("")); // last seen
  tr.appendChild(cell("")); // battery
  tr.appendChild(cell(channel, "sub-label"));
  tr.appendChild(cell(onOff(on), "stan ep-stan", t("tbl.state")));
  tr.appendChild(cell("", "actions", t("tbl.actions"))); // akcje — endpoint buttons wired by the live decorator
  tr.appendChild(epNameCell(name, label)); // per-channel label — wired by the registry binder (PR-4b)
  tr.appendChild(cell("")); // room
  return tr;
}

/** Replace the table body with one row per device, sorted by numeric node id. */
export function renderDeviceRows(tbody: HTMLElement, devices: Record<string, DeviceInfo>): void {
  tbody.replaceChildren();
  const entries = Object.entries(devices).sort(([a], [b]) => Number(a) - Number(b));
  for (const [node, info] of entries) {
    tbody.appendChild(deviceRow(node, info));
    const eps = info.endpoints;
    if (eps !== null && Object.keys(eps).length > 1) {
      const names = info.endpoint_names ?? {};
      for (const ep of Object.keys(eps).sort((a, b) => Number(a) - Number(b))) {
        tbody.appendChild(subRow(node, ep, eps[ep] === true, names[ep] ?? "", channelLabel(node, info, ep)));
      }
    }
  }
}

export function renderGlobals(v: GlobalsView, g: Globals, now: number = Date.now()): void {
  v.crib.textContent = fmtTemp(g.crib_temp);
  paintCribHumidity(v.cribHumidity, g.crib_humidity ?? null);
  v.outdoor.textContent = fmtTemp(g.outdoor_temp);
  v.outdoorHumidity.textContent = fmtHumidity(g.outdoor_humidity);
  paintMeta(v.cribMeta, g.crib_temp_ts, g.crib_battery_ok ?? null, now);
  paintMeta(v.outdoorMeta, g.outdoor_temp_ts, g.outdoor_battery_ok, now);
}

/**
 * The header title. Only the noteworthy bits are shown: the `X/Y confirmed`
 * count is omitted once everything is confirmed, and `N unknown` only appears
 * when there are unknowns — so a fully-classified system simply reads
 * "hestia — devices".
 */
export function summaryText(s: Summary): string {
  const parts: string[] = [];
  if (s.confirmed < s.total) parts.push(t("header.confirmed", { confirmed: s.confirmed, total: s.total }));
  if (s.unknown > 0) parts.push(t("header.unknown", { unknown: s.unknown }));
  const title = t("header.title");
  return parts.length > 0 ? `${title} (${parts.join(", ")})` : title;
}

/**
 * The "tryb" status line: the RUNNING mode plus a note — `(cloud-free)` when standalone, an env-override
 * note when `HESTIA_MODE` pins it, or a "graduation saved, restart to apply" note when standalone is the
 * persisted target. Mirrors the legacy dashboard's text (the Phase-3 graduate *button* is intentionally
 * dropped — the appliance is standalone; a rare proxy graduation goes through `POST /api/graduate`).
 */
export function modeText(d: Pick<Discovery, "mode" | "target_mode" | "env_override">): string {
  const running = d.mode || "proxy";
  const target = d.target_mode || "proxy";
  if (d.env_override) {
    return t("mode.envPinned", { mode: running, override: d.env_override, target });
  }
  if (running === "standalone") return t("mode.cloudFree", { mode: running });
  if (target === "standalone") return t("mode.graduated", { mode: running });
  return t("mode.plain", { mode: running });
}

export function renderMode(el: HTMLElement, d: Pick<Discovery, "mode" | "target_mode" | "env_override">): void {
  el.textContent = modeText(d);
}

/** Render the whole read-only discovery view (summary header, globals, table). */
export function renderDiscovery(view: DeviceView, data: Discovery): void {
  view.hdrText.textContent = summaryText(data.summary);
  renderGlobals(view, data.globals);
  renderDeviceRows(view.rows, data.devices);
}
