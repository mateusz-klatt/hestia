/** When each person was home or away, for those who agreed to it (#543): one line per person and day. */
import { AlarmAccessError } from "./alarm";
import type { AlarmPresenceHistory, AlarmPresenceHistoryConsent, AlarmPresenceSpan } from "./api/types";
import { currentLocale, t } from "./i18n";

export interface PresenceHistoryApi {
  fetchHistory: () => Promise<AlarmPresenceHistory | null>;
  /** Only ever for the signed-in person. */
  setConsent: (accepted: boolean) => Promise<AlarmPresenceHistoryConsent | null>;
  /** Confirms the deletion; defaults to `window.confirm`. */
  confirm?: (message: string) => boolean;
}

export interface PresenceHistoryHandle {
  refresh: () => Promise<void>;
}

export interface HistoryDay {
  /** Epoch milliseconds of local midnight, and of the next one: 23 to 25 hours later. */
  start: number;
  end: number;
}

export interface Piece {
  state: AlarmPresenceSpan["state"];
  start: number;
  end: number;
}

const TICK_HOURS = [0, 6, 12, 18, 24] as const;

/**
 * The local days between two epoch seconds, newest first. A first day that began before the period is left out: the
 * time before the period would look like a gap.
 */
export function historyDays(startS: number, endS: number): HistoryDay[] {
  const days: HistoryDay[] = [];
  const day = new Date(startS * 1000);
  day.setHours(0, 0, 0, 0);
  while (day.getTime() < endS * 1000) {
    const start = day.getTime();
    day.setDate(day.getDate() + 1);
    day.setHours(0, 0, 0, 0); // a day that has no midnight starts later, the one after it doesn't
    days.unshift({ start, end: day.getTime() });
  }
  return days.length > 1 ? days.filter((each) => each.start >= startS * 1000) : days;
}

/** What falls into one day, in epoch milliseconds. A state that a newer server may send is a gap. */
export function piecesOf(spans: readonly AlarmPresenceSpan[], day: HistoryDay): Piece[] {
  return spans
    .filter((span) => (["home", "away"] as string[]).includes(span.state))
    .map((span) => ({
      state: span.state, start: Math.max(span.start * 1000, day.start), end: Math.min(span.end * 1000, day.end),
    }))
    .filter((piece) => piece.end > piece.start);
}

function el<K extends keyof HTMLElementTagNameMap>(tag: K, className?: string, text?: string): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (className !== undefined) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function button(text: string, onClick: () => void): HTMLButtonElement {
  const node = el("button", undefined, text);
  node.type = "button";
  node.addEventListener("click", onClick);
  return node;
}

function clock(ms: number, day?: HistoryDay): string {
  if (ms === day?.end) return "24:00"; // the end of this day, not the start of the next one
  return new Date(ms).toLocaleTimeString(currentLocale(), { hour: "2-digit", minute: "2-digit", hour12: false });
}

function stateText(state: Piece["state"], user: string): string {
  return t(state === "home" ? "alarm.member.home" : "alarm.member.away", { user: `\u2068${user}\u2069` });
}

function pieceText(piece: Piece, day: HistoryDay, user: string): string {
  return `${stateText(piece.state, user)} · \u2066${clock(piece.start)}–${clock(piece.end, day)}\u2069`;
}

function place(node: HTMLElement, day: HistoryDay, start: number, end: number): void {
  const share = (ms: number): string => `${String(((ms - day.start) / (day.end - day.start)) * 100)}%`;
  node.style.insetInlineStart = share(start);
  node.style.inlineSize = share(day.start + end - start);
}

export function mountPresenceHistory(box: HTMLElement, api: PresenceHistoryApi): PresenceHistoryHandle {
  const confirm = api.confirm ?? ((message: string): boolean => window.confirm(message));
  const title = el("h3", undefined, t("alarm.history.title"));
  const content = el("div");
  const readout = el("p", "history-readout");
  const status = el("span", "status");
  status.setAttribute("role", "status");
  let generation = 0;
  let painted = "";
  let shown: AlarmPresenceHistory | null = null;
  let saving = false;
  let listOpen = false;

  function fail(text: string): void {
    status.textContent = text;
    status.className = "status err";
  }

  function line(user: string, spans: readonly AlarmPresenceSpan[], day: HistoryDay): HTMLElement {
    const row = el("div", "history-row");
    const track = el("div", "history-track");
    for (const piece of piecesOf(spans, day)) {
      const bar = el("span", "history-bar");
      bar.dataset.state = piece.state;
      place(bar, day, piece.start, piece.end);
      const text = pieceText(piece, day, user);
      bar.addEventListener("pointerover", () => { readout.textContent = text; });
      track.appendChild(bar);
    }
    row.append(el("bdi", "history-user", user), track);
    return row;
  }

  function dayBlock(day: HistoryDay, people: AlarmPresenceHistory["people"]): HTMLElement {
    const block = el("div", "history-day");
    const axis = el("div", "history-axis");
    for (const hour of TICK_HOURS) {
      const at = new Date(day.start);
      at.setHours(hour);
      const tick = el("span", undefined, String(hour).padStart(2, "0"));
      place(tick, day, at.getTime(), at.getTime());
      axis.appendChild(tick);
    }
    block.append(el("h4", undefined, dayLabel(day)), ...people.map((person) => line(person.username, person.spans, day)), axis);
    return block;
  }

  function dayLabel(day: HistoryDay): string {
    return new Date(day.start).toLocaleDateString(currentLocale(), { weekday: "long", day: "numeric", month: "long" });
  }

  /** The same as text, for everybody who can't see or point at the lines. */
  function asList(days: HistoryDay[], people: AlarmPresenceHistory["people"]): HTMLElement {
    const list = el("details");
    list.open = listOpen;
    list.addEventListener("toggle", () => { listOpen = list.open; });
    list.appendChild(el("summary", undefined, t("alarm.history.list")));
    for (const day of days) {
      const entries = people.flatMap((person) =>
        piecesOf(person.spans, day).map((piece) => el("li", undefined, pieceText(piece, day, person.username))));
      if (entries.length === 0) continue;
      const items = el("ul");
      items.append(...entries);
      list.append(el("h4", undefined, dayLabel(day)), items);
    }
    return list;
  }

  function legend(): HTMLElement {
    const keys = el("p", "history-legend");
    for (const state of ["home", "away"] as const) {
      const swatch = el("span", "history-swatch");
      swatch.dataset.state = state;
      const key = el("span");
      key.append(swatch, t(state === "home" ? "alarm.chip.home" : "alarm.chip.away"));
      keys.appendChild(key);
    }
    return keys;
  }

  function paint(history: AlarmPresenceHistory): void {
    shown = history;
    // The period moves on with every read, and so do the spans that reach its ends. Less than a minute can't be seen.
    const key = JSON.stringify({
      ...history, start: 0, end: Math.floor(history.end / 60),
      people: history.people.map((person) => ({
        ...person,
        spans: person.spans.map((span) => [
          span.state, span.start === history.start ? "start" : span.start, span.end === history.end ? "now" : span.end,
        ]),
      })),
    });
    if (key === painted) return;
    painted = key;
    readout.textContent = "";
    if (history.recorded_since === null) {
      content.replaceChildren(
        el("p", undefined, t("alarm.history.explain", { days: String(history.retention_days) })),
        button(t("alarm.history.accept"), () => { void save(true); }),
      );
      return;
    }
    const kept = history.people.filter((person) => person.recorded_since !== null);
    const notKept = history.people.filter((person) => person.recorded_since === null);
    const days = historyDays(history.start, history.end);
    const chart = el("div", "history-chart");
    chart.setAttribute("aria-hidden", "true"); // the list says the same
    chart.append(...days.map((day) => dayBlock(day, kept)));
    content.replaceChildren(
      legend(), readout, chart, asList(days, kept),
      ...notKept.map((person) => el("p", "history-note", t("alarm.history.notKept", { user: `\u2068${person.username}\u2069` }))),
      el("p", "history-note", t("alarm.history.limits")),
      button(t("alarm.history.stop"), () => {
        if (confirm(t("alarm.history.stopConfirm"))) void save(false);
      }),
    );
  }

  async function save(accepted: boolean): Promise<void> {
    if (saving) return;
    saving = true;
    for (const control of content.querySelectorAll("button")) control.disabled = true;
    const result = await api.setConsent(accepted).catch(() => null);
    saving = false;
    for (const control of content.querySelectorAll("button")) control.disabled = false;
    if (result === null) {
      fail(t("alarm.uncounted.error"));
    } else {
      // The history is gone, also if the next read fails.
      if (!accepted && shown !== null) paint({ ...shown, recorded_since: null, people: [] });
      await refresh();
    }
    // Disabling or replacing the button drops the focus.
    if (document.activeElement === document.body) content.querySelector("button")?.focus();
  }

  async function refresh(): Promise<void> {
    const gen = ++generation;
    let history: AlarmPresenceHistory | null;
    try {
      history = await api.fetchHistory();
    } catch (err) {
      if (err instanceof AlarmAccessError && gen === generation) box.hidden = true;
      return;
    }
    if (gen !== generation) return;
    box.hidden = false;
    if (history === null) {
      fail(t("alarm.history.loadError"));
      return;
    }
    status.textContent = "";
    status.className = "status";
    // Somebody outside the alarm's household has nothing to agree to.
    box.hidden = history.recorded_since === null && !history.can_accept;
    paint(history);
  }

  box.hidden = true;
  box.replaceChildren(title, content, status);
  return { refresh };
}
