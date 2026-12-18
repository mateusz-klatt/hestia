import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { t } from "./i18n";
import { renderViewSwitch, storedView, type ViewName, type ViewSwitchEls } from "./view";

// jsdom in this runner does not provide a working localStorage, so stub a Map-backed one. (view.ts
// tolerates a missing/throwing store anyway — that resilience is exercised by the last test.)
function fakeStorage(): Storage {
  const m = new Map<string, string>();
  return {
    get length() {
      return m.size;
    },
    clear: () => {
      m.clear();
    },
    getItem: (k: string) => m.get(k) ?? null,
    key: (i: number) => [...m.keys()][i] ?? null,
    removeItem: (k: string) => m.delete(k),
    setItem: (k: string, v: string) => m.set(k, v),
  };
}

function els(): ViewSwitchEls {
  return {
    switchBox: document.createElement("div"),
    roomsEl: document.createElement("section"),
    eventsEl: document.createElement("section"),
    adminEl: document.createElement("section"),
  };
}

beforeEach(() => {
  vi.stubGlobal("localStorage", fakeStorage());
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("storedView", () => {
  it("defaults to rooms with nothing stored", () => {
    expect(storedView()).toBe("rooms");
  });

  it("returns admin when that is the stored choice", () => {
    localStorage.setItem("hestia.view", "admin");
    expect(storedView()).toBe("admin");
  });

  it("returns events when that is the stored choice", () => {
    localStorage.setItem("hestia.view", "events");
    expect(storedView()).toBe("events");
  });

  it("treats any unknown stored value as the rooms default", () => {
    localStorage.setItem("hestia.view", "garbage");
    expect(storedView()).toBe("rooms");
  });
});

describe("renderViewSwitch", () => {
  it("builds three tabs and shows the rooms view by default (applied once on mount)", () => {
    const e = els();
    const changes: ViewName[] = [];
    renderViewSwitch(e, (v) => changes.push(v));
    const tabs = e.switchBox.querySelectorAll("button");
    expect(tabs).toHaveLength(3);
    expect(e.roomsEl.hidden).toBe(false);
    expect(e.eventsEl.hidden).toBe(true);
    expect(e.adminEl.hidden).toBe(true);
    expect(changes).toEqual(["rooms"]);
    expect(tabs[0]?.getAttribute("aria-pressed")).toBe("true");
    expect(tabs[1]?.getAttribute("aria-pressed")).toBe("false");
    expect(tabs[2]?.getAttribute("aria-pressed")).toBe("false");
  });

  it("restores the persisted admin view on mount", () => {
    localStorage.setItem("hestia.view", "admin");
    const e = els();
    renderViewSwitch(e, () => undefined);
    expect(e.adminEl.hidden).toBe(false);
    expect(e.roomsEl.hidden).toBe(true);
    expect(e.eventsEl.hidden).toBe(true);
  });

  it("restores the persisted events view on mount", () => {
    localStorage.setItem("hestia.view", "events");
    const e = els();
    renderViewSwitch(e, () => undefined);
    expect(e.eventsEl.hidden).toBe(false);
    expect(e.roomsEl.hidden).toBe(true);
    expect(e.adminEl.hidden).toBe(true);
  });

  it("restores the Alarm tab when available and falls back to rooms after access is removed", () => {
    localStorage.setItem("hestia.view", "alarm");
    const alarmEl = document.createElement("section");
    const member = { ...els(), alarmEl };
    renderViewSwitch(member, () => undefined);
    expect(alarmEl.hidden).toBe(false);
    const tabs = [...member.switchBox.querySelectorAll("button")];
    expect(tabs.some((tab) => tab.textContent === `🛡️ ${t("grants.domain.alarm")}`)).toBe(true);
    expect(member.roomsEl.hidden).toBe(true);

    const restricted = els();
    renderViewSwitch(restricted, () => undefined);
    expect(restricted.roomsEl.hidden).toBe(false);
    expect(storedView()).toBe("rooms");
  });

  it("clicking the Advanced tab switches the view, persists it, and notifies onChange", () => {
    const e = els();
    const changes: ViewName[] = [];
    renderViewSwitch(e, (v) => changes.push(v));
    const tabs = e.switchBox.querySelectorAll("button");
    tabs[2]?.click(); // 🔧 Advanced (third tab)
    expect(e.adminEl.hidden).toBe(false);
    expect(e.roomsEl.hidden).toBe(true);
    expect(e.eventsEl.hidden).toBe(true);
    expect(tabs[2]?.getAttribute("aria-pressed")).toBe("true");
    expect(tabs[0]?.getAttribute("aria-pressed")).toBe("false");
    expect(tabs[1]?.getAttribute("aria-pressed")).toBe("false");
    expect(localStorage.getItem("hestia.view")).toBe("admin");
    expect(changes).toEqual(["rooms", "admin"]);
  });

  it("clicking the Activity tab switches to the events view, persists it, and notifies onChange", () => {
    const e = els();
    const changes: ViewName[] = [];
    renderViewSwitch(e, (v) => changes.push(v));
    const tabs = e.switchBox.querySelectorAll("button");
    tabs[1]?.click(); // 📜 Activity (second tab)
    expect(e.eventsEl.hidden).toBe(false);
    expect(e.roomsEl.hidden).toBe(true);
    expect(e.adminEl.hidden).toBe(true);
    expect(tabs[1]?.getAttribute("aria-pressed")).toBe("true");
    expect(tabs[0]?.getAttribute("aria-pressed")).toBe("false");
    expect(tabs[2]?.getAttribute("aria-pressed")).toBe("false");
    expect(localStorage.getItem("hestia.view")).toBe("events");
    expect(changes).toEqual(["rooms", "events"]);
  });

  it("the returned apply switches the view programmatically", () => {
    const e = els();
    const { apply } = renderViewSwitch(e, () => undefined);
    apply("events");
    expect(e.eventsEl.hidden).toBe(false);
    expect(e.roomsEl.hidden).toBe(true);
    apply("admin");
    expect(e.adminEl.hidden).toBe(false);
    expect(e.eventsEl.hidden).toBe(true);
    apply("rooms");
    expect(e.roomsEl.hidden).toBe(false);
    expect(e.eventsEl.hidden).toBe(true);
    expect(e.adminEl.hidden).toBe(true);
  });

  it("setRoomsInRoom flips the rooms tab to the back affordance, and apply resets it", () => {
    const e = els();
    const { apply, setRoomsInRoom } = renderViewSwitch(e, () => undefined);
    const roomsTab = e.switchBox.querySelectorAll("button")[0];
    expect(roomsTab?.textContent).toBe("🏠 Rooms");
    setRoomsInRoom(true);
    expect(roomsTab?.textContent).toBe("← Rooms");
    apply("admin"); // switching views resets the rooms tab label (no stale "← Rooms")
    expect(roomsTab?.textContent).toBe("🏠 Rooms");
  });

  it("survives a throwing localStorage (Safari private mode) — defaults to rooms, no throw", () => {
    vi.stubGlobal("localStorage", {
      getItem: () => {
        throw new Error("storage denied");
      },
      setItem: () => {
        throw new Error("storage denied");
      },
      clear: () => undefined,
      removeItem: () => undefined,
      key: () => null,
      length: 0,
    });
    const e = els();
    expect(() => renderViewSwitch(e, () => undefined)).not.toThrow();
    expect(e.roomsEl.hidden).toBe(false); // defaulted to rooms despite the storage failure
  });

  it("omits the Advanced tab and force-hides the admin section when showAdmin is false (non-admin)", () => {
    const e = els();
    renderViewSwitch(e, () => undefined, { showAdmin: false });
    expect(e.switchBox.querySelectorAll("button")).toHaveLength(2); // 🏠 Rooms + 📜 Activity only
    expect(e.adminEl.hidden).toBe(true);
  });

  it("coerces a persisted admin view back to rooms for a non-admin", () => {
    localStorage.setItem("hestia.view", "admin");
    const e = els();
    const changes: ViewName[] = [];
    renderViewSwitch(e, (v) => changes.push(v), { showAdmin: false });
    expect(e.roomsEl.hidden).toBe(false); // fell back to rooms
    expect(e.adminEl.hidden).toBe(true);
    expect(changes).toEqual(["rooms"]); // onChange got the coerced view
    expect(localStorage.getItem("hestia.view")).toBe("rooms"); // and the coercion was persisted
  });

  it("offers all three tabs when showAdmin is true (the default)", () => {
    const e = els();
    renderViewSwitch(e, () => undefined, { showAdmin: true });
    expect(e.switchBox.querySelectorAll("button")).toHaveLength(3);
  });
  it("restores the calendar tab and hides every other section", () => {
    localStorage.setItem("hestia.view", "calendar");
    const base = els();
    const calendarEl = document.createElement("section");
    const switcher = renderViewSwitch({ ...base, calendarEl }, () => undefined, { showAdmin: false });
    expect(calendarEl.hidden).toBe(false);
    expect(base.roomsEl.hidden).toBe(true);
    expect(base.eventsEl.hidden).toBe(true);
    expect(base.adminEl.hidden).toBe(true);
    expect(base.switchBox.querySelectorAll("button")).toHaveLength(3);
    switcher.apply("rooms");
    expect(calendarEl.hidden).toBe(true);
  });

  it("keeps the budget tab hidden and unreachable until the server confirms it", () => {
    localStorage.setItem("hestia.view", "budget");
    const base = els();
    const budgetEl = document.createElement("section");
    const changes: ViewName[] = [];
    const switcher = renderViewSwitch({ ...base, budgetEl }, (view) => changes.push(view));
    const budgetBtn = [...base.switchBox.querySelectorAll("button")].find((btn) => btn.textContent.includes("Budget"));
    expect(budgetBtn?.hidden).toBe(true);
    expect(budgetEl.hidden).toBe(true);
    expect(base.roomsEl.hidden).toBe(false);
    expect(localStorage.getItem("hestia.view")).toBe("budget");
    switcher.apply("budget");
    expect(budgetEl.hidden).toBe(true);
    switcher.setBudgetAvailable(true);
    expect(budgetBtn?.hidden).toBe(false);
    expect(budgetEl.hidden).toBe(false);
    expect(changes.at(-1)).toBe("budget");
    switcher.setBudgetAvailable(false);
    expect(budgetBtn?.hidden).toBe(true);
    expect(budgetEl.hidden).toBe(true);
    expect(base.roomsEl.hidden).toBe(false);
    switcher.setBudgetAvailable(false);
    expect(changes.at(-1)).toBe("rooms");
  });

  it("ignores budget availability when no budget section exists", () => {
    const base = els();
    const switcher = renderViewSwitch(base, () => undefined);
    switcher.setBudgetAvailable(true);
    switcher.apply("budget");
    expect(base.roomsEl.hidden).toBe(false);
  });

  it("does not jump to the budget when another view was chosen", () => {
    localStorage.setItem("hestia.view", "events");
    const base = els();
    const budgetEl = document.createElement("section");
    const switcher = renderViewSwitch({ ...base, budgetEl }, () => undefined);
    switcher.setBudgetAvailable(true);
    expect(base.eventsEl.hidden).toBe(false);
    expect(budgetEl.hidden).toBe(true);
  });

  it("keeps all five Polish app tabs readable and non-truncated on mobile (393 px) in style.css", async () => {
    const prevLang = document.documentElement.lang;
    document.documentElement.lang = "pl";
    try {
      const { loadLocale } = await import("./i18n");
      await loadLocale("pl");
      const base = els();
      base.switchBox.className = "view-switch";
      const calendarEl = document.createElement("section");
      const budgetEl = document.createElement("section");
      const switcher = renderViewSwitch({ ...base, calendarEl, budgetEl }, () => undefined);
      switcher.setBudgetAvailable(true);
      switcher.apply("budget");

      const tabs = [...base.switchBox.querySelectorAll("button")];
      expect(tabs.map((btn) => btn.textContent)).toEqual([
        "🏠 Pokoje",
        "📜 Dziennik",
        "📅 Kalendarz",
        "💰 Budżet",
        "🔧 Zaawansowane",
      ]);
      expect(tabs.filter((btn) => btn.getAttribute("aria-pressed") === "true")).toHaveLength(1);
      expect(tabs.find((btn) => btn.classList.contains("active"))?.textContent).toBe("💰 Budżet");

      const fsModule = "node:fs";
      const { readFileSync } = (await import(/* @vite-ignore */ fsModule)) as {
        readFileSync: (path: string, encoding: "utf8") => string;
      };
      const css = readFileSync("src/style.css", "utf8");
      const mobileViewBlock = css.slice(css.indexOf(".view-tab.active"), css.indexOf(".room-grid"));
      expect(mobileViewBlock).toMatch(/\.view-switch\s*\{[^}]*flex-wrap:\s*wrap/);
      expect(mobileViewBlock).not.toMatch(/flex-wrap:\s*nowrap/);
      expect(mobileViewBlock).not.toMatch(/text-overflow:\s*ellipsis/);
      expect(mobileViewBlock).not.toMatch(/overflow:\s*hidden/);

      // Apply the base + @media (max-width: 640px) view-switch rules in jsdom to verify computed styles.
      const mediaMatch = /@media\s*\(max-width:\s*640px\)\s*\{([\s\S]*?)\n\}/.exec(mobileViewBlock);
      expect(mediaMatch).not.toBeNull();
      const styleEl = document.createElement("style");
      styleEl.textContent = `${css.slice(css.indexOf(".view-switch"), css.indexOf(".view-tab.active"))}\n${mediaMatch?.[1] ?? ""}`;
      document.head.append(styleEl);
      document.body.append(base.switchBox);
      try {
        expect(getComputedStyle(base.switchBox).flexWrap).toBe("wrap");
        for (const tab of tabs) {
          const st = getComputedStyle(tab);
          expect(st.overflow).not.toBe("hidden");
          expect(st.textOverflow).not.toBe("ellipsis");
          expect(st.whiteSpace).toBe("normal");
        }
      } finally {
        base.switchBox.remove();
        styleEl.remove();
      }
    } finally {
      document.documentElement.lang = prevLang;
      const { loadLocale } = await import("./i18n");
      await loadLocale("en");
    }
  });
});
