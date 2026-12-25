import { afterEach, describe, expect, it, vi } from "vitest";

import { fetchAssistantDevices, setAssistantDevice } from "./api/client";
import type { AssistantDevices } from "./api/types";
import { renderAssistantDevices, type AssistantDevicesDeps } from "./assistant-devices";
import { device } from "./fixtures";
import { q, qa } from "./test-dom";

const listed = (...allowed: (number | "klima")[]): AssistantDevices => ({
  targets: ([5, 6, "klima"] as const).map((target) => ({ target, allowed: allowed.includes(target) })),
});
const devices = { "5": device({ type: "light", name: "Synthetic lamp", room: "Hall" }), "6": device({ type: "plug" }) };

function mount(over: Partial<AssistantDevicesDeps> = {}): {
  root: HTMLElement; deps: AssistantDevicesDeps; panel: ReturnType<typeof renderAssistantDevices>;
} {
  const root = document.createElement("div");
  document.body.append(root);
  const deps: AssistantDevicesDeps = {
    fetchAllowed: vi.fn<AssistantDevicesDeps["fetchAllowed"]>().mockResolvedValue(listed()),
    setAllowed: vi.fn<AssistantDevicesDeps["setAllowed"]>().mockResolvedValue("ok"),
    ...over,
  };
  const panel = renderAssistantDevices(root, deps);
  panel.setDevices(devices);
  return { root, deps, panel };
}

const box = (root: HTMLElement, name: string): HTMLInputElement => {
  const label = qa<HTMLLabelElement>(root, "label").find((item) => item.textContent.includes(name));
  if (label === undefined) throw new Error(`no box for ${name}`);
  return q<HTMLInputElement>(label, "input");
};
const states = (root: HTMLElement): boolean[] => qa<HTMLInputElement>(root, "input").map((item) => item.checked);
const status = (root: HTMLElement): string => q(root, ".status").textContent;

afterEach(() => {
  document.body.replaceChildren();
  vi.unstubAllGlobals();
});

describe("renderAssistantDevices", () => {
  it("allows nothing at first and warns about gates, doors and locks", async () => {
    const { root, panel } = mount();
    await panel.refresh();
    expect(root.textContent).toContain("Never tick a device that opens a gate, a door or a lock");
    expect(qa(root, "label").map((item) => item.textContent.trim())).toEqual(["Air conditioning", "plug #6", "Synthetic lamp · Hall"]);
    expect(states(root)).toEqual([false, false, false]);
  });

  it("saves a box and keeps the focus on it", async () => {
    const fetchAllowed = vi.fn<AssistantDevicesDeps["fetchAllowed"]>().mockResolvedValueOnce(listed()).mockResolvedValue(listed(5));
    const { root, deps, panel } = mount({ fetchAllowed });
    await panel.refresh();
    const lamp = box(root, "Synthetic lamp");
    lamp.focus();
    lamp.click();
    box(root, "Air conditioning").click(); // one at a time
    expect(box(root, "Air conditioning").checked).toBe(false);
    panel.setDevices(devices); // a snapshot while it saves
    expect(lamp.checked).toBe(true);
    await vi.waitFor(() => { expect(status(root)).toContain("Saved"); });
    expect(deps.setAllowed).toHaveBeenCalledExactlyOnceWith(5, true);
    expect(document.activeElement).toBe(lamp);
    expect(states(root)).toEqual([false, false, true]);
  });

  it.each([
    { outcome: "alarm" as const, text: "The alarm uses this sensor", next: listed() },
    { outcome: "failed" as const, text: "couldn’t save", next: null },
  ])("takes the tick back when the answer is $outcome", async ({ outcome, text, next }) => {
    const fetchAllowed = vi.fn<AssistantDevicesDeps["fetchAllowed"]>().mockResolvedValueOnce(listed()).mockResolvedValue(next);
    const { root, panel } = mount({ fetchAllowed, setAllowed: () => Promise.resolve(outcome) });
    await panel.refresh();
    const lamp = box(root, "Synthetic lamp");
    lamp.click();
    await vi.waitFor(() => { expect(q(root, ".status").classList).toContain("err"); });
    expect(status(root).toLowerCase()).toContain(text.toLowerCase());
    expect(lamp.checked).toBe(false);
  });

  it("keeps a saved tick across discovery redraws even when the reload fails", async () => {
    const fetchAllowed = vi.fn<AssistantDevicesDeps["fetchAllowed"]>().mockResolvedValueOnce(listed()).mockResolvedValueOnce(null);
    const { root, panel } = mount({ fetchAllowed });
    await panel.refresh();
    const lamp = box(root, "Synthetic lamp");
    lamp.click();
    await vi.waitFor(() => { expect(status(root)).toContain("Saved"); });
    expect(lamp.checked).toBe(true);
    panel.setDevices({ ...devices, "5": device({ type: "light", name: "Synthetic lamp", room: "Bedroom" }) });
    expect(box(root, "Synthetic lamp").checked).toBe(true);
  });

  it("follows new names and says when the list can't be loaded", async () => {
    const fetchAllowed = vi.fn<AssistantDevicesDeps["fetchAllowed"]>()
      .mockResolvedValueOnce(null).mockResolvedValue({ targets: [{ target: 5, allowed: true }] });
    const { root, panel } = mount({ fetchAllowed });
    await panel.refresh();
    expect(status(root)).not.toBe("");
    await panel.refresh();
    expect(status(root)).toBe("");
    panel.setDevices({ "5": device({ type: "light", name: "Renamed" }) });
    expect(box(root, "Renamed").checked).toBe(true);
    panel.setDevices({});
    expect(box(root, "#5").checked).toBe(true);
  });
});

describe("the assistant devices API", () => {
  it("reads and saves", async () => {
    const fetched = vi.fn((_url: URL, init?: RequestInit) => Promise.resolve(Response.json(init === undefined ? listed(5) : { ok: true })));
    vi.stubGlobal("fetch", fetched);
    expect(await fetchAssistantDevices()).toEqual(listed(5));
    expect(await setAssistantDevice("klima", true)).toBe("ok");
    expect(fetched.mock.calls[1]?.[1]).toEqual({
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ target: "klima", allowed: true }),
    });
  });

  it("reports what failed", async () => {
    for (const [response, outcome] of [
      [() => Promise.resolve(Response.json({ ok: false, error: "alarm_sensor_in_use" }, { status: 400 })), "alarm"],
      [() => Promise.resolve(Response.json({ ok: false, error: "x" }, { status: 500 })), "failed"],
      [() => Promise.reject(new Error("offline")), "failed"],
    ] as const) {
      vi.stubGlobal("fetch", vi.fn(response));
      expect(await setAssistantDevice(5, true)).toBe(outcome);
      expect(await fetchAssistantDevices()).toBeNull();
    }
  });
});
