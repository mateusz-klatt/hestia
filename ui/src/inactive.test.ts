import { afterEach, describe, expect, it, vi } from "vitest";

import type { InactiveDevices, Rule } from "./api/types";
import { fetchInactive, setInactive } from "./api/client";
import { device } from "./fixtures";
import { renderInactive, rulesUsing, type InactiveDeps } from "./inactive";
import { q, qa } from "./test-dom";

const FILE = "/ext/infrared/klima.ir";
const rule = (id: string, over: Partial<Rule>): Rule => ({
  id, enabled: true, trigger: { type: "time", at: "07:30", days: null }, conditions: [], actions: [],
  debounce: 0, modes: ["proxy"], ...over,
});
const rules = [
  rule("evening", { actions: [{ op: "switch", node: 5, on: true }] as Rule["actions"] }),
  rule("cool", { actions: [{ op: "ir", file: FILE, button: "off" }] as Rule["actions"] }),
  rule("guard", { conditions: [{ node: 5, field: "switch", op: "eq", value: true }] as Rule["conditions"] }),
];
const none = (): InactiveDevices => ({ devices: {}, klima: { available: true, inactive: false, file: FILE } });

function mount(over: Partial<InactiveDeps> = {}): { root: HTMLElement; deps: InactiveDeps; panel: ReturnType<typeof renderInactive> } {
  const root = document.createElement("div");
  document.body.append(root);
  const deps: InactiveDeps = {
    fetchInactive: vi.fn(() => Promise.resolve(none())),
    setInactive: vi.fn<InactiveDeps["setInactive"]>().mockResolvedValue("ok"),
    fetchRules: () => Promise.resolve(rules),
    confirm: vi.fn(() => true),
    onChanged: vi.fn(),
    onLoaded: vi.fn(),
    ...over,
  };
  const panel = renderInactive(root, deps);
  panel.setDevices({ "5": device({ type: "light", name: "Lamp", room: "Hall" }), "9": device({ type: "door" }) }, true);
  return { root, deps, panel };
}

const labels = (root: HTMLElement): (string | null)[] => qa<HTMLOptionElement>(root, "option").map((o) => o.textContent);

afterEach(() => {
  document.body.replaceChildren();
  vi.unstubAllGlobals();
});

describe("renderInactive", () => {
  it("offers the air conditioning first, then the devices by name", async () => {
    const { root, panel } = mount();
    await panel.refresh();
    expect(labels(root)[0]).toBe("Air conditioning");
    expect(labels(root)).toContain("Lamp · Hall");
    expect(q(root, ".inactive-list").textContent).toBe("No inactive devices");
  });

  it("names the rules before it marks a device", async () => {
    const { root, deps, panel } = mount();
    await panel.refresh();
    q<HTMLSelectElement>(root, "select").value = "5";
    const mark = q<HTMLButtonElement>(root, ".inactive-pick button");
    mark.focus();
    mark.click();
    mark.click(); // asks once
    await vi.waitFor(() => { expect(q(root, ".status").textContent).toContain("Saved"); });
    expect(deps.confirm).toHaveBeenCalledOnce();
    expect(deps.confirm).toHaveBeenCalledWith(
      expect.stringMatching(/\u2068Lamp · Hall\u2069[\s\S]*stays on[\s\S]*\u2068evening\u2069, \u2068guard\u2069/));
    expect(document.activeElement).toBe(mark);
    panel.setDevices({ "9": device({ type: "door" }) }, true); // the answer comes after "Saved"
    expect(labels(root)).not.toContain("Lamp · Hall");
    expect(deps.setInactive).toHaveBeenCalledWith(5, true);
    expect(deps.onChanged).toHaveBeenCalledOnce();
  });

  it("changes nothing without a confirmation", async () => {
    const confirm = vi.fn(() => false);
    const { root, deps, panel } = mount({ confirm });
    await panel.refresh();
    q<HTMLButtonElement>(root, ".inactive-pick button").click();
    await vi.waitFor(() => { expect(confirm).toHaveBeenCalledOnce(); });
    expect(deps.setInactive).not.toHaveBeenCalled();
  });

  it("names a rule added since the panel was drawn, and doesn't ask without the rules", async () => {
    const fetchRules = vi.fn<InactiveDeps["fetchRules"]>().mockResolvedValue([]);
    const confirm = vi.fn<InactiveDeps["confirm"]>(() => false);
    const { root, panel } = mount({ fetchRules, confirm });
    await panel.refresh();
    q<HTMLSelectElement>(root, "select").value = "5";
    fetchRules.mockResolvedValue([rule("new", { actions: [{ op: "lights", channels: [[5, 99]] }] as Rule["actions"] })]);
    q<HTMLButtonElement>(root, ".inactive-pick button").click();
    await vi.waitFor(() => { expect(confirm).toHaveBeenCalledOnce(); });
    expect(confirm.mock.calls[0]?.[0]).toContain("new");
    fetchRules.mockResolvedValue(null);
    q<HTMLButtonElement>(root, ".inactive-pick button").click();
    await vi.waitFor(() => { expect(q(root, ".status").textContent).toBe("Devices could not be loaded."); });
    expect(confirm).toHaveBeenCalledOnce();
    fetchRules.mockResolvedValue([]);
    await panel.refresh();
    expect(q(root, ".status").textContent).toBe("");
  });

  it("follows a change made in another browser", async () => {
    const fetches = vi.fn<InactiveDeps["fetchInactive"]>().mockResolvedValue(none());
    const { root, panel } = mount({ fetchInactive: fetches });
    await panel.refresh();
    const lamp = device({ type: "light", name: "Lamp" });
    fetches.mockClear();
    fetches.mockResolvedValue({ ...none(), devices: { "5": lamp } });
    panel.setDevices({ "9": device({ type: "door" }) }, true);
    await vi.waitFor(() => { expect(q(root, ".inactive-list").textContent).toContain("Lamp"); });
    expect(panel.hiddenDevices()).toEqual({ "5": lamp });
    panel.setDevices({ "9": device({ type: "door", name: "Front" }) }, true); // only a new name
    expect(fetches).toHaveBeenCalledOnce();
    panel.setDevices({ "9": device({ type: "door" }) }, false); // the air conditioning
    expect(fetches).toHaveBeenCalledTimes(2);
  });

  it("says when a new list has arrived, and not when loading it fails", async () => {
    const lamp = device({ type: "light", name: "Lamp" });
    const fetches = vi.fn<InactiveDeps["fetchInactive"]>().mockResolvedValue({ ...none(), devices: { "5": lamp } });
    const onLoaded = vi.fn(() => { expect(panel.hiddenDevices()).toEqual({ "5": lamp }); });
    const { panel } = mount({ fetchInactive: fetches, onLoaded });
    expect(onLoaded).not.toHaveBeenCalled();
    await panel.refresh();
    expect(onLoaded).toHaveBeenCalled();
    expect(onLoaded.mock.results.every(({ type }) => type === "return")).toBe(true);
    onLoaded.mockClear();
    fetches.mockResolvedValue(null);
    await panel.refresh();
    expect(onLoaded).not.toHaveBeenCalled();
  });

  it("tells two devices with the same name apart", () => {
    const { root, panel } = mount();
    const lamp = device({ type: "light", name: "Lamp", room: "Hall" });
    panel.setDevices({ "5": lamp, "6": lamp, "7": device({ type: "light", name: "Desk" }) }, true);
    expect(labels(root)).toEqual(["Desk", "Lamp · Hall (#5)", "Lamp · Hall (#6)"]);
  });

  it.each([["alarm", "The alarm uses this sensor"], ["failed", "Couldn’t save"]] as const)(
    "says why a change failed: %s", async (outcome, text) => {
      const { root, deps, panel } = mount({ setInactive: () => Promise.resolve(outcome) });
      await panel.refresh();
      q<HTMLButtonElement>(root, ".inactive-pick button").click();
      await vi.waitFor(() => { expect(q(root, ".status").textContent).toContain(text); });
      expect(deps.onChanged).not.toHaveBeenCalled();
      expect(q<HTMLButtonElement>(root, ".inactive-pick button").disabled).toBe(false);
    });

  it("lists what is hidden, with its rules, and makes it active again", async () => {
    const hidden: InactiveDevices = {
      devices: { "12": device({ type: "thermostat", name: "Heater" }) },
      klima: { available: true, inactive: true, file: FILE },
    };
    const { root, deps, panel } = mount({ fetchInactive: () => Promise.resolve(hidden) });
    await panel.refresh();
    const rows = qa<HTMLElement>(root, ".inactive-list li");
    expect(rows[0]?.textContent).toContain("Air conditioning");
    expect(rows[0]?.textContent).toContain("cool");
    expect(rows[1]?.querySelector("small")).toBeNull();
    expect(labels(root)).not.toContain("Air conditioning");
    rows[1]?.querySelector("button")?.click();
    await vi.waitFor(() => { expect(q(root, ".status").textContent).toContain("Saved"); });
    expect(deps.setInactive).toHaveBeenCalledWith(12, false);
    expect(deps.confirm).not.toHaveBeenCalled();
  });

  it("keeps the last list when a refresh fails, and an open choice", async () => {
    const fetches = vi.fn<InactiveDeps["fetchInactive"]>().mockResolvedValueOnce(none()).mockResolvedValue(null);
    const { root, panel } = mount({ fetchInactive: fetches });
    await panel.refresh();
    await panel.refresh();
    expect(q(root, ".inactive-list").textContent).toBe("No inactive devices");
    const select = q<HTMLSelectElement>(root, "select");
    select.value = "9";
    panel.setDevices({ "9": device({ type: "door" }) }, true);
    expect(select.value).toBe("9");
    select.focus();
    panel.setDevices({}, true);
    expect(select.value).toBe("9");
    select.blur();
    expect(labels(root)).toEqual(["Air conditioning"]);
    // The chosen door is gone: nothing is chosen in its place.
    const mark = q<HTMLButtonElement>(root, ".inactive-pick button");
    expect(select.selectedIndex).toBe(-1);
    expect(mark.disabled).toBe(true);
    // It stays so over later redraws, until the person chooses.
    await panel.refresh();
    panel.setDevices({ "5": device({ type: "light", name: "Lamp" }) }, true);
    expect(select.selectedIndex).toBe(-1);
    expect(mark.disabled).toBe(true);
    select.value = "klima";
    select.dispatchEvent(new Event("change"));
    expect(mark.disabled).toBe(false);
    panel.setDevices({}, true);
    expect(select.value).toBe("klima");
  });

  it("chooses nothing when the chosen device vanishes while the button has the focus", async () => {
    const { root, panel } = mount();
    await panel.refresh();
    const select = q<HTMLSelectElement>(root, "select");
    const mark = q<HTMLButtonElement>(root, ".inactive-pick button");
    select.value = "5";
    mark.focus();
    panel.setDevices({ "9": device({ type: "door" }) }, true);
    expect(select.selectedIndex).toBe(-1);
    expect(mark.disabled).toBe(true);
  });

  it("offers the next device after marking one", async () => {
    const { root, panel } = mount();
    await panel.refresh();
    const select = q<HTMLSelectElement>(root, "select");
    select.value = "5";
    q<HTMLButtonElement>(root, ".inactive-pick button").click();
    await vi.waitFor(() => { expect(q(root, ".status").textContent).toContain("Saved"); });
    panel.setDevices({ "9": device({ type: "door" }) }, true);
    expect(select.value).toBe("klima");
    expect(q<HTMLButtonElement>(root, ".inactive-pick button").disabled).toBe(false);
  });

  it("offers the next device also when the new list comes before the answer", async () => {
    const answers: ((outcome: "ok") => void)[] = [];
    const { root, panel } = mount({ setInactive: () => new Promise((resolve) => answers.push(resolve)) });
    await panel.refresh();
    const select = q<HTMLSelectElement>(root, "select");
    const mark = q<HTMLButtonElement>(root, ".inactive-pick button");
    select.value = "5";
    mark.focus();
    mark.click();
    await vi.waitFor(() => { expect(answers).toHaveLength(1); });
    panel.setDevices({ "9": device({ type: "door" }) }, true);
    answers[0]?.("ok");
    await vi.waitFor(() => { expect(q(root, ".status").textContent).toContain("Saved"); });
    expect(select.value).toBe("klima");
    expect(document.activeElement).toBe(mark);
    // Chosen again after another browser made it active, and marked there once more.
    panel.setDevices({ "5": device({ type: "light", name: "Lamp" }) }, true);
    select.value = "5";
    select.dispatchEvent(new Event("change"));
    panel.setDevices({}, true);
    expect(select.selectedIndex).toBe(-1);
  });

  it("moves the focus to the list when nothing is left to mark", async () => {
    const klima = (inactive: boolean): InactiveDevices => ({ devices: {}, klima: { available: true, inactive, file: FILE } });
    let hidden = klima(false);
    const { root, panel } = mount({
      fetchInactive: () => Promise.resolve(hidden),
      setInactive: () => { hidden = klima(true); return Promise.resolve("ok"); },
    });
    panel.setDevices({}, true);
    await panel.refresh();
    const mark = q<HTMLButtonElement>(root, ".inactive-pick button");
    const select = q<HTMLSelectElement>(root, "select");
    select.value = "klima";
    select.dispatchEvent(new Event("change"));
    mark.focus();
    mark.click();
    await vi.waitFor(() => { expect(q(root, ".status").textContent).toContain("Saved"); });
    expect(mark.disabled).toBe(true);
    expect(document.activeElement).toBe(select);
  });

  it("disables activate buttons while mark confirmation is loading", async () => {
    const hidden: InactiveDevices = {
      devices: { "12": device({ type: "thermostat", name: "Heater" }) },
      klima: { available: true, inactive: false, file: FILE },
    };
    const fetchInactive = vi.fn<InactiveDeps["fetchInactive"]>().mockResolvedValue(hidden);
    const confirm = vi.fn(() => false);
    const { root, deps, panel } = mount({ fetchInactive, confirm });
    await panel.refresh();
    const pending: ((value: InactiveDevices) => void)[] = [];
    fetchInactive.mockImplementation(() => new Promise((resolve) => pending.push(resolve)));
    const mark = q<HTMLButtonElement>(root, ".inactive-pick button");
    mark.click();
    const activate = q<HTMLButtonElement>(root, ".inactive-list button");
    expect(mark.disabled).toBe(true);
    expect(activate.disabled).toBe(true);
    activate.click();
    expect(deps.setInactive).not.toHaveBeenCalled();
    pending[0]?.(hidden);
    await vi.waitFor(() => { expect(confirm).toHaveBeenCalledOnce(); });
    expect(q<HTMLButtonElement>(root, ".inactive-list button").disabled).toBe(false);
  });

  it("preserves a focused picker and replays a skipped background refresh once confirmation settles", async () => {
    const fetchInactive = vi.fn<InactiveDeps["fetchInactive"]>().mockResolvedValue(none());
    const confirm = vi.fn(() => false);
    const { root, panel } = mount({ fetchInactive, confirm });
    await panel.refresh();
    const pending: ((value: InactiveDevices) => void)[] = [];
    fetchInactive.mockImplementationOnce(() => new Promise((resolve) => pending.push(resolve)));
    const select = q<HTMLSelectElement>(root, "select");
    const mark = q<HTMLButtonElement>(root, ".inactive-pick button");
    mark.click();
    select.focus();
    const callsWhileAsking = fetchInactive.mock.calls.length;
    const otherBrowserHidden: InactiveDevices = {
      devices: { "9": device({ type: "door", name: "Back Door" }) },
      klima: { available: true, inactive: false, file: FILE },
    };
    fetchInactive.mockResolvedValue(otherBrowserHidden);
    panel.setDevices({ "5": device({ type: "light", name: "Lamp", room: "Hall" }) }, true);
    expect(fetchInactive.mock.calls.length).toBe(callsWhileAsking);
    const firstOption = select.options[0];
    pending[0]?.(none());
    await vi.waitFor(() => { expect(confirm).toHaveBeenCalledOnce(); });
    expect(select.options[0]).toBe(firstOption);
    expect(mark.disabled).toBe(false);
    await vi.waitFor(() => { expect(q(root, ".inactive-list").textContent).toContain("Back Door"); });
  });

  it("warns about and lists rules targeting configured klima IR aliases", async () => {
    const aliasRule = rule("shortAlias", {
      actions: [{ op: "ir", file: "/ext/infrared/living~1.ir.", button: "off" }] as Rule["actions"],
    });
    const confirm = vi.fn<(message: string) => boolean>(() => true);
    let klimaInactive = false;
    const { root, panel } = mount({
      fetchInactive: () => Promise.resolve({
        devices: {},
        klima: {
          available: true,
          inactive: klimaInactive,
          file: "/ext/infrared/living_room_ac.ir",
          aliases: ["/ext/infrared/LIVING~1.IR"],
        },
      }),
      fetchRules: () => Promise.resolve([aliasRule]),
      setInactive: () => {
        klimaInactive = true;
        return Promise.resolve("ok");
      },
      confirm,
    });
    await panel.refresh();
    q<HTMLSelectElement>(root, "select").value = "klima";
    q<HTMLButtonElement>(root, ".inactive-pick button").click();
    await vi.waitFor(() => { expect(confirm).toHaveBeenCalledOnce(); });
    expect(confirm.mock.calls[0]?.[0]).toContain("shortAlias");
    await vi.waitFor(() => { expect(q(root, ".inactive-list").textContent).toContain("shortAlias"); });
  });

  it("has nothing to mark without devices", () => {
    const { root, panel } = mount({ fetchInactive: () => Promise.resolve(null) });
    panel.setDevices({}, true);
    expect(q<HTMLButtonElement>(root, ".inactive-pick button").disabled).toBe(true);
  });
});

describe("rulesUsing", () => {
  it("does not match the air conditioning without its file", () => {
    expect(rulesUsing(rules, "klima", null)).toEqual([]);
    expect(rulesUsing(rules, "klima", FILE)).toEqual(["cool"]);
    expect(rulesUsing(rules, "klima", FILE.toUpperCase())).toEqual(["cool"]);
    const variantRules = [
      rule("dot", { actions: [{ op: "ir", file: "/ext/infrared/./klima.ir", button: "off" }] as Rule["actions"] }),
      rule("parent", { actions: [{ op: "ir", file: "//ext//infrared/x/../klima.ir", button: "off" }] as Rule["actions"] }),
      rule("backslash", { actions: [{ op: "ir", file: "/ext/infrared\\klima.ir", button: "off" }] as Rule["actions"] }),
      rule("any", { actions: [{ op: "ir", file: "/any/infrared/klima.ir", button: "off" }] as Rule["actions"] }),
      rule("fatfsDot", { actions: [{ op: "ir", file: "/ext/infrared/klima.ir.", button: "off" }] as Rule["actions"] }),
      rule("fatfsSpace", { actions: [{ op: "ir", file: "/any/infrared. /x/../KLIMA.IR. ", button: "off" }] as Rule["actions"] }),
      rule("nul", { actions: [{ op: "ir", file: "/ext/infrared/klima.ir\0.txt", button: "off" }] as Rule["actions"] }),
    ];
    expect(rulesUsing(variantRules, "klima", FILE)).toEqual([
      "dot", "parent", "backslash", "any", "fatfsDot", "fatfsSpace", "nul",
    ]);
    // FatFs uses ASCII-only case folding, matching Python: Straße.ir must not match STRASSE.ir.
    const unicodeRules = [
      rule("eszett", { actions: [{ op: "ir", file: "/ext/infrared/Straße.ir", button: "off" }] as Rule["actions"] }),
      rule("rel", { actions: [{ op: "ir", file: "../klima.ir", button: "off" }] as Rule["actions"] }),
    ];
    expect(rulesUsing(unicodeRules, "klima", "/ext/infrared/STRASSE.ir")).toEqual([]);
    expect(rulesUsing(unicodeRules, "klima", "../KLIMA.IR.")).toEqual(["rel"]);
    // Unrelated FAT 8.3 short names in the same directory must not falsely match the Klima file.
    const unrelatedRules = [
      rule("tvShort", { actions: [{ op: "ir", file: "/ext/infrared/TVREMO~1.IR", button: "off" }] as Rule["actions"] }),
      rule("other", { actions: [{ op: "ir", file: "/ext/infrared/tv.ir", button: "off" }] as Rule["actions"] }),
    ];
    expect(rulesUsing(unrelatedRules, "klima", "/ext/infrared/living_room_ac.ir")).toEqual([]);
    // Configured FAT 8.3 aliases match after normalization without matching unrelated short names.
    const aliasRules = [
      rule("aliasShort", { actions: [{ op: "ir", file: "/ext/infrared/living~1.ir.", button: "off" }] as Rule["actions"] }),
      rule("aliasAny", { actions: [{ op: "ir", file: "/ext/infrared/LI1A2B~5.IR", button: "off" }] as Rule["actions"] }),
      rule("tvShort", { actions: [{ op: "ir", file: "/ext/infrared/TVREMO~1.IR", button: "off" }] as Rule["actions"] }),
    ];
    expect(rulesUsing(
      aliasRules,
      "klima",
      "/ext/infrared/living_room_ac.ir",
      ["/ext/infrared/LIVING~1.IR", "/any/infrared/LI1A2B~5.IR"],
    )).toEqual(["aliasShort", "aliasAny"]);
  });
});

describe("the client", () => {
  const answer = (status: number, body: unknown): void => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response(JSON.stringify(body), { status }))));
  };

  it("maps every outcome", async () => {
    answer(200, { ok: true });
    expect(await setInactive(5, true)).toBe("ok");
    answer(400, { ok: false, error: "alarm_sensor_in_use" });
    expect(await setInactive(5, true)).toBe("alarm");
    answer(500, { ok: false, error: "synthetic" });
    expect(await setInactive("klima", false)).toBe("failed");
    expect(await fetchInactive()).toBeNull();
    answer(200, none());
    expect(await fetchInactive()).toEqual(none());
    const fetchMock = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(new Response(JSON.stringify({ ok: false, error: "contract_version_invalid" }), { status: 400 }))
      .mockResolvedValueOnce(new Response(JSON.stringify(none()), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    expect(await fetchInactive()).toEqual(none());
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[0]?.[1]?.headers).toEqual({ "X-Hestia-Contract-Version": "0.108.0" });
    expect(fetchMock.mock.calls[1]?.[1]).toBeUndefined();
    answer(400, { ok: false, error: "other" });
    expect(await fetchInactive()).toBeNull();
    vi.stubGlobal("fetch", vi.fn(() => Promise.reject(new Error("offline"))));
    expect(await setInactive(5, true)).toBe("failed");
    expect(await fetchInactive()).toBeNull();
  });
});
