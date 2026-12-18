import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AlarmAccessError } from "./alarm";
import { fetchPresenceHistory, setPresenceHistoryConsent } from "./api/client";
import type { AlarmPresenceHistory } from "./api/types";
import { historyDays, mountPresenceHistory, piecesOf, type PresenceHistoryApi } from "./presence-history";
import { nth, q, qa } from "./test-dom";

const at = (day: number, hour: number, minute = 0): number => new Date(2027, 0, day, hour, minute).getTime() / 1000;

function history(overrides: Partial<AlarmPresenceHistory> = {}): AlarmPresenceHistory {
  return {
    recorded_since: at(1, 0),
    can_accept: true,
    retention_days: 90,
    start: at(4, 12),
    end: at(6, 12),
    people: [
      {
        username: "anna", recorded_since: at(1, 0), spans: [
          { state: "home", start: at(5, 18), end: at(6, 8, 10) },
          { state: "away", start: at(6, 8, 10), end: at(6, 12) },
        ],
      },
      { username: "ben", recorded_since: null, spans: [] },
    ],
    ...overrides,
  };
}

const none = history({ recorded_since: null, people: [] });
let box: HTMLElement;

function mounted(overrides: Partial<PresenceHistoryApi> = {}): ReturnType<typeof mountPresenceHistory> {
  return mountPresenceHistory(box, {
    fetchHistory: () => Promise.resolve(history()),
    setConsent: () => Promise.resolve({ ok: true, recorded_since: null }),
    confirm: () => true,
    ...overrides,
  });
}

const settle = async (): Promise<void> => { for (let i = 0; i < 20; i++) await Promise.resolve(); };

beforeEach(() => {
  box = document.createElement("div");
  document.body.appendChild(box);
});

afterEach(() => {
  document.body.replaceChildren();
  vi.unstubAllGlobals();
});

describe("days and pieces", () => {
  it("lists local days, newest first", () => {
    expect(historyDays(at(4, 12), at(6, 12)).map((day) => day.start / 1000)).toEqual([at(6, 0), at(5, 0)]);
    expect(historyDays(at(4, 0), at(5, 0))).toHaveLength(1);
    expect(historyDays(at(4, 6), at(4, 9))).toHaveLength(1); // nothing but a part of a day
  });

  it("starts the day after one without a midnight at its midnight", () => {
    vi.stubEnv("TZ", "America/Santiago"); // summer time starts at midnight on 6 September 2026
    try {
      const days = historyDays(Date.UTC(2026, 8, 5, 12) / 1000, Date.UTC(2026, 8, 8, 12) / 1000);
      expect(days.map((day) => new Date(day.start).getHours())).toEqual([0, 0, 1]);
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it("cuts a span at midnight and leaves out an unknown state", () => {
    const spans = [
      { state: "home", start: at(5, 18), end: at(6, 8) },
      { state: "holiday", start: at(6, 9), end: at(6, 10) },
    ] as AlarmPresenceHistory["people"][number]["spans"];
    const [today, yesterday] = historyDays(at(5, 0), at(6, 12));
    if (today === undefined || yesterday === undefined) throw new Error("two days expected");
    expect(piecesOf(spans, today)).toEqual([{ state: "home", start: today.start, end: at(6, 8) * 1000 }]);
    expect(piecesOf(spans, yesterday)).toEqual([{ state: "home", start: at(5, 18) * 1000, end: yesterday.end }]);
  });
});

describe("presence history", () => {
  it("asks for the person's own agreement first and then shows the timeline", async () => {
    let page = none;
    const setConsent = vi.fn<PresenceHistoryApi["setConsent"]>(() => {
      page = history();
      return Promise.resolve({ ok: true, recorded_since: at(1, 0) });
    });
    const handle = mounted({ fetchHistory: () => Promise.resolve(page), setConsent });
    expect(box.hidden).toBe(true);
    await handle.refresh();
    expect(box.hidden).toBe(false);
    expect(box.textContent).toContain("90 days");
    expect(qa(box, ".history-bar")).toHaveLength(0);
    const accept = q<HTMLButtonElement>(box, "button");
    expect(accept.textContent).toBe("Keep my history");
    accept.focus();
    accept.click();
    await settle();
    expect(setConsent).toHaveBeenCalledExactlyOnceWith(true);
    expect(qa(box, ".history-bar").length).toBeGreaterThan(0);
    expect(document.activeElement).toBe(q(box, "button"));
  });

  it("draws each day, says it as a list, and names who has not agreed", async () => {
    await mounted().refresh();
    expect(qa(box, ".history-day")).toHaveLength(2);
    const today = nth<HTMLElement>(box, ".history-day", 0);
    const [night, morning] = qa<HTMLElement>(today, ".history-bar");
    expect(night?.dataset.state).toBe("home");
    expect(morning?.dataset.state).toBe("away");
    expect(parseFloat(morning?.style.insetInlineStart ?? "")).toBeCloseTo((8 + 10 / 60) / 24 * 100, 3);
    expect(qa(box, ".history-user").map((user) => user.textContent)).toEqual(["anna", "anna"]);
    const plain = qa(box, "details li").map((item) => item.textContent.replace(/[\u2066-\u2069]/g, ""));
    expect(plain).toEqual(["anna: home · 00:00–08:10", "anna: away · 08:10–12:00", "anna: home · 18:00–24:00"]);
    expect(box.textContent.replace(/[\u2066-\u2069]/g, "")).toContain("ben hasn’t agreed to a history.");
    morning?.dispatchEvent(new Event("pointerover"));
    expect(q(box, ".history-readout").textContent.replace(/[\u2066-\u2069]/g, "")).toBe("anna: away · 08:10–12:00");
  });

  it("keeps an open list and its nodes while only seconds have passed, and the list open after a change", async () => {
    let page = history();
    const handle = mounted({ fetchHistory: () => Promise.resolve(page) });
    await handle.refresh();
    const list = q<HTMLDetailsElement>(box, "details");
    list.open = true;
    list.dispatchEvent(new Event("toggle"));
    // As the server does it: the span that still goes on ends now.
    const anna = { username: "anna", recorded_since: at(1, 0) };
    page = history({
      start: page.start + 5, end: page.end + 5,
      people: [
        { ...anna, spans: [
          { state: "home", start: at(5, 18), end: at(6, 8, 10) }, { state: "away", start: at(6, 8, 10), end: page.end + 5 },
        ] },
        { username: "ben", recorded_since: null, spans: [] },
      ],
    });
    await handle.refresh();
    expect(q(box, "details")).toBe(list);
    page = history({ end: page.end + 120 });
    await handle.refresh();
    expect(q(box, "details")).not.toBe(list);
    expect(q<HTMLDetailsElement>(box, "details").open).toBe(true);
  });

  it("deletes only after a confirmation", async () => {
    const setConsent = vi.fn<PresenceHistoryApi["setConsent"]>(() => Promise.resolve({ ok: true, recorded_since: null }));
    const confirm = vi.fn(() => false);
    await mounted({ setConsent, confirm }).refresh();
    const stop = q<HTMLButtonElement>(box, "button");
    stop.click();
    expect(setConsent).not.toHaveBeenCalled();
    confirm.mockReturnValue(true);
    stop.click();
    stop.click();
    await settle();
    expect(setConsent).toHaveBeenCalledExactlyOnceWith(false);
  });

  it.each([() => Promise.resolve(null), () => Promise.reject(new Error("offline"))])(
    "says that a change was not saved and lets the person try again", async (setConsent) => {
      await mounted({ fetchHistory: () => Promise.resolve(none), setConsent }).refresh();
      const accept = q<HTMLButtonElement>(box, "button");
      accept.click();
      expect(accept.disabled).toBe(true);
      await settle();
      expect(q(box, "[role=status]").textContent).toBe("Couldn’t save the change — try again");
      expect(accept.disabled).toBe(false);
    },
  );

  it("keeps what it shows when a read fails, and hides without access", async () => {
    const fetchHistory = vi.fn<PresenceHistoryApi["fetchHistory"]>(() => Promise.resolve(history()));
    const handle = mounted({ fetchHistory });
    await handle.refresh();
    fetchHistory.mockResolvedValueOnce(null);
    await handle.refresh();
    expect(q(box, "[role=status]").textContent).toBe("Couldn’t load the history — try again");
    expect(qa(box, ".history-day")).toHaveLength(2);
    await handle.refresh();
    expect(q(box, "[role=status]").textContent).toBe("");
    fetchHistory.mockRejectedValueOnce(new AlarmAccessError(403));
    await handle.refresh();
    expect(box.hidden).toBe(true);
  });

  it("shows no deleted history although the next read fails", async () => {
    const fetchHistory = vi.fn<PresenceHistoryApi["fetchHistory"]>(() => Promise.resolve(history()));
    await mounted({ fetchHistory }).refresh();
    fetchHistory.mockResolvedValue(null);
    q<HTMLButtonElement>(box, "button").click();
    await settle();
    expect(qa(box, ".history-day")).toHaveLength(0);
    expect(q(box, "button").textContent).toBe("Keep my history");
    expect(q(box, "[role=status]").textContent).toBe("Couldn’t load the history — try again");
  });

  it("offers nothing to somebody outside the household, except ending an earlier agreement", async () => {
    let page = { ...none, can_accept: false };
    const handle = mounted({ fetchHistory: () => Promise.resolve(page) });
    await handle.refresh();
    expect(box.hidden).toBe(true);
    page = { ...page, recorded_since: at(1, 0) };
    await handle.refresh();
    expect(box.hidden).toBe(false);
    expect(q(box, "button").textContent).toBe("Stop and delete my history");
  });

  it("ignores an answer that a later read has overtaken", async () => {
    const answers: ((page: AlarmPresenceHistory) => void)[] = [];
    const handle = mounted({ fetchHistory: () => new Promise((resolve) => answers.push(resolve)) });
    const reads = [handle.refresh(), handle.refresh()];
    answers[1]?.(history());
    answers[0]?.(none);
    await Promise.all(reads);
    expect(qa(box, ".history-day")).toHaveLength(2);
  });

  it("asks window.confirm by default", async () => {
    const confirm = vi.fn(() => false);
    vi.stubGlobal("confirm", confirm);
    await mountPresenceHistory(box, {
      fetchHistory: () => Promise.resolve(history()), setConsent: () => Promise.resolve(null),
    }).refresh();
    q<HTMLButtonElement>(box, "button").click();
    expect(confirm).toHaveBeenCalledOnce();
  });
});

describe("requests", () => {
  it("negotiates the contract, and sends nobody's name", async () => {
    const fetchMock = vi.fn<typeof fetch>(() => Promise.resolve(Response.json(history())));
    vi.stubGlobal("fetch", fetchMock);
    await fetchPresenceHistory();
    await setPresenceHistoryConsent(true);
    await setPresenceHistoryConsent(false);
    const headers = { "X-Hestia-Contract-Version": "0.106.0" };
    expect(fetchMock.mock.calls.map(([, init]) => init)).toEqual([
      { headers }, { method: "PUT", headers }, { method: "DELETE", headers },
    ]);
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 503 }));
    expect(await setPresenceHistoryConsent(true)).toBeNull();
    fetchMock.mockRejectedValueOnce(new Error("offline"));
    expect(await setPresenceHistoryConsent(true)).toBeNull();
  });
});
