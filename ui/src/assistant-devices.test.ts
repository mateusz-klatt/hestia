import { afterEach, describe, expect, it, vi } from "vitest";

import {
  ASSISTANT_CHANNELS_CONTRACT_VERSION,
  ASSISTANT_MULTI_CHANNEL_CONTRACT_VERSION,
  fetchAssistantDevices,
  setAssistantChannelMode,
  setAssistantDevice,
  setAssistantMultiChannel,
} from "./api/client";
import {
  renderAssistantDevices,
  type AssistantDevicesDeps,
  type AssistantTargetItem,
} from "./assistant-devices";
import { device } from "./fixtures";
import { q, qa } from "./test-dom";

const listed = (...allowed: (number | "klima")[]): { targets: AssistantTargetItem[] } => ({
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
    setMultiChannel: vi.fn<NonNullable<AssistantDevicesDeps["setMultiChannel"]>>().mockResolvedValue("ok"),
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
const multiBox = (root: HTMLElement, name: string): HTMLInputElement => {
  const found = qa<HTMLInputElement>(root, "label.assistant-multi input").find(
    (item) => (item.getAttribute("aria-label") ?? "").includes(name),
  );
  if (found === undefined) throw new Error(`no multi-channel box for ${name}`);
  return found;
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

  it("shows and saves the 2-channel switch toggle on switch targets and reverts on failure", async () => {
    const withMulti = (multi: boolean): { targets: AssistantTargetItem[] } => ({
      targets: [
        { target: 5, allowed: false, multi_channel: multi },
        { target: 6, allowed: true, multi_channel: false },
        { target: "klima", allowed: false },
      ],
    });
    const setMultiChannel = vi.fn<NonNullable<AssistantDevicesDeps["setMultiChannel"]>>()
      .mockResolvedValueOnce("ok")
      .mockResolvedValueOnce("failed");
    const fetchAllowed = vi.fn<AssistantDevicesDeps["fetchAllowed"]>()
      .mockResolvedValueOnce(withMulti(false))
      .mockResolvedValueOnce(withMulti(true))
      .mockResolvedValueOnce(null);
    const { root, panel } = mount({ fetchAllowed, setMultiChannel });
    await panel.refresh();
    expect(qa(root, "label.assistant-multi")).toHaveLength(2);
    const lampMulti = multiBox(root, "Synthetic lamp");
    lampMulti.focus();
    lampMulti.click();
    multiBox(root, "plug #6").click(); // ignored while busy
    expect(multiBox(root, "plug #6").checked).toBe(false);
    await vi.waitFor(() => { expect(status(root)).toContain("Saved"); });
    expect(setMultiChannel).toHaveBeenCalledExactlyOnceWith(5, true);
    expect(document.activeElement).toBe(lampMulti);
    expect(lampMulti.checked).toBe(true);
    // Failed save + failed reload reverts the optimistic toggle.
    lampMulti.click();
    await vi.waitFor(() => { expect(q(root, ".status").classList).toContain("err"); });
    expect(lampMulti.checked).toBe(true);
  });

  it("shows and saves the 3-state channel selector with unknown hint and reverts on failure", async () => {
    const withModes = (lampMode: "one" | "two" | "unknown"): { targets: AssistantTargetItem[] } => ({
      targets: [
        { target: 5, allowed: true, multi_channel: lampMode === "two", channel_mode: lampMode },
        { target: 6, allowed: false, multi_channel: false, channel_mode: "one" },
        { target: "klima", allowed: false },
      ],
    });
    const setChannelMode = vi.fn<NonNullable<AssistantDevicesDeps["setChannelMode"]>>()
      .mockResolvedValueOnce("ok")
      .mockResolvedValueOnce("failed");
    const fetchAllowed = vi.fn<AssistantDevicesDeps["fetchAllowed"]>()
      .mockResolvedValueOnce(withModes("unknown"))
      .mockResolvedValueOnce(withModes("one"))
      .mockResolvedValueOnce(null);
    const { root, panel } = mount({ fetchAllowed, setChannelMode });
    await panel.refresh();
    const selects = qa<HTMLSelectElement>(root, "label.assistant-channels select");
    expect(selects).toHaveLength(2);
    const hints = qa<HTMLElement>(root, ".assistant-channels-hint");
    expect(hints.filter((el) => !el.hidden)).toHaveLength(1);
    const lampSelect = selects.find((el) => (el.getAttribute("aria-label") ?? "").includes("Synthetic lamp"));
    if (lampSelect === undefined) throw new Error("no channel select for Synthetic lamp");
    lampSelect.focus();
    lampSelect.value = "one";
    lampSelect.dispatchEvent(new Event("change"));
    const plugSelect = selects.find((el) => (el.getAttribute("aria-label") ?? "").includes("plug #6"));
    if (plugSelect === undefined) throw new Error("no channel select for plug #6");
    plugSelect.value = "two";
    plugSelect.dispatchEvent(new Event("change")); // ignored while busy
    expect(plugSelect.value).toBe("one");
    await vi.waitFor(() => { expect(status(root)).toContain("Saved"); });
    expect(setChannelMode).toHaveBeenCalledExactlyOnceWith(5, "one");
    expect(document.activeElement).toBe(lampSelect);
    expect(lampSelect.value).toBe("one");
    expect(hints.filter((el) => !el.hidden)).toHaveLength(0);
    // Failed save + failed reload reverts back to "one".
    lampSelect.value = "unknown";
    lampSelect.dispatchEvent(new Event("change"));
    await vi.waitFor(() => { expect(q(root, ".status").classList).toContain("err"); });
    expect(lampSelect.value).toBe("one");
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
    const fetched = vi.fn((_url: URL, init?: RequestInit) =>
      Promise.resolve(Response.json(init?.method !== "POST" ? listed(5) : { ok: true })));
    vi.stubGlobal("fetch", fetched);
    expect(await fetchAssistantDevices()).toEqual(listed(5));
    expect(fetched.mock.calls[0]?.[1]).toEqual({
      headers: { "X-Hestia-Contract-Version": ASSISTANT_CHANNELS_CONTRACT_VERSION },
    });
    expect(await setAssistantDevice("klima", true)).toBe("ok");
    expect(fetched.mock.calls[1]?.[1]).toEqual({
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ target: "klima", allowed: true }),
    });
    expect(await setAssistantMultiChannel(5, true)).toBe("ok");
    expect(fetched.mock.calls[2]?.[1]).toEqual({
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Hestia-Contract-Version": ASSISTANT_MULTI_CHANNEL_CONTRACT_VERSION,
      },
      body: JSON.stringify({ target: 5, multi_channel: true }),
    });
    expect(await setAssistantChannelMode(5, "one")).toBe("ok");
    expect(fetched.mock.calls[3]?.[1]).toEqual({
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Hestia-Contract-Version": ASSISTANT_CHANNELS_CONTRACT_VERSION,
      },
      body: JSON.stringify({ target: 5, channel_mode: "one" }),
    });
  });

  it("falls back to 0.132.0 when an older server rejects 0.143.0", async () => {
    const fetched = vi.fn()
      .mockResolvedValueOnce(Response.json({ ok: false, error: "contract_version_invalid" }, { status: 400 }))
      .mockResolvedValueOnce(Response.json(listed(5)));
    vi.stubGlobal("fetch", fetched);
    expect(await fetchAssistantDevices()).toEqual(listed(5));
    expect(fetched.mock.calls[1]?.[1]).toEqual({
      headers: { "X-Hestia-Contract-Version": ASSISTANT_MULTI_CHANNEL_CONTRACT_VERSION },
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
      expect(await setAssistantMultiChannel(5, true)).toBe("failed");
      expect(await setAssistantChannelMode(5, "one")).toBe("failed");
      expect(await fetchAssistantDevices()).toBeNull();
    }
  });
});
