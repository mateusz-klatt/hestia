import { afterEach, describe, expect, it, vi } from "vitest";

import type { Rule, Trigger } from "./api/types";
import { device } from "./fixtures";
import { loadLocale } from "./i18n";
import { actionsText, conditionsText, sunEventLabel, triggerText, triggerTypeLabel } from "./rule-text";

const devices = {
  "2": device({ name: "Hall", endpoint_names: { "1": "Ceiling", "2": " " } }),
  "5": device({ name: "Lamp" }),
  "7": device({ name: "Bedroom" }),
  "9": device({ name: "" }),
};

afterEach(async () => {
  vi.unstubAllGlobals();
  await loadLocale("en");
});

describe("triggerText", () => {
  const cases: [Trigger, string][] = [
    [{ type: "scene", node: 5, scene_id: 2 }, "Lamp: Scene 2"],
    [{ type: "state", node: 7, field: "temperature", op: "gt", value: 22 }, "Bedroom: Temperature > 22°"],
    [{ type: "state", node: 7, field: "setpoint", op: "le", value: 19 }, "Bedroom: Setpoint ≤ 19°"],
    [{ type: "state", node: 7, field: "temperature", op: "lt", value: 21.04 }, "Bedroom: Temperature < 21.04°"],
    [{ type: "state", node: 7, field: "temperature", op: "lt", value: 21.00000000001 }, "Bedroom: Temperature < 21.00000000001°"],
    [{ type: "state", node: 7, field: "power_w", op: "ge", value: 5 }, "Bedroom: power_w ≥ 5"],
    [{ type: "state", node: 16, field: "motion", op: "eq", value: true }, "node 16: motion"],
    [{ type: "state", node: 16, field: "motion", op: "ne", value: true }, "node 16: ≠ motion"],
    [{ type: "state", node: 16, field: "motion", op: "eq", value: false }, "node 16: no motion"],
    [{ type: "state", node: 7, field: "door", op: "eq", value: "open" }, "Bedroom: open"],
    [{ type: "state", node: 7, field: "door", op: "ne", value: "closed" }, "Bedroom: ≠ closed"],
    [{ type: "state", node: 7, field: "door", op: "eq", value: "ajar" }, "Bedroom: door = ajar"],
    [{ type: "state", node: 2, endpoint: 1, field: "switch", op: "eq", value: false }, "Hall, Ceiling: Off"],
    [{ type: "state", node: 2, endpoint: 2, field: "switch", op: "eq", value: true }, "Hall channel 2: On"],
    [{ type: "state", node: 3, endpoint: 1, field: "switch", op: "eq", value: true }, "node 3 gang 1: On"],
    [{ type: "state", field: "crib_temp", op: "lt", value: 18 }, "crib_temp < 18"], // global, no node
    [{ type: "time", at: "07:30", days: null }, "at 07:30"], // the server sends null, not undefined
    [{ type: "time", at: "07:30", days: [0, 4] }, "at 07:30 (Mon, Fri)"],
    [{ type: "sun", event: "sunset", offset_min: 0, days: null }, "sunset"],
    [{ type: "sun", event: "sunset", offset_min: -15, days: null }, "sunset −15 min"],
    [{ type: "sun", event: "sunrise", offset_min: 30, days: [5, 6] }, "sunrise +30 min (Sat, Sun)"],
    [{ type: "presence", mac: "aa:bb", event: "leave" }, "aa:bb leave"],
    [{ type: "cron", expr: "*/5 * * * *" }, "cron */5 * * * *"],
    [{ type: "household", state: "occupied" }, "somebody is home"],
    [{ type: "household", state: "empty" }, "nobody is home"],
    [{ type: "household", state: "any" }, "whether or not anybody is home"],
    [{ type: "future" } as unknown as Trigger, "future"],
  ];
  for (const [trigger, expected] of cases) {
    it(`${trigger.type} → ${expected}`, () => {
      expect(triggerText(trigger, devices)).toBe(expected);
    });
  }
});

it("tells a temperature in °C like the form, and says so when the user has chosen another scale", () => {
  vi.stubGlobal("localStorage", { getItem: (key: string) => (key === "hestia.tempScale" ? "F" : null) });
  expect(triggerText({ type: "state", node: 7, field: "temperature", op: "lt", value: 20.2 }, devices))
    .toBe("Bedroom: Temperature < 20.2°C");
  expect(actionsText([{ op: "thermostat", node: 7, celsius: 20.24 }], devices)).toBe("Bedroom: 20.2°C");
});

describe("conditionsText", () => {
  it("joins what must hold, with the hours and days", () => {
    const conditions: Rule["conditions"] = [
      { type: "time_window", start: "20:30", end: "06:00", days: [0] },
      { type: "household", state: "empty" },
      { node: 5, field: "switch", op: "eq", value: true },
    ];
    expect(conditionsText(conditions, devices)).toBe("20:30–06:00 (Mon) · nobody is home · Lamp: On");
    expect(conditionsText([{ type: "time_window", start: "06:00", end: "20:30" }], devices)).toBe("06:00–20:30");
    expect(conditionsText([], devices)).toBe("—");
  });

  it("doesn't tell \"not on\" as \"off\", because a device that has reported nothing is neither", () => {
    const text = (op: "eq" | "ne"): string => conditionsText([{ node: 5, field: "switch", op, value: true }], devices);
    expect(text("eq")).toBe("Lamp: On");
    expect(text("ne")).toBe("Lamp: ≠ On");
  });

  it("shows the raw name of an unknown type", () => {
    const conditions = [
      { type: "holiday", calendar: "work" },
      { type: "state", node: 5, field: "switch", op: "eq", value: false },
    ] as unknown as Rule["conditions"];
    expect(conditionsText(conditions, devices)).toBe("holiday · Lamp: Off");
  });
});

describe("actionsText", () => {
  const cases: [Rule["actions"][number], string][] = [
    [{ op: "switch", node: 5, on: true }, "Lamp: On"],
    [{ op: "switch", node: 2, on: false, endpoint: 1 }, "Hall, Ceiling: Off"],
    [{ op: "switch", node: 2, on: false, endpoint: null }, "Hall: Off"], // the whole device
    [{ op: "thermostat_power", node: 7, on: false }, "Bedroom: Off"],
    [{ op: "thermostat_power", node: 2, on: false, endpoint: 1 }, "Hall: Off"], // only a switch has channels
    [{ op: "thermostat", node: 7, celsius: 21 }, "Bedroom: 21°"],
    [{ op: "thermostat", node: 7, celsius: 21.24 }, "Bedroom: 21.2°"], // the command sends tenths
    [{ op: "thermostat", node: 7, celsius: 21.25 }, "Bedroom: 21.2°"], // and a half goes to the even one
    [{ op: "thermostat", node: 7, celsius: 21.75 }, "Bedroom: 21.8°"],
    [{ op: "cover", node: 9, value: 99 }, "node 9: raised"],
    [{ op: "cover", node: 9, value: 0 }, "node 9: lowered"],
    [{ op: "cover", node: 9, value: 64 }, "node 9: 50%"], // the same scale as the slider
    [{ op: "level", node: 5, value: 40 }, "Lamp: 40%"],
    [{ op: "level", node: 5, value: 0 }, "Lamp: Off"],
    [{ op: "level", node: 5, value: 99 }, "Lamp: On"],
    [{ op: "ir", file: "/x.ir", button: "off" }, "IR signal: off"],
    [{ op: "raw", hex: "00" }, "raw"],
    [{ op: "lights", channels: [[5, 0], [7, 40], [9, 99]] }, "Lamp: Off · Bedroom: 40% · node 9: On"],
    [{ op: "lights", channels: [] }, "lights"],
    [{ op: "lights", channels: [[256, 0]] }, "lights"],
    [{ op: "lights", channels: [[5]] }, "lights"],
    [{ op: "switch", node: 5 }, "switch"], // incomplete: shown raw, never guessed
    [{ op: "thermostat", node: 5 }, "thermostat"],
    // Saved unchecked: the command reads these in another way, or refuses them.
    [{ op: "switch", node: 2, on: false, endpoint: "2" }, "switch"],
    [{ op: "switch", node: 2, on: false, endpoint: 1.5 }, "switch"],
    [{ op: "switch", node: 256, on: false }, "switch"],
    [{ op: "cover", node: 9, value: -1 }, "cover"],
    [{ op: "cover", node: 9, value: 0.5 }, "cover"],
    [{ op: "level", node: 5, value: 100 }, "level"],
    [{ op: "thermostat", node: 7, celsius: -5 }, "thermostat"],
  ];
  for (const [action, expected] of cases) {
    it(`${JSON.stringify(action)} → ${expected}`, () => {
      expect(actionsText([action], devices)).toBe(expected);
    });
  }

  it("lists every action", () => {
    expect(actionsText([{ op: "switch", node: 5, on: true }, { op: "cover", node: 7, value: 0 }], devices))
      .toBe("Lamp: On · Bedroom: lowered");
  });
});

describe("names in the form", () => {
  it("keeps an unknown type or event as it is", () => {
    expect(triggerTypeLabel("future")).toBe("Future");
    expect(sunEventLabel("noon")).toBe("noon");
  });

  it("are translated", async () => {
    await loadLocale("pl");
    expect(triggerTypeLabel("household")).toBe("Ktoś jest w domu / nikogo nie ma w domu");
    expect(triggerText({ type: "household", state: "any" }, {})).toBe("obojętnie, czy ktoś jest w domu");
    expect(actionsText([{ op: "switch", node: 5, on: false }], devices)).toBe("Lamp: Wył");
  });
});
