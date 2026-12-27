// The M3.1 guided rule form. It builds a trigger + conditions + actions rule
// object from dropdowns/inputs and writes it (pretty-printed) into the rule
// JSON textarea, where the operator reviews it and the existing "Save rule"
// button submits it for server-side validation (`Rule.from_dict`).
//
// Vocab comes from `data.rule_vocab` so the form's dropdowns cannot drift from
// validation; the klima action reuses `data.klima`. `raw` / `lights` ops are
// intentionally not offered here (author those directly in the JSON box). All
// text is set via `value` / `textContent`, never innerHTML, so device-supplied
// strings can never inject markup. The form is built once.

import type { DeviceInfo, Klima, Rule, RuleAction, RuleVocab } from "./api/types";
import { currentLocale, t } from "./i18n";

// ---- pure helpers (exported for unit testing) -----------------------------

/** Parse a node id written as hex (`0x1a`) or decimal (`26`); `null` when neither. */
export function parseNode(s: string): number | null {
  const trimmed = s.trim();
  if (/^0x[0-9a-fA-F]+$/.test(trimmed)) return parseInt(trimmed, 16);
  if (/^[0-9]+$/.test(trimmed)) return parseInt(trimmed, 10);
  return null;
}

/** Typographic minus lookalikes (U+2212 minus, en/em dash) — autocorrect and mobile keyboards
 *  substitute them for the ASCII `-`, and they are visually indistinguishable in the input. */
const MINUS_LOOKALIKES = /[−–—]/g;

/**
 * Coerce a predicate value the way the validator expects: a decimal (incl.
 * floats like `21.5`) → number, `true`/`false` → boolean, anything else →
 * the trimmed string. A blank field → `undefined` (the predicate has no value).
 * Minus lookalikes count as `-` ONLY when the result is a decimal (`−3` → -3):
 * without that, `−3` would silently become the STRING "−3" and an eq-against-a-number
 * predicate would never fire. A non-decimal string keeps its dashes verbatim.
 */
export function coerce(s: string): number | boolean | string | undefined {
  const trimmed = s.trim();
  if (trimmed === "") return undefined;
  const numeric = trimmed.replace(MINUS_LOOKALIKES, "-");
  if (/^-?[0-9]+(\.[0-9]+)?$/.test(numeric)) return Number(numeric);
  if (trimmed === "true") return true;
  if (trimmed === "false") return false;
  return trimmed;
}

/**
 * A required finite number; throws (with a localized, field-labelled message)
 * when blank, NaN or infinite. Action params like `scene_id` / `celsius` are
 * NOT re-checked by `Rule.from_dict`, so a bad number must fail here.
 */
export function num(s: string, label: string): number {
  const trimmed = s.trim().replace(MINUS_LOOKALIKES, "-");
  if (trimmed === "") throw new Error(t("rule.errNumberRequired", { label }));
  const n = Number(trimmed);
  if (!Number.isFinite(n)) throw new Error(t("rule.errInvalidNumber", { label }));
  return n;
}

// ---- DOM builders ---------------------------------------------------------

function opt(parent: HTMLSelectElement, value: string, label?: string): void {
  const o = document.createElement("option");
  o.value = value;
  o.textContent = label ?? value;
  parent.appendChild(o);
}

function sel(values: readonly string[], labelOf?: (value: string) => string): HTMLSelectElement {
  const s = document.createElement("select");
  s.style.marginRight = "0.25rem";
  for (const v of values) opt(s, v, labelOf?.(v));
  return s;
}

/** Localized label for a household trigger/condition state (`occupied` | `empty` | `any`), while `<option value>` stays on the wire token. */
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

function finp(placeholder: string, size = 7): HTMLInputElement {
  const i = document.createElement("input");
  i.type = "text";
  i.placeholder = placeholder;
  i.size = size;
  i.style.marginRight = "0.25rem";
  return i;
}

/** A visible caption in front of `control`; a click on it focuses the control. */
function captionFor(control: HTMLElement, text: string): HTMLLabelElement {
  const caption = document.createElement("label");
  caption.textContent = `${text} `;
  captionedControls += 1;
  control.id = `rule-field-${String(captionedControls)}`;
  caption.htmlFor = control.id;
  return caption;
}

/** Name a control: the part of the rule it belongs to, then the field. Without a field it stands for the whole part. */
function named<T extends HTMLElement>(control: T, part: string, field: string): T {
  control.dataset.field = field;
  control.setAttribute("aria-label", field === "" ? part : `${part} — ${field}`);
  return control;
}

/** Number the rows of a part, so that two conditions or two actions don't have the same names. To be called again
 *  whenever a row is added or removed, or gets other fields. */
function numberRows(rows: HTMLElement, part: string): void {
  [...rows.children].forEach((row, index) => {
    for (const control of row.querySelectorAll<HTMLElement>("[data-field]")) {
      named(control, `${part} ${String(index + 1)}`, control.dataset.field ?? "");
    }
  });
}

/** A gang selector for a multi-gang `switch`: "" = the whole device, "1"/"2" = one gang. Shared by the
 *  state-predicate editor and the `switch` action editor so they can't drift. */
function gangSelect(part: string): HTMLSelectElement {
  const s = document.createElement("select");
  s.style.marginRight = "0.25rem";
  for (const [v, label] of [["", "—"], ["1", "1"], ["2", "2"]] as const) {
    const o = document.createElement("option");
    o.value = v;
    o.textContent = label;
    s.appendChild(o);
  }
  return named(s, part, t("rule.gang"));
}

// The shared <datalist> id every `node` input points at, so picking a device name inserts its node id.
const NODE_LIST_ID = "rule-node-options";

/** A `node` field as a COMBO box: a free-text input (so an undiscovered node id still works, and
 *  `parseNode` reads it unchanged) backed by the shared datalist of discovered device names. */
function nodeInput(part: string): HTMLInputElement {
  const i = finp(t("rule.phNode"), 14); // wider so a picked "name · room" label stays readable
  i.setAttribute("list", NODE_LIST_ID);
  return named(i, part, t("rule.phNode"));
}

/** Build the datalist of discovered nodes: option value = the node id (what lands in the input and
 *  feeds `parseNode`); option label = "name · room" (or the bare node id when unnamed). Sorted by
 *  label so the dropdown reads alphabetically. XSS-safe (value/label only, never innerHTML). */
function nodeDatalist(devices: Record<string, DeviceInfo>): HTMLDataListElement {
  const dl = document.createElement("datalist");
  dl.id = NODE_LIST_ID;
  const rows = Object.entries(devices).map(([node, info]) => {
    const name = info.name ?? "";
    const room = info.room ?? "";
    const label = name === "" ? `${t("rule.phNode")} ${node}` : room === "" ? name : `${name} · ${room}`;
    return { node, label };
  });
  rows.sort((a, b) => a.label.localeCompare(b.label));
  for (const { node, label } of rows) {
    const o = document.createElement("option");
    o.value = node;
    o.label = label;
    dl.appendChild(o);
  }
  return dl;
}

/** Localized Mon..Sun short weekday names for the day picker (backend order: Mon=0..Sun=6).
 *  2024-01-01 is a Monday; format it + the next 6 days in the app's locale. */
function dayNames(): string[] {
  // timeZone:"UTC" so a UTC-midnight date formats on its OWN day — without it a west-of-UTC browser
  // would render the previous weekday, shifting every label off-by-one against the Mon=0..Sun=6 index.
  const fmt = new Intl.DateTimeFormat(currentLocale(), { weekday: "short", timeZone: "UTC" });
  return Array.from({ length: 7 }, (_, i) => fmt.format(new Date(Date.UTC(2024, 0, 1 + i))));
}

/** Coerce a seed scalar (from a saved rule) back into the text an input expects; `coerce`/`num`
 *  reparse it on read. Bool → "true"/"false", number → its decimal text, string → itself. */
function scalarToInput(v: unknown): string {
  if (typeof v === "boolean") return v ? "true" : "false";
  if (typeof v === "number") return String(v);
  return typeof v === "string" ? v : "";
}

/** Mon=0..Sun=6 weekday checkboxes (matches the backend `_validate_days`); none ticked → `null`.
 *  `initial` pre-ticks the given weekday indices (used when reconstructing a saved rule). */
function daysPicker(part: string, initial?: readonly number[] | null): { el: HTMLElement; read: () => number[] | null } {
  const wrap = document.createElement("span");
  wrap.style.marginRight = "0.3rem";
  const seeded = new Set(initial ?? []);
  const boxes = dayNames().map((nm, i) => {
    const c = named(document.createElement("input"), part, nm);
    c.type = "checkbox";
    c.checked = seeded.has(i);
    const l = document.createElement("label");
    l.style.marginRight = "0.15rem";
    l.append(c, document.createTextNode(nm));
    wrap.appendChild(l);
    return c;
  });
  return {
    el: wrap,
    read: () => {
      const d = boxes.map((c, i) => (c.checked ? i : -1)).filter((i) => i >= 0);
      return d.length > 0 ? d : null;
    },
  };
}

/** A state predicate (`{field, op, value [, node] [, endpoint]}`) — `node` only when the field isn't
 *  GLOBAL; `endpoint` (gang 1|2) only for a `switch` to target one gang of a multi-gang switch. */
export type Predicate = {
  field: string;
  op: string;
  value: number | boolean | string;
  node?: number;
  endpoint?: number;
};

/**
 * field/op/value (+ node, hidden when the chosen field is GLOBAL). Reused by
 * the `state` trigger and by each condition. `read()` returns the predicate or
 * throws an Error describing the first invalid input.
 */
function predicateEditor(
  vocab: RuleVocab,
  part: string,
  seed?: { node?: number; field: string; op: string; value: unknown; endpoint?: number },
): { el: HTMLElement; read: () => Predicate } {
  const wrap = document.createElement("span");
  const field = named(sel(Object.keys(vocab.state_fields)), part, t("rule.field"));
  const op = named(sel(vocab.cmp_ops), part, t("rule.comparison"));
  const val = named(finp(t("rule.phValue"), 7), part, t("rule.phValue"));
  const node = nodeInput(part);
  // Optional gang selector: "" = the whole device, "1"/"2" = one gang of a multi-gang `switch`. Shown
  // only for the `switch` field (the only place a per-endpoint on/off exists).
  const endpoint = gangSelect(part);
  const syncNode = (): void => {
    node.style.display = vocab.state_fields[field.value] === true ? "none" : "";
    endpoint.style.display = field.value === "switch" ? "" : "none"; // a gang only applies to a switch
  };
  field.addEventListener("change", syncNode);
  wrap.append(field, op, val, node, endpoint);
  if (seed !== undefined) {
    field.value = seed.field;
    op.value = seed.op;
    val.value = scalarToInput(seed.value);
    if (seed.node !== undefined) node.value = String(seed.node);
    if (seed.endpoint !== undefined) endpoint.value = String(seed.endpoint);
  }
  syncNode();
  return {
    el: wrap,
    read: () => {
      const f = field.value;
      const v = coerce(val.value);
      if (v === undefined) throw new Error(t("rule.errNoValue", { field: f }));
      const p: Predicate = { field: f, op: op.value, value: v };
      if (vocab.state_fields[f] !== true) {
        const n = parseNode(node.value);
        if (n === null) throw new Error(t("rule.errNoNode", { field: f }));
        p.node = n;
      }
      if (f === "switch" && endpoint.value !== "") p.endpoint = Number(endpoint.value); // one gang
      return p;
    },
  };
}

/** A time-of-day GUARD condition: the rule fires only while `now` ∈ [start, end). `start > end`
 * wraps midnight; optional `days` (Mon=0..Sun=6) restricts it to those weekdays. */
export type TimeWindow = {
  type: "time_window";
  start: string;
  end: string;
  days?: number[];
};

/**
 * start/end (HH:MM) + an optional weekday picker → a `time_window` condition. Empty start/end
 * throw a localized error; the HH:MM format + the start≠end rule are re-checked server-side.
 */
function timeWindowEditor(seed?: TimeWindow): { el: HTMLElement; read: () => TimeWindow } {
  const wrap = document.createElement("span");
  const part = t("auto.conditions");
  const start = named(finp(t("rule.phWindowStart"), 6), part, t("rule.windowStart"));
  const end = named(finp(t("rule.phWindowEnd"), 6), part, t("rule.windowEnd"));
  const days = daysPicker(part, seed?.days);
  if (seed !== undefined) {
    start.value = seed.start;
    end.value = seed.end;
  }
  const sep = document.createElement("span");
  sep.textContent = "→ ";
  sep.style.color = "#555";
  wrap.append(captionFor(start, t("rule.windowFrom")), start, sep, end, days.el);
  return {
    el: wrap,
    read: () => {
      const s = start.value.trim();
      const e = end.value.trim();
      if (s === "") throw new Error(t("rule.errRequired", { field: "start" }));
      if (e === "") throw new Error(t("rule.errRequired", { field: "end" }));
      const w: TimeWindow = { type: "time_window", start: s, end: e };
      const d = days.read();
      if (d !== null) w.days = d;
      return w;
    },
  };
}

/** A whole-household presence GUARD condition: fires only while household presence matches `state`. */
export type HouseholdGuard = {
  type: "household";
  state: string;
};

function householdEditor(vocab: RuleVocab, seed?: HouseholdGuard): { el: HTMLElement; read: () => HouseholdGuard } {
  const wrap = document.createElement("span");
  const part = t("auto.conditions");
  const state = named(
    sel(vocab.household_states ?? ["occupied", "empty"], householdStateLabel),
    part,
    t("tbl.state"),
  );
  if (seed !== undefined) state.value = seed.state;
  wrap.append(captionFor(state, t("rule.householdFrom")), state);
  return {
    el: wrap,
    read: () => ({ type: "household", state: state.value }),
  };
}

// ---- the form -------------------------------------------------------------

type ReadObj = Record<string, unknown>;

// ---- "Edit" → reconstruct the wizard from a saved rule (A3) ----------------

/** Imperative handle returned by `renderRuleForm` so the Edit button can drive the wizard. */
export interface RuleFormHandle {
  /** Reconstruct the wizard from a saved rule, or report raw-only when it can't be represented. */
  loadRule: (rule: Rule) => RuleFormLoadReport;
  /** Reset the wizard to an empty "new rule" state and re-enable Build JSON. */
  reset: () => void;
}

/** `loaded`: the wizard now fully represents the rule. `raw-only`: it can't, so Build JSON is disabled
 *  and the JSON textarea stays authoritative; `reason` names the first unrepresentable part. */
export type RuleFormLoadReport = { mode: "loaded" } | { mode: "raw-only"; reason: string };

// The action ops the wizard can author, mapped to the EXACT non-`op` keys it emits. An action whose op
// is absent here (raw/lights/unknown), or that carries any other key (e.g. a per-endpoint `switch`),
// can't be represented losslessly → the rule loads raw-only.
const WIZARD_ACTION_KEYS: Record<string, readonly string[]> = {
  switch: ["node", "on"],
  thermostat_power: ["node", "on"],
  level: ["node", "value"],
  cover: ["node", "value"],
  thermostat: ["node", "celsius"],
  ir: ["file", "button"],
};

const FORM_HANDLES = new WeakMap<HTMLElement, RuleFormHandle>();
/** Gives a built form the current devices and air conditioning; what is already filled in stays. */
const FORM_UPDATES = new WeakMap<HTMLElement, (klima: Klima, devices: Record<string, DeviceInfo>) => void>();
let captionedControls = 0; // numbers the ids that link captions to their controls, unique across forms

function isScalar(v: unknown): v is string | number | boolean {
  return typeof v === "string" || typeof v === "number" || typeof v === "boolean";
}

function daysRepresentable(d: unknown): boolean {
  if (d === undefined || d === null) return true;
  return (
    Array.isArray(d) &&
    d.length > 0 &&
    d.every((x) => typeof x === "number" && Number.isInteger(x) && x >= 0 && x <= 6)
  );
}

function onlyKeys(o: Record<string, unknown>, allowed: readonly string[]): boolean {
  const set = new Set(allowed);
  return Object.keys(o).every((k) => set.has(k));
}

/** A state predicate the wizard can edit: known field + op, a scalar value, a node when the field
 *  isn't GLOBAL, and no surprise keys. Shared by the `state` trigger and predicate conditions. */
function predicateRepresentable(o: Record<string, unknown>, vocab: RuleVocab): boolean {
  if (typeof o.field !== "string" || !(o.field in vocab.state_fields)) return false;
  if (typeof o.op !== "string" || !vocab.cmp_ops.includes(o.op)) return false;
  if (!isScalar(o.value)) return false;
  // The value must survive the wizard's write→read round-trip. coerce re-types a number-/bool-looking
  // STRING ("18"→18, "true"→true) and can't parse a number whose text isn't plain decimal (1e-7, 1e21),
  // so those load raw-only; `door eq "open"`, 18, 21.5, true all survive.
  if (coerce(scalarToInput(o.value)) !== o.value) return false;
  if (vocab.state_fields[o.field] !== true && typeof o.node !== "number") return false;
  // A gang `endpoint` is wizard-representable only for a `switch` and only as 1 or 2 (else → raw-only).
  if (o.endpoint !== undefined && (o.field !== "switch" || (o.endpoint !== 1 && o.endpoint !== 2))) {
    return false;
  }
  return onlyKeys(o, ["type", "node", "field", "op", "value", "endpoint"]);
}

function timeWindowRepresentable(o: Record<string, unknown>): boolean {
  return (
    typeof o.start === "string" &&
    typeof o.end === "string" &&
    daysRepresentable(o.days) &&
    onlyKeys(o, ["type", "start", "end", "days"])
  );
}

function householdConditionRepresentable(o: Record<string, unknown>, vocab: RuleVocab): boolean {
  if (!vocab.condition_types.includes("household")) return false;
  const allowed = vocab.household_states ?? ["occupied", "empty"];
  return typeof o.state === "string" && allowed.includes(o.state) && onlyKeys(o, ["type", "state"]);
}

function conditionRepresentable(c: unknown, vocab: RuleVocab): boolean {
  if (typeof c !== "object" || c === null) return false;
  const o = c as Record<string, unknown>;
  if (o.type === "time_window") return timeWindowRepresentable(o);
  if (o.type === "household") return householdConditionRepresentable(o, vocab);
  return predicateRepresentable(o, vocab);
}

function triggerRepresentable(o: Record<string, unknown>, vocab: RuleVocab): boolean {
  switch (o.type) {
    case "scene":
      return typeof o.node === "number" && typeof o.scene_id === "number";
    case "state":
      return predicateRepresentable(o, vocab);
    case "time":
      return typeof o.at === "string" && daysRepresentable(o.days);
    case "sun":
      return (
        typeof o.event === "string" &&
        vocab.sun_events.includes(o.event) &&
        (o.offset_min === undefined || typeof o.offset_min === "number") &&
        daysRepresentable(o.days)
      );
    case "presence":
      return (
        typeof o.mac === "string" && typeof o.event === "string" && vocab.presence_events.includes(o.event)
      );
    case "cron":
      return typeof o.expr === "string";
    case "household": {
      if (!vocab.trigger_types.includes("household")) return false;
      const allowed = vocab.household_trigger_states ?? ["occupied", "empty", "any"];
      return typeof o.state === "string" && allowed.includes(o.state) && onlyKeys(o, ["type", "state"]);
    }
    default:
      return false;
  }
}

function actionRepresentable(a: unknown): boolean {
  if (typeof a !== "object" || a === null) return false;
  const o = a as Record<string, unknown>;
  if (typeof o.op !== "string") return false;
  const keys = WIZARD_ACTION_KEYS[o.op];
  if (keys === undefined) return false; // raw / lights / unknown op
  // `switch` may ALSO carry an optional gang `endpoint` (1|2) — one gang of a multi-gang switch.
  const allowed = o.op === "switch" ? [...keys, "endpoint"] : keys;
  if (!onlyKeys(o, ["op", ...allowed])) return false; // no OTHER surprise keys
  if (!keys.every((k) => k in o)) return false; // every required field present (endpoint stays optional)
  if ("endpoint" in o && o.endpoint !== 1 && o.endpoint !== 2) return false; // gang must be 1 or 2
  if ("node" in o && typeof o.node !== "number") return false;
  if ("on" in o && typeof o.on !== "boolean") return false;
  if ("value" in o && typeof o.value !== "number") return false;
  if ("celsius" in o && typeof o.celsius !== "number") return false;
  if ("file" in o && typeof o.file !== "string") return false;
  if ("button" in o && typeof o.button !== "string") return false;
  // Build trims ir file/button, so a saved value padded with whitespace wouldn't round-trip → raw-only.
  if (typeof o.file === "string" && o.file !== o.file.trim()) return false;
  if (typeof o.button === "string" && o.button !== o.button.trim()) return false;
  return true;
}

/** The first reason the wizard can't losslessly represent `rule` (localized), or null when it can.
 *  Exported for unit tests. */
export function reconstructionBlocker(rule: Rule, vocab: RuleVocab): string | null {
  // Build JSON trims the id, so an id padded with whitespace (or empty) wouldn't round-trip.
  if (typeof rule.id !== "string" || rule.id === "" || rule.id !== rule.id.trim()) {
    return t("rule.rcId");
  }
  const tr = rule.trigger as unknown as Record<string, unknown>;
  if (!triggerRepresentable(tr, vocab)) {
    return t("rule.rcTrigger", { type: typeof tr.type === "string" ? tr.type : "?" });
  }
  const conditions = Array.isArray(rule.conditions) ? rule.conditions : [];
  for (let i = 0; i < conditions.length; i++) {
    if (!conditionRepresentable(conditions[i], vocab)) return t("rule.rcCondition", { n: i + 1 });
  }
  if (!Array.isArray(rule.actions) || rule.actions.length === 0) return t("rule.rcAction", { op: "?" });
  for (const a of rule.actions) {
    if (!actionRepresentable(a)) {
      const op = typeof (a as Record<string, unknown>).op === "string"
        ? String((a as Record<string, unknown>).op)
        : "?";
      return t("rule.rcAction", { op });
    }
  }
  return null;
}

/**
 * Build the guided rule form into `box`, writing its result into `output` (the
 * rule JSON textarea). Built once (cached by `box`), like the IR / klima panels —
 * so it survives the SSE-driven re-renders unchanged. Returns a handle whose
 * `loadRule` reconstructs the form from a saved rule (the "Edit" round-trip).
 */
export function renderRuleForm(
  box: HTMLElement,
  output: HTMLTextAreaElement,
  vocab: RuleVocab,
  klima: Klima,
  devices: Record<string, DeviceInfo> = {},
): RuleFormHandle {
  const cached = FORM_HANDLES.get(box);
  if (cached !== undefined) {
    FORM_UPDATES.get(box)?.(klima, devices);
    return cached; // built once → re-renders return the same handle
  }
  // Clear any partial build left by a prior throw so a retry can't duplicate nodes. The handle is
  // cached only at the very end (on success) — if a malformed runtime payload makes the build throw,
  // the form stays un-built and a later well-formed render rebuilds it cleanly.
  box.replaceChildren();
  // The shared device-name datalist (built once from the discovery snapshot). Every `node` input is a
  // combo box over it: pick a name → its node id lands in the field; an undiscovered id is still typable.
  let nodes = nodeDatalist(devices);
  box.appendChild(nodes);

  // label + control on one inline span; returns the control so callers keep its precise type.
  const mk = <T extends HTMLElement>(label: string, element: T): T => {
    const w = document.createElement("span");
    w.style.marginRight = "0.6rem";
    const l = captionFor(element, label);
    l.style.color = "#555";
    w.append(l, element);
    box.appendChild(w);
    return element;
  };
  const line = (): void => {
    box.appendChild(document.createElement("br"));
  };

  const hdr = document.createElement("div");
  hdr.textContent = t("rule.wizardTitle");
  hdr.style.cssText = "font-weight:bold;margin-bottom:0.3rem;";
  box.appendChild(hdr);

  // id / enabled / debounce / modes
  const idIn = mk(t("rule.id"), finp(t("rule.phRuleId"), 14));
  const enIn = document.createElement("input");
  enIn.type = "checkbox";
  enIn.checked = true;
  mk(t("rule.enabled"), enIn);
  const dbIn = finp("0", 4);
  dbIn.value = "0";
  mk(t("rule.debounce"), dbIn);
  const modeBoxes = new Map<string, HTMLInputElement>();
  for (const m of vocab.modes) {
    const c = document.createElement("input");
    c.type = "checkbox";
    c.checked = true;
    modeBoxes.set(m, c);
    mk(m, c);
  }
  line();

  // trigger — the field set is rebuilt whenever the type changes
  const tType = mk(t("rule.trigger"), sel(vocab.trigger_types));
  const tFields = document.createElement("span");
  box.appendChild(tFields);
  let tRead: () => ReadObj = () => ({});
  // `seed` (a saved rule's trigger) pre-fills the just-built fields when reconstructing via loadRule;
  // the type-change listener rebuilds with NO seed (a fresh, empty field set).
  const buildTrigger = (seed?: Record<string, unknown>): void => {
    tFields.replaceChildren();
    const tt = tType.value;
    const part = t("auto.trigger");
    if (tt === "scene") {
      const node = nodeInput(part);
      const sid = named(finp("scene_id", 5), part, t("audit.action.scene"));
      tFields.append(node, sid);
      if (seed !== undefined) {
        node.value = scalarToInput(seed.node);
        sid.value = scalarToInput(seed.scene_id);
      }
      tRead = () => {
        const n = parseNode(node.value);
        if (n === null) throw new Error(t("rule.errRequired", { field: "node" }));
        return { node: n, scene_id: num(sid.value, "scene_id") };
      };
    } else if (tt === "state") {
      const pe = predicateEditor(
        vocab,
        part,
        seed === undefined
          ? undefined
          : (seed as { node?: number; field: string; op: string; value: unknown; endpoint?: number }),
      );
      tFields.append(pe.el);
      tRead = () => pe.read();
    } else if (tt === "time") {
      const at = named(finp("HH:MM", 6), part, t("budget.receipts.time"));
      const days = daysPicker(part, seed?.days as number[] | null | undefined);
      tFields.append(at, days.el);
      if (seed !== undefined) at.value = scalarToInput(seed.at);
      tRead = () => {
        const a = at.value.trim();
        if (a === "") throw new Error(t("rule.errRequired", { field: "at" }));
        const o: ReadObj = { at: a };
        const d = days.read();
        if (d !== null) o.days = d;
        return o;
      };
    } else if (tt === "sun") {
      const ev = named(sel(vocab.sun_events), part, t("rule.event"));
      const off = named(finp(t("rule.phOffset"), 6), part, t("rule.phOffset"));
      off.value = "0";
      const days = daysPicker(part, seed?.days as number[] | null | undefined);
      tFields.append(ev, off, days.el);
      if (seed !== undefined) {
        if (typeof seed.event === "string") ev.value = seed.event;
        if (seed.offset_min !== undefined) off.value = scalarToInput(seed.offset_min);
      }
      tRead = () => {
        const o: ReadObj = {
          event: ev.value,
          offset_min: off.value.trim() === "" ? 0 : num(off.value, "offset"),
        };
        const d = days.read();
        if (d !== null) o.days = d;
        return o;
      };
    } else if (tt === "presence") {
      const mac = named(finp("aa:bb:cc:dd:ee:ff", 17), part, "MAC");
      const ev = named(sel(vocab.presence_events), part, t("rule.event"));
      tFields.append(mac, ev);
      if (seed !== undefined) {
        mac.value = scalarToInput(seed.mac);
        if (typeof seed.event === "string") ev.value = seed.event;
      }
      tRead = () => {
        const m = mac.value.trim();
        if (m === "") throw new Error(t("rule.errRequired", { field: "mac" }));
        return { mac: m, event: ev.value };
      };
    } else if (tt === "household") {
      const st = named(
        sel(vocab.household_trigger_states ?? ["occupied", "empty", "any"], householdStateLabel),
        part,
        t("tbl.state"),
      );
      tFields.append(st);
      if (seed !== undefined && typeof seed.state === "string") st.value = seed.state;
      tRead = () => ({ state: st.value });
    } else {
      const expr = named(finp("* * * * *", 14), part, "cron");
      tFields.append(expr);
      if (seed !== undefined) expr.value = scalarToInput(seed.expr);
      tRead = () => {
        const e = expr.value.trim();
        if (e === "") throw new Error(t("rule.errRequired", { field: "expr" }));
        return { expr: e };
      };
    }
  };
  tType.addEventListener("change", () => {
    buildTrigger();
  });
  buildTrigger();
  line();

  // conditions (0+)
  const condLbl = document.createElement("span");
  condLbl.textContent = `${t("rule.conditions")} `;
  condLbl.style.color = "#555";
  box.appendChild(condLbl);
  const condBox = document.createElement("span");
  box.appendChild(condBox);
  const conds: { read: () => Predicate | TimeWindow | HouseholdGuard }[] = [];
  // Add one condition row (a state predicate, time_window, or household guard) with its own ✕ remove button.
  const addCondRow = (editor: { el: HTMLElement; read: () => Predicate | TimeWindow | HouseholdGuard }): void => {
    const row = document.createElement("span");
    row.style.marginRight = "0.3rem";
    const entry = { read: editor.read };
    const rm = document.createElement("button");
    rm.type = "button";
    rm.textContent = "×";
    rm.title = t("rule.remove");
    named(rm, t("auto.conditions"), t("rule.remove"));
    rm.addEventListener("click", () => {
      condBox.removeChild(row);
      numberRows(condBox, t("auto.conditions"));
      const i = conds.indexOf(entry);
      if (i >= 0) conds.splice(i, 1);
    });
    row.append(editor.el, rm);
    condBox.appendChild(row);
    numberRows(condBox, t("auto.conditions"));
    conds.push(entry);
  };
  const addCondBtn = document.createElement("button");
  addCondBtn.type = "button";
  addCondBtn.textContent = t("rule.addCondition");
  addCondBtn.addEventListener("click", () => { addCondRow(predicateEditor(vocab, t("auto.conditions"))); });
  const addWindowBtn = document.createElement("button");
  addWindowBtn.type = "button";
  addWindowBtn.style.marginLeft = "0.3rem";
  addWindowBtn.textContent = t("rule.addWindow");
  addWindowBtn.addEventListener("click", () => { addCondRow(timeWindowEditor()); });
  box.append(addCondBtn, addWindowBtn);
  if (vocab.condition_types.includes("household")) {
    const addHouseholdBtn = document.createElement("button");
    addHouseholdBtn.type = "button";
    addHouseholdBtn.style.marginLeft = "0.3rem";
    addHouseholdBtn.textContent = t("rule.addHousehold");
    addHouseholdBtn.addEventListener("click", () => { addCondRow(householdEditor(vocab)); });
    box.appendChild(addHouseholdBtn);
  }
  line();

  // actions (1+) — klima offered as a friendly preset when a klima.ir is loaded
  const actLbl = document.createElement("span");
  actLbl.textContent = `${t("rule.actions")} `;
  actLbl.style.color = "#555";
  box.appendChild(actLbl);
  const actBox = document.createElement("span");
  box.appendChild(actBox);
  const acts: { read: () => ReadObj }[] = [];
  let currentKlima = klima;
  let touched = false;
  for (const event of ["input", "change", "click"]) box.addEventListener(event, () => { touched = true; });
  // `seed` (a saved action) pre-fills the row when reconstructing. A saved `ir` action reconstructs as
  // the generic `ir` editor (lossless), never as the `klima` preset — that preset is authoring-only.
  const addAction = (seed?: RuleAction): void => {
    const shownKlima = currentKlima; // the row keeps what it was built from
    const klimaModes = Object.keys(shownKlima.power_on ?? {}).sort();
    const row = document.createElement("span");
    row.style.marginRight = "0.3rem";
    const part = t("auto.actions");
    const op = sel(
      (klimaModes.length > 0 ? ["klima"] : []).concat([
        "switch",
        "level",
        "cover",
        "thermostat",
        "thermostat_power",
        "ir",
      ]),
    );
    named(op, part, "");
    const fields = document.createElement("span");
    let aRead: () => ReadObj = () => ({});
    // `s` seeds the per-op fields ONLY on the initial build; a manual op-type change rebuilds empty
    // (mirrors the trigger), so switching op never re-applies the loaded rule's stale values.
    const buildAct = (s?: RuleAction): void => {
      fields.replaceChildren();
      const k = op.value;
      if (k === "klima") {
        const mode = named(sel(klimaModes.concat(["off"])), part, t("ctl.mode"));
        const temp = named(sel([]), part, t("user.temperature"));
        const fill = (): void => {
          temp.replaceChildren();
          temp.style.display = mode.value === "off" ? "none" : "";
          for (const c of shownKlima.power_on?.[mode.value] ?? []) opt(temp, String(c), `${String(c)}°`);
        };
        mode.addEventListener("change", fill);
        fields.append(mode, temp);
        fill();
        // the idempotent power-on signal `on_<mode>_<temp>` (or `off`) — an `ir` action under the hood.
        aRead = () => ({
          op: "ir",
          file: shownKlima.file,
          button: mode.value === "off" ? "off" : `on_${mode.value}_${temp.value}`,
        });
      } else if (k === "ir") {
        const file = named(finp("/ext/infrared/x.ir", 18), part, t("rule.file"));
        const btn = named(finp(t("rule.phButton"), 10), part, t("rule.phButton"));
        fields.append(file, btn);
        if (s !== undefined) {
          file.value = scalarToInput(s.file);
          btn.value = scalarToInput(s.button);
        }
        aRead = () => {
          const f = file.value.trim();
          const b = btn.value.trim();
          if (f === "" || b === "") throw new Error(t("rule.errRequired", { field: "file+button" }));
          return { op: "ir", file: f, button: b };
        };
      } else if (k === "switch" || k === "thermostat_power") {
        const node = nodeInput(part);
        const on = named(sel(["on", "off"]), part, t("tbl.state"));
        // `switch` can act on ONE gang of a multi-gang switch; thermostat_power is always whole-node.
        const endpoint = k === "switch" ? gangSelect(part) : null;
        fields.append(node, on);
        if (endpoint !== null) fields.append(endpoint);
        if (s !== undefined) {
          node.value = scalarToInput(s.node);
          on.value = s.on === false ? "off" : "on";
          if (endpoint !== null && s.endpoint !== undefined) endpoint.value = scalarToInput(s.endpoint);
        }
        aRead = () => {
          const n = parseNode(node.value);
          if (n === null) throw new Error(t("rule.errRequired", { field: "node" }));
          const act: ReadObj = { op: k, node: n, on: on.value === "on" };
          if (endpoint !== null && endpoint.value !== "") act.endpoint = Number(endpoint.value); // one gang
          return act;
        };
      } else if (k === "level" || k === "cover") {
        const node = nodeInput(part);
        const value = named(finp(t("rule.phValue"), 5), part, t("rule.phValue"));
        fields.append(node, value);
        if (s !== undefined) {
          node.value = scalarToInput(s.node);
          value.value = scalarToInput(s.value);
        }
        aRead = () => {
          const n = parseNode(node.value);
          if (n === null) throw new Error(t("rule.errRequired", { field: "node" }));
          return { op: k, node: n, value: num(value.value, `${k} value`) };
        };
      } else {
        const node = nodeInput(part);
        const c = named(finp("°C", 5), part, t("user.temperature"));
        fields.append(node, c);
        if (s !== undefined) {
          node.value = scalarToInput(s.node);
          c.value = scalarToInput(s.celsius);
        }
        aRead = () => {
          const n = parseNode(node.value);
          if (n === null) throw new Error(t("rule.errRequired", { field: "node" }));
          return { op: "thermostat", node: n, celsius: num(c.value, "celsius") };
        };
      }
    };
    op.addEventListener("change", () => {
      buildAct();
      numberRows(actBox, part);
    });
    if (seed !== undefined && typeof seed.op === "string") op.value = seed.op;
    buildAct(seed);
    const entry = { read: () => aRead() };
    const rm = document.createElement("button");
    rm.type = "button";
    rm.textContent = "×";
    rm.title = t("rule.remove");
    named(rm, part, t("rule.remove"));
    rm.addEventListener("click", () => {
      if (acts.length <= 1) return; // always keep at least one action
      actBox.removeChild(row);
      numberRows(actBox, part);
      const i = acts.indexOf(entry);
      if (i >= 0) acts.splice(i, 1);
    });
    row.append(op, fields, rm);
    actBox.appendChild(row);
    numberRows(actBox, part);
    acts.push(entry);
  };
  const addActBtn = document.createElement("button");
  addActBtn.type = "button";
  addActBtn.textContent = t("rule.addAction");
  addActBtn.addEventListener("click", () => {
    addAction();
  });
  box.appendChild(addActBtn);
  addAction();
  line();

  // build → JSON (operator reviews, then "Save rule" validates server-side)
  const buildBtn = document.createElement("button");
  buildBtn.type = "button";
  buildBtn.textContent = t("rule.buildJson");
  const formStatus = document.createElement("span");
  formStatus.className = "status";
  formStatus.style.marginLeft = "0.5rem";
  buildBtn.addEventListener("click", () => {
    try {
      const id = idIn.value.trim();
      if (id === "") throw new Error(t("rule.errIdRequired"));
      const modes = vocab.modes.filter((m) => modeBoxes.get(m)?.checked === true);
      if (modes.length === 0) throw new Error(t("rule.errSelectMode"));
      const rule = {
        id,
        enabled: enIn.checked,
        modes,
        debounce: dbIn.value.trim() === "" ? 0 : num(dbIn.value, "debounce"),
        trigger: Object.assign({ type: tType.value }, tRead()),
        conditions: conds.map((c) => c.read()),
        actions: acts.map((a) => a.read()),
      };
      output.value = JSON.stringify(rule, null, 2);
      formStatus.textContent = t("rule.built");
      formStatus.className = "status";
    } catch (e) {
      formStatus.textContent = `✗ ${e instanceof Error ? e.message : t("rule.errGeneric")}`;
      formStatus.className = "status err";
    }
  });
  box.append(buildBtn, formStatus);

  // ---- imperative handle (A3): reconstruct the form from a saved rule ----
  const setModes = (modes?: string[]): void => {
    const want = modes !== undefined ? new Set(modes) : null; // undefined → all (backend default)
    for (const [m, cb] of modeBoxes) cb.checked = want === null || want.has(m);
  };
  const clearConds = (): void => {
    condBox.replaceChildren();
    conds.length = 0;
  };
  const clearActs = (): void => {
    actBox.replaceChildren();
    acts.length = 0;
  };
  const setStatus = (text: string, isErr: boolean): void => {
    formStatus.textContent = text;
    formStatus.className = isErr ? "status err" : "status";
  };

  const reset = (): void => {
    idIn.value = "";
    enIn.checked = true;
    dbIn.value = "0";
    setModes(undefined);
    tType.value = vocab.trigger_types[0] ?? "scene";
    buildTrigger();
    clearConds();
    clearActs();
    addAction();
    buildBtn.disabled = false;
    setStatus("", false);
    touched = false;
  };

  const loadRule = (rule: Rule): RuleFormLoadReport => {
    const report = fillFrom(rule);
    touched = true;
    return report;
  };

  const fillFrom = (rule: Rule): RuleFormLoadReport => {
    const reason = reconstructionBlocker(rule, vocab);
    if (reason !== null) {
      // raw-only: clear the wizard so it can't misrepresent the saved rule, and disable Build JSON so a
      // partial reconstruction can't overwrite it. The JSON textarea (already holding the rule) is the truth.
      reset();
      buildBtn.disabled = true;
      setStatus(`⚠ ${t("rule.cantReconstruct", { what: reason })}`, true);
      return { mode: "raw-only", reason };
    }
    idIn.value = rule.id;
    enIn.checked = rule.enabled;
    dbIn.value = String(rule.debounce);
    setModes(rule.modes);
    tType.value = rule.trigger.type;
    buildTrigger(rule.trigger);
    clearConds();
    for (const c of Array.isArray(rule.conditions) ? rule.conditions : []) {
      const o = c as Record<string, unknown>;
      if (o.type === "time_window") {
        addCondRow(timeWindowEditor(o as unknown as TimeWindow));
      } else if (o.type === "household") {
        addCondRow(householdEditor(vocab, o as unknown as HouseholdGuard));
      } else {
        addCondRow(predicateEditor(
          vocab,
          t("auto.conditions"),
          o as { node?: number; field: string; op: string; value: unknown; endpoint?: number },
        ));
      }
    }
    clearActs();
    for (const a of rule.actions) addAction(a);
    if (acts.length === 0) addAction(); // a saved rule always has ≥1 action, but never leave zero rows
    buildBtn.disabled = false;
    setStatus(t("rule.loadedToForm"), false);
    return { mode: "loaded" };
  };

  const handle: RuleFormHandle = { loadRule, reset };
  FORM_UPDATES.set(box, (nextKlima, nextDevices) => {
    const klimaChanged = nextKlima.file !== currentKlima.file;
    currentKlima = nextKlima;
    if (klimaChanged && !touched) reset(); // its first action row offers the air conditioning
    const next = nodeDatalist(nextDevices);
    if (next.isEqualNode(nodes)) return; // an open suggestion list stays open
    nodes.replaceWith(next);
    nodes = next;
  });
  FORM_HANDLES.set(box, handle); // re-renders return this same handle (built once)
  box.dataset.built = "1";
  return handle;
}
