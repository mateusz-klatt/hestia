import type { ControlResult, IrButton, Klima, KlimaState } from "./api/types";
import { t } from "./i18n";
import type { MessageKey } from "./i18n/locales/en";
import { fmtTemp } from "./render/format";

/** Transmits a saved Flipper signal (`{file, button}`); normalised result (never rejects). */
export type PostIr = (file: string, button: string) => Promise<ControlResult>;

/** Pictogram per A/C mode; an unknown mode falls back to the snowflake (the panel's identity). */
const MODE_ICON: Record<string, string> = { cool: "❄️", heat: "🔥", auto: "🔄", dry: "💨", fan: "💨" };

/** i18n key per known A/C mode; an unknown mode keeps its raw name as the label. */
const MODE_KEY: Record<string, MessageKey> = {
  cool: "klima.cool",
  heat: "klima.heat",
  auto: "klima.auto",
  dry: "klima.dry",
  fan: "klima.fan",
};

/** Localised label for a mode, falling back to the raw mode name when it isn't a known one. */
function modeLabel(mode: string): string {
  const key = MODE_KEY[mode];
  return key !== undefined ? t(key) : mode;
}

/**
 * The current A/C state as a compact pictogram line for the klima panel:
 * `❄️ 22.0°` (cooling), `🔥 24.0°` (heating), `🔄 20.0°` (auto), `⏻` (off), or just
 * `❄️` when never commanded (the panel's identity, no known state). The temperature
 * renders in the user's scale (C/F/K) via `fmtTemp`; the device/IR signal stay Celsius.
 */
export function formatKlimaState(state: KlimaState | null): string {
  if (state === null) return "❄️"; // unknown → A/C identity only
  if (!state.power) return "⏻"; // off (the backend retains mode/temp for future "resume" UX)
  const icon = state.mode !== null ? (MODE_ICON[state.mode] ?? "❄️") : "❄️";
  return state.temp !== null ? `${icon} ${fmtTemp(state.temp)}` : icon;
}

/** Update every built klima panel's status pictogram (both the rooms + admin panels). */
export function applyKlimaState(boxes: Iterable<HTMLElement>, state: KlimaState | null): void {
  const text = formatKlimaState(state);
  for (const box of boxes) {
    const el = box.querySelector<HTMLElement>(".klima-state");
    if (el !== null) el.textContent = text;
  }
}

/**
 * Build the configured one-tap IR buttons into `box`, once per set of buttons:
 * those of an inactive air conditioner come and go. Each button transmits its saved signal and
 * shows a shared ✓/✗ status. No buttons when none are configured.
 */
export function renderIrButtons(box: HTMLElement, buttons: IrButton[], postIr: PostIr): void {
  const built = buttons.length === 0 ? undefined : JSON.stringify(buttons);
  if (box.dataset.built === built) return;
  box.replaceChildren();
  delete box.dataset.built;
  if (built === undefined) return;
  box.dataset.built = built;
  const status = document.createElement("span");
  status.className = "status";
  status.style.marginLeft = "0.5rem";
  // One transmit at a time: a shared lock disables ALL IR buttons for the
  // round-trip (the Flipper transmit is single-owner anyway), so quick taps on
  // different buttons can't overlap or race the shared status span.
  const btns: HTMLButtonElement[] = [];
  let busy = false;
  const send = async (b: IrButton): Promise<void> => {
    if (busy) return;
    busy = true;
    for (const x of btns) x.disabled = true;
    status.textContent = "…";
    try {
      const res = await postIr(b.file, b.button);
      status.textContent = res.ok ? `✓ ${b.label}` : `✗ ${res.error ?? t("ctl.failed")}`;
    } finally {
      busy = false;
      for (const x of btns) x.disabled = false;
    }
  };
  for (const b of buttons) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = b.label;
    btn.style.marginRight = "0.4rem";
    btn.addEventListener("click", () => {
      void send(b);
    });
    btns.push(btn);
    box.appendChild(btn);
  }
  box.appendChild(status);
}

/**
 * Build the LG A/C panel into `box` from the parsed klima signal map (built
 * once). Data-driven, no hard-coded modes: a [mode ▾][temp ▾] + "Ustaw" sends
 * the idempotent power-on signal `on_<mode>_<temp>`, and "Wyłącz" sends `off`.
 * A shared in-flight lock disables every button for the round-trip. Nothing is
 * built when the map is empty / has no usable signals.
 */
export function renderKlima(box: HTMLElement, klima: Klima, postIr: PostIr): void {
  if (klima.file === undefined && box.dataset.built !== undefined) {
    // Marked as inactive while the page is open.
    box.replaceChildren();
    delete box.dataset.built;
  }
  if (box.dataset.built !== undefined) return;
  const programs = klima.power_on ?? {};
  const file = klima.file;
  const modeNames = Object.keys(programs).sort();
  const canOff = (klima.presets ?? []).includes("off");
  if (file === undefined || (modeNames.length === 0 && !canOff)) return;
  box.dataset.built = "1";

  // Leading status pictogram — updated live by `applyKlimaState` (replaces the old static ❄️ label;
  // defaults to ❄️ = the A/C identity until the first command / discovery snapshot fills it in).
  const stateLabel = document.createElement("span");
  stateLabel.className = "klima-state";
  stateLabel.textContent = formatKlimaState(null);
  box.appendChild(stateLabel);
  // The live `.klima-state` pictogram IS the success/state confirmation now, so we no longer keep a
  // persistent ✓ line (it only reserved empty space). This span is shown ONLY on a FAILED transmit and
  // its CSS reserves no line, so a healthy panel carries no status row at all.
  const status = document.createElement("span");
  status.className = "status";
  status.style.marginLeft = "0.5rem";

  const buttons: HTMLButtonElement[] = [];
  let busy = false;
  // Brief pulse on the state pictogram so a SUCCESSFUL transmit always confirms the tap registered —
  // even an idempotent re-send (same mode/temp already active), where the live state delta is suppressed
  // so the pictogram text doesn't change. Self-clearing so it can replay on the next tap.
  let flashTimer: ReturnType<typeof setTimeout> | undefined;
  const flashState = (): void => {
    stateLabel.classList.add("klima-flash");
    clearTimeout(flashTimer);
    flashTimer = setTimeout(() => {
      stateLabel.classList.remove("klima-flash");
    }, 600);
  };
  const send = async (button: string): Promise<void> => {
    if (busy) return;
    busy = true;
    for (const b of buttons) b.disabled = true;
    status.textContent = ""; // clear any prior error; on success the pictogram (+ a pulse) is the confirmation
    status.className = "status";
    try {
      const res = await postIr(file, button);
      if (res.ok) {
        flashState();
      } else {
        status.textContent = `✗ ${res.error ?? t("ctl.failed")}`;
        status.className = "status err";
      }
    } catch {
      status.textContent = t("ctl.error");
      status.className = "status err";
    } finally {
      busy = false;
      for (const b of buttons) b.disabled = false;
    }
  };

  if (modeNames.length > 0) {
    const mode = document.createElement("select");
    mode.setAttribute("aria-label", t("ctl.mode")); // icon-only panel → name the dropdown for screen readers
    for (const m of modeNames) {
      const o = document.createElement("option");
      o.value = m;                // the IR signal is keyed by the raw mode; only the label is localised
      o.textContent = modeLabel(m);
      mode.appendChild(o);
    }
    const temp = document.createElement("select");
    temp.setAttribute("aria-label", t("user.temperature")); // name the temperature dropdown for screen readers
    const fillTemps = (): void => {
      temp.replaceChildren();
      for (const c of programs[mode.value] ?? []) {
        const o = document.createElement("option");
        o.value = String(c);            // the IR signal is keyed by the Celsius preset; only the label converts
        o.textContent = fmtTemp(c);     // C/F/K per user settings
        temp.appendChild(o);
      }
    };
    mode.addEventListener("change", fillTemps);
    fillTemps();
    const set = document.createElement("button");
    set.type = "button";
    set.textContent = "✓"; // compact icon so the klima row fits one line; label via title/aria
    set.title = t("ctl.set");
    set.setAttribute("aria-label", t("ctl.set"));
    set.addEventListener("click", () => {
      if (mode.value === "" || temp.value === "") return;
      void send(`on_${mode.value}_${temp.value}`);
    });
    buttons.push(set);
    box.append(mode, temp, set);
  }

  if (canOff) {
    const off = document.createElement("button");
    off.type = "button";
    off.textContent = "⏻"; // power-off icon (compact); label via title/aria
    off.title = t("ctl.turnOff");
    off.setAttribute("aria-label", t("ctl.turnOff"));
    off.addEventListener("click", () => {
      void send("off");
    });
    buttons.push(off);
    box.appendChild(off);
  }

  box.appendChild(status);
}
