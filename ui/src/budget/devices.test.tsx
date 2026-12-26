import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { loadLocale } from "../i18n";
import type { BudgetApi, BudgetResult, ReceiptDevice, ReceiptPair } from "./api";
import { ReceiptDevices } from "./devices";
import { isAccessLoss } from "./model";

type DeviceApi = Pick<BudgetApi, "receiptDevices" | "pairReceiptDevice" | "cancelReceiptPairCode" | "revokeReceiptDevice">;

function ok<T>(data: T): Promise<BudgetResult<T>> { return Promise.resolve({ ok: true, data }); }
function fail<T>(status: number, error: string): Promise<BudgetResult<T>> {
  return Promise.resolve({ ok: false, status, error });
}

function api(devices: ReceiptDevice[] = []) {
  return {
    receiptDevices: vi.fn<BudgetApi["receiptDevices"]>(() => ok(devices)),
    pairReceiptDevice: vi.fn<BudgetApi["pairReceiptDevice"]>(),
    cancelReceiptPairCode: vi.fn<BudgetApi["cancelReceiptPairCode"]>(),
    revokeReceiptDevice: vi.fn<BudgetApi["revokeReceiptDevice"]>(),
  } satisfies DeviceApi;
}

const device: ReceiptDevice = {
  token_id: "11111111-1111-4111-8111-111111111111",
  device_name: "Vesta", created_at: 1, last_used_at: null, expires_at: 2,
};

function pairing(): ReceiptPair {
  const code = Array.from({ length: 8 }, (_, index) => String(index)).join("");
  return { code_id: "test-code-id", code, expires_at: Math.floor(Date.now() / 1000) + 300,
    qr_payload: `hestia-pair:${code}` };
}

let host: HTMLElement;
let root: Root;
const onAccessLoss = vi.fn(isAccessLoss);

beforeEach(() => {
  onAccessLoss.mockClear();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => { root.unmount(); await Promise.resolve(); });
  host.remove();
  await loadLocale("en");
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

async function render(client: DeviceApi, locale = "en"): Promise<void> {
  await loadLocale(locale.startsWith("pl") ? "pl" : "en");
  await act(async () => {
    root.render(<ReceiptDevices api={client} locale={locale} revision={0} onAccessLoss={onAccessLoss} />);
    await Promise.resolve();
  });
}

function button(text: string): HTMLButtonElement {
  const found = [...host.querySelectorAll("button")].find((item) => item.textContent === text);
  if (found === undefined) throw new Error(`button ${text} missing`);
  return found;
}

describe("receipt devices", () => {
  it("hides the section when the receipts flag is off", async () => {
    const client = api();
    client.receiptDevices.mockImplementation(() => fail(404, "budget_receipts_disabled"));
    await render(client);
    expect(host.textContent).toBe("");
  });

  it("shows a pairing code and a QR, then revokes a device", async () => {
    const client = api([device]);
    const pair = pairing();
    client.pairReceiptDevice.mockImplementation(() => ok(pair));
    client.revokeReceiptDevice.mockImplementation(() => {
      client.receiptDevices.mockImplementation(() => ok([]));
      return ok({ ok: true });
    });
    await render(client, "pl");
    expect(host.textContent).toContain("Urządzenia");
    expect(host.textContent).toContain("Vesta");
    await act(async () => { button("Dodaj urządzenie").click(); await Promise.resolve(); });
    expect(host.querySelector(".budget-pair-code")?.textContent).toBe(pair.code);
    expect(host.querySelector("svg")?.getAttribute("aria-label")).toBe("Kod QR parowania");
    await act(async () => { button("Odwołaj").click(); await Promise.resolve(); });
    expect(client.revokeReceiptDevice).toHaveBeenCalledWith(device.token_id);
    expect(host.textContent).not.toContain("Vesta");
    client.receiptDevices.mockImplementation(() => ok([{ ...device, device_name: "Recently paired" }]));
    await act(async () => { button("Zamknij").click(); await Promise.resolve(); });
    expect(host.querySelector(".budget-pair-code")).toBeNull();
    expect(host.textContent).toContain("Recently paired");
    expect(client.cancelReceiptPairCode).not.toHaveBeenCalled();
  });

  it("cancels by the server id and keeps the code available if cancellation fails", async () => {
    const client = api();
    const pair = pairing();
    client.pairReceiptDevice.mockImplementation(() => ok(pair));
    client.cancelReceiptPairCode.mockImplementationOnce(() => fail(503, "budget_unavailable"));
    client.cancelReceiptPairCode.mockImplementationOnce(() => ok({ ok: true }));
    await render(client, "pl");
    await act(async () => { button("Dodaj urządzenie").click(); await Promise.resolve(); });
    expect(button("Anuluj kod").previousElementSibling).toBe(button("Zamknij"));
    await act(async () => { button("Anuluj kod").click(); await Promise.resolve(); });
    expect(host.querySelector(".budget-pair-code")?.textContent).toBe(pair.code);
    expect(host.querySelector('[role="alert"]')?.textContent).toBe("Nie udało się anulować kodu parowania.");
    await act(async () => { button("Anuluj kod").click(); await Promise.resolve(); });
    expect(client.cancelReceiptPairCode.mock.calls).toEqual([[pair.code_id], [pair.code_id]]);
    expect(host.querySelector(".budget-pair-code")).toBeNull();
  });

  it("says the QR is unavailable when the payload does not fit", async () => {
    const client = api();
    client.pairReceiptDevice.mockImplementation(() => ok({ ...pairing(), qr_payload: "x".repeat(79) }));
    await render(client);
    await act(async () => { button("Add device").click(); await Promise.resolve(); });
    expect(host.textContent).toContain("A QR code is unavailable");
    expect(host.querySelector("svg")).toBeNull();
  });

  it("shows an error when pairing fails and keeps the list", async () => {
    const client = api([device]);
    client.pairReceiptDevice.mockImplementation(() => fail(503, "budget_unavailable"));
    await render(client);
    await act(async () => { button("Add device").click(); await Promise.resolve(); });
    expect(host.textContent).toContain("The pairing code could not be created.");
    expect(host.textContent).toContain("Vesta");
  });

  it("shows the local expiry in the UI locale and ticks the countdown", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date(2026, 10, 23, 12, 0, 0));
    const client = api();
    const pair = { ...pairing(), expires_at: Date.now() / 1000 + 65 };
    client.pairReceiptDevice.mockImplementation(() => ok(pair));
    await render(client, "pl");
    await act(async () => { button("Dodaj urządzenie").click(); await Promise.resolve(); });
    const expiry = new Date(pair.expires_at * 1000);
    const localTime = new Intl.DateTimeFormat("pl", { hour: "2-digit", minute: "2-digit" }).format(expiry);
    expect(host.querySelector(".budget-pair")?.textContent).toContain(`Ważny do: ${localTime}`);
    expect(host.querySelector(".budget-pair")?.textContent).toContain("Pozostało: 01:05");
    expect(host.querySelector(".budget-pair")?.textContent).not.toContain(expiry.toISOString());
    expect(host.querySelector('[role="timer"]')?.textContent).toBe("01:05");
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(host.querySelector('[role="timer"]')?.textContent).toBe("01:04");
  });

  it("includes the date when the pairing code expires on another day", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date(2026, 10, 23, 23, 59, 30));
    const client = api();
    const pair = { ...pairing(), expires_at: Date.now() / 1000 + 65 };
    client.pairReceiptDevice.mockImplementation(() => ok(pair));
    await render(client);
    await act(async () => { button("Add device").click(); await Promise.resolve(); });
    const localDateTime = new Intl.DateTimeFormat("en", {
      day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
    }).format(new Date(pair.expires_at * 1000));
    expect(host.querySelector(".budget-pair")?.textContent).toContain(`Expires: ${localDateTime}`);
  });

  it("clears the pairing data as soon as it expires", async () => {
    vi.useFakeTimers();
    const client = api();
    client.pairReceiptDevice.mockImplementation(() => ok(pairing()));
    await render(client);
    await act(async () => { button("Add device").click(); await Promise.resolve(); });
    expect(host.querySelector("svg")).not.toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(300_000); });
    expect(host.querySelector(".budget-pair")).toBeNull();
  });

  it("says so when a revoke leaves the phone in the alarm's presence detection, until the next action", async () => {
    const pixel = { ...device, token_id: "22222222-2222-4222-8222-222222222222", device_name: "Pixel" };
    const client = api([device, pixel]);
    const revoked = (left: ReceiptDevice[], kept: boolean) => {
      client.revokeReceiptDevice.mockImplementationOnce(() => {
        client.receiptDevices.mockImplementation(() => ok(left));
        return ok({ ok: true, presence_kept: kept });
      });
    };
    revoked([pixel], true);
    revoked([], false);
    await render(client);
    const region = host.querySelector('[role="status"]');  // Screen readers need it there before the text.
    const notice = () => host.querySelector('[role="status"]')?.textContent;
    expect(notice()).toBe("");
    await act(async () => { button("Revoke").click(); await Promise.resolve(); });
    expect(notice()).toBe("Vesta no longer has any budget access. It still counts in the alarm’s presence detection; "
      + "only an alarm manager can remove it there.");
    expect([...host.querySelectorAll("li")].map((row) => row.textContent)).toEqual(["PixelRevoke"]);
    await act(async () => { button("Revoke").click(); await Promise.resolve(); });
    expect(notice()).toBe("");
    expect(host.querySelector('[role="status"]')).toBe(region);
    expect(host.querySelector("li")).toBeNull();
  });

  it("marks an ended access and reads the list again after every revoke", async () => {
    const other = { ...device, token_id: "33333333-3333-4333-8333-333333333333", device_name: "Pixel", ended: false };
    const newer = { ...device, token_id: "22222222-2222-4222-8222-222222222222", ended: false };
    const client = api([{ ...device, ended: true }, other]);
    let answer: (result: BudgetResult<ReceiptDevice[]>) => void = () => undefined;
    client.revokeReceiptDevice.mockImplementation(() => ok({ ok: true, presence_kept: false }));
    const rows = () => [...host.querySelectorAll("li")].map((row) => row.textContent);
    await render(client);
    expect(rows()).toEqual(["VestaAccess has endedRevoke", "PixelRevoke"]);
    // The first re-read hangs. The second revoke replaces it with its own, so the newer entry is not lost.
    client.receiptDevices.mockImplementationOnce(() => new Promise(() => undefined));
    await act(async () => { button("Revoke").click(); await Promise.resolve(); });
    expect(rows()).toEqual(["PixelRevoke"]);
    client.receiptDevices.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
    await act(async () => { button("Revoke").click(); await Promise.resolve(); });
    expect(client.receiptDevices).toHaveBeenCalledTimes(3);
    expect(rows()).toEqual([]);
    expect(host.textContent).not.toContain("No devices yet.");  // The answer can still bring a newer entry.
    await act(async () => { answer({ ok: true, data: [newer] }); await Promise.resolve(); });
    expect(rows()).toEqual(["VestaRevoke"]);
  });

  it("keeps the other devices if the list can't be read after a revoke, and offers another try", async () => {
    const pixel = { ...device, token_id: "33333333-3333-4333-8333-333333333333", device_name: "Pixel" };
    const client = api([device, pixel]);
    client.revokeReceiptDevice.mockImplementation(() => ok({ ok: true }));
    await render(client);
    client.receiptDevices.mockImplementation(() => fail(503, "budget_unavailable"));
    await act(async () => { button("Revoke").click(); await Promise.resolve(); });
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("Devices could not be loaded.");
    expect([...host.querySelectorAll("li")].map((row) => row.textContent)).toEqual(["PixelRevoke"]);
    await act(async () => { button("Revoke").click(); await Promise.resolve(); });
    expect(host.querySelector("li")).toBeNull();
    expect(host.textContent).not.toContain("No devices yet.");  // Nobody knows that while the read fails.
    client.receiptDevices.mockImplementationOnce(() => new Promise(() => undefined));  // A try that hangs.
    await act(async () => { button("Retry").click(); await Promise.resolve(); });
    client.receiptDevices.mockImplementation(() => ok([]));
    await act(async () => { button("Retry").click(); await Promise.resolve(); });
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(host.textContent).toContain("No devices yet.");
  });

  it("drops the devices of one account when another one's list can't be read", async () => {
    await render(api([device]));
    const other = api();
    let answer: (result: BudgetResult<ReceiptDevice[]>) => void = () => undefined;
    other.receiptDevices.mockImplementation(() => new Promise((resolve) => { answer = resolve; }));
    await render(other);
    const shown = () => ["Vesta", "No devices yet."].filter((text) => host.textContent.includes(text));
    expect(shown()).toEqual([]);
    await act(async () => { answer({ ok: false, status: 503, error: "budget_unavailable" }); await Promise.resolve(); });
    expect(shown()).toEqual([]);
  });

  it("keeps the device on a failed revoke and reports loss of access to the budget", async () => {
    const client = api([device]);
    client.revokeReceiptDevice.mockImplementationOnce(() => fail(503, "budget_unavailable"));
    client.revokeReceiptDevice.mockImplementationOnce(() => fail(403, "budget_http_403"));
    await render(client);
    await act(async () => { button("Revoke").click(); await Promise.resolve(); });
    expect(host.textContent).toContain("The device could not be revoked.");
    expect(host.textContent).toContain("Vesta");
    await act(async () => { button("Revoke").click(); await Promise.resolve(); });
    expect(onAccessLoss).toHaveBeenCalledWith({ ok: false, status: 403, error: "budget_http_403" });
  });

  it("hides the panel when a mutation reports that receipts have been disabled", async () => {
    const client = api([device]);
    client.pairReceiptDevice.mockImplementation(() => fail(404, "budget_receipts_disabled"));
    await render(client);
    await act(async () => { button("Add device").click(); await Promise.resolve(); });
    expect(host.textContent).toBe("");
  });
});
