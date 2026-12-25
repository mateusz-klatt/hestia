// Synthetic data only: no real receipts, merchants, NIPs, or bank transactions.
import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { components } from "../api/openapi";
import { loadLocale } from "../i18n";
import type { BudgetResult } from "./api";
import { account, connection } from "./fixtures";
import { ReceiptsView } from "./receipts";
import type { ReceiptsApi } from "./receipts_api";
import { REDACTED_VALUE, RECEIPT_DRAFT_TTL_SECONDS, createPendingReceiptStore } from "./receipts_model";
import type {
  ReceiptBulkPreviewResult,
  ReceiptBulkPreviewRow,
  ReceiptCandidate,
  ReceiptConfirmResult,
  ReceiptDetail,
  ReceiptDetailResult,
  ReceiptGroupCandidate,
  ReceiptGroupCandidatesResult,
  ReceiptGroupLinkResult,
  ReceiptListResult,
  ReceiptSummary,
  ReceiptTransactionSearchItem,
} from "./receipts_model";

function ok<T>(data: T): Promise<BudgetResult<T>> { return Promise.resolve({ ok: true, data }); }
function fail<T>(status: number, error: string): Promise<BudgetResult<T>> {
  return Promise.resolve({ ok: false, status, error });
}

interface Deferred<T> { promise: Promise<BudgetResult<T>>; resolve: (value: BudgetResult<T>) => void; }
function deferred<T>(): Deferred<T> {
  let resolve: (value: BudgetResult<T>) => void = () => undefined;
  const promise = new Promise<BudgetResult<T>>((done) => { resolve = done; });
  return { promise, resolve };
}

function receiptSummary(overrides: Partial<ReceiptSummary> = {}): ReceiptSummary {
  return {
    receipt_id: "11111111-1111-4111-8111-111111111111",
    status: "needs_review",
    document_kind: "receipt",
    source_kind: "local_ocr",
    receipt_kind: "purchase",
    receipt_date: "2026-11-14",
    receipt_time: "12:15",
    raw_shop_name: "Synthetic Grocery",
    raw_nip: "5261040828",
    shop_id: null,
    chain_key: null,
    total_amount: "42.50",
    currency: "PLN",
    payment_method: "card",
    math_delta: "0",
    linked: false,
    linked_account_id: null,
    linked_entry_ref: null,
    version: 1,
    image_available: false,
    image_expires_at: null,
    raw_text_expires_at: null,
    invoice_number: null,
    due_date: null,
    import_expires_at: null,
    forwarded_manually: false,
    forwarded_sender_domain: null,
    gateway: null,
    gateway_status: null,
    fee_amount: null,
    payee_host: null,
    evidence_for_receipt_id: null,
    has_document: true,
    card_last4: null,
    created_at: 1_700_000_000,
    updated_at: 1_700_000_000,
    ...overrides,
  };
}

function receiptDetail(overrides: Partial<ReceiptDetail> = {}): ReceiptDetail {
  return {
    ...receiptSummary(),
    payment_evidence: [],
    lines: [
      {
        line_no: 1,
        line_kind: "item",
        raw_name: "Oat Milk",
        raw_name_key: "oat milk",
        ptu_code: "A",
        quantity: "1",
        raw_unit: "szt",
        unit_price_raw: "12.50",
        gross_line_total: "12.50",
        discount_amount: "0",
        net_line_total: "12.50",
      },
      {
        line_no: 2,
        line_kind: "item",
        raw_name: REDACTED_VALUE,
        raw_name_key: REDACTED_VALUE,
        ptu_code: "B",
        quantity: "1",
        raw_unit: "szt",
        unit_price_raw: "30.00",
        gross_line_total: "30.00",
        discount_amount: "0",
        net_line_total: "30.00",
      },
    ],
    ...overrides,
  };
}

function receiptCandidate(overrides: Partial<ReceiptCandidate> = {}): ReceiptCandidate {
  return {
    account_id: "local-a",
    entry_reference: "a".repeat(64),
    amount: "42.50",
    currency: "PLN",
    credit_debit_indicator: "DBIT",
    booking_date: "2026-11-14",
    value_date: "2026-11-14",
    transaction_date: null,
    date_distance: 0,
    merchant_token_hit: true,
    match_strength: "none",
    candidate_token: "cand-token-1",
    ...overrides,
  };
}

type ReceiptGroupDetail = components["schemas"]["BudgetReceiptGroupDetailResult"];

function receiptGroupDetail(): ReceiptGroupDetail {
  const group: ReceiptGroupDetail["group"] = {
    group_id: "44444444-4444-4444-8444-444444444444",
    group_version: 3,
    group_status: "needs_review",
    member_count: 2,
    evidence_receipt_id: "33333333-3333-4333-8333-333333333333",
    fee_amount: "0.50",
  };
  return {
    group,
    members: [
      receiptSummary({ link_group: group, linked: true, raw_shop_name: "Synthetic first shop", total_amount: "25.00" }),
      receiptSummary({ link_group: group, linked: true, receipt_id: "22222222-2222-4222-8222-222222222222",
        raw_shop_name: "Synthetic second shop", total_amount: "17.00" }),
    ],
    evidence: receiptSummary({
      link_group: group,
      linked: true,
      receipt_id: group.evidence_receipt_id ?? "",
      document_kind: "payment_confirmation",
      gateway: "Synthetic gateway",
      raw_shop_name: null,
      total_amount: "42.50",
    }),
    linked_account_id: null,
    linked_entry_ref: null,
  };
}

const accounts = [
  account({
    id: "local-a",
    display: {
      product: "Synthetic Checking",
      currency: "PLN",
      masked_suffix: "1001",
      source: "offline_import",
      observed_at: 1,
      imported_at: 2,
    },
  }),
];

function fakeClients(rows: ReceiptSummary[] = [receiptSummary()], detail?: ReceiptDetail, candidates: ReceiptCandidate[] = []) {
  const rApi: ReceiptsApi = {
    receiptsList: vi.fn<ReceiptsApi["receiptsList"]>(() => ok<ReceiptListResult>({ receipts: rows, next_cursor: null })),
    receiptsSearch: vi.fn<ReceiptsApi["receiptsSearch"]>(() => ok<ReceiptListResult>({ receipts: [], next_cursor: null })),
    receiptDetail: vi.fn<ReceiptsApi["receiptDetail"]>(() =>
      ok<ReceiptDetailResult>({ receipt: detail ?? receiptDetail(), candidates })),
    receiptImage: vi.fn<ReceiptsApi["receiptImage"]>(() => ok(new Blob(["webp-data"], { type: "image/webp" }))),
    confirmReceipt: vi.fn<ReceiptsApi["confirmReceipt"]>((req) =>
      ok({
        ok: true,
        receipt: receiptDetail({
          receipt_id: req.receipt_id,
          status: "confirmed",
          ...(req.raw_shop_name === undefined ? {} : { raw_shop_name: req.raw_shop_name }),
          ...(req.raw_nip === undefined ? {} : { raw_nip: req.raw_nip }),
          receipt_date: req.receipt_date,
          receipt_time: req.receipt_time,
          total_amount: req.total_amount,
          currency: req.currency,
          payment_method: req.payment_method,
          linked: req.link !== null,
          linked_account_id: req.link !== null && "account_id" in req.link ? req.link.account_id : null,
          linked_entry_ref: req.link !== null && "entry_reference" in req.link ? req.link.entry_reference : null,
          version: req.expected_version + 1,
        }),
      })),
    deleteReceipt: vi.fn<ReceiptsApi["deleteReceipt"]>(() => ok({ ok: true, deleted: true })),
  };
  return { rApi };
}

let host: HTMLElement;
let root: Root;
const STATUS_FILTER_KEY = "hestia.receipts.statusFilter";
const NEEDS_ACTION_STATUSES: ReceiptSummary["status"][] = ["imported", "needs_review", "draft"];

beforeEach(async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  try {
    localStorage.removeItem("hestia.receipts.autoAdvance");
    localStorage.removeItem(STATUS_FILTER_KEY);
  } catch {
    // Ignore when localStorage is unavailable in this test environment.
  }
  await loadLocale("en");
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => {
    root.unmount();
    await Promise.resolve();
  });
  host.remove();
  try {
    localStorage.removeItem("hestia.receipts.autoAdvance");
    localStorage.removeItem(STATUS_FILTER_KEY);
  } catch {
    // Ignore when localStorage is unavailable in this test environment.
  }
  await loadLocale("en");
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

async function settle(): Promise<void> {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

interface RenderOpts {
  certainMatchesSupported?: boolean;
  locale?: string;
  revision?: number;
  actorKey?: string;
  initialReceiptId?: string;
  transactionSearchSupported?: boolean;
  onAccessLoss?: (result: { ok: boolean; status?: number; error?: string }) => boolean;
}

async function renderReceipts(
  clients: ReturnType<typeof fakeClients>,
  options: RenderOpts = {},
) {
  const loc = options.locale ?? "en";
  await loadLocale(loc.startsWith("pl") ? "pl" : "en");
  const onAccessLoss = options.onAccessLoss
    ?? vi.fn((result: { ok: boolean; status?: number; error?: string }) =>
      !result.ok && (result.status === 401 || result.status === 403 || result.error === "budget_disabled"));
  await act(async () => {
    root.render(
      <ReceiptsView
        receiptsApi={clients.rApi}
        certainMatchesSupported={options.certainMatchesSupported}
        transactionSearchSupported={options.transactionSearchSupported}
        actorKey={options.actorKey ?? "owner"}
        initialReceiptId={options.initialReceiptId}
        accounts={accounts}
        connections={[connection]}
        locale={loc}
        revision={options.revision ?? 0}
        onAccessLoss={onAccessLoss}
      />,
    );
    await Promise.resolve();
  });
  await settle();
  return { onAccessLoss };
}

function button(text: string, scope: ParentNode = host): HTMLButtonElement {
  const found = [...scope.querySelectorAll("button")].find((item) => item.textContent === text);
  if (found === undefined) throw new Error(`button ${text} missing`);
  return found;
}

function dialog(scope: ParentNode = host): HTMLElement {
  const found = scope.querySelector<HTMLElement>('[role="dialog"]');
  if (found === null) throw new Error("dialog missing");
  return found;
}

describe("certain receipt matches", () => {
  const title = "Confirm certain matches";
  const action = "Confirm selected matches";
  const allowed = { certainMatchesSupported: true };
  const first: ReceiptBulkPreviewRow = {
    receipt: receiptSummary({ raw_shop_name: "Synthetic Market", version: 4 }),
    candidate: receiptCandidate({
      match_strength: "strong", amount: "43.00", transaction_date: "2026-11-15", candidate_token: "shown-token",
    }),
    counterparty: "Synthetic Market Card",
    amount_delta: "0.50",
  };
  const second: ReceiptBulkPreviewRow = {
    receipt: receiptSummary({
      receipt_id: "22222222-2222-4222-8222-222222222222",
      raw_shop_name: "Synthetic Station", receipt_date: "2026-11-16", total_amount: "24.00",
    }),
    candidate: receiptCandidate({
      match_strength: "id", entry_reference: "b".repeat(64), amount: "24.00", candidate_token: "second-token",
    }),
    counterparty: "Synthetic Station Card",
    amount_delta: "0",
  };

  function previewResult(rows: ReceiptBulkPreviewRow[], truncated = false) {
    return ok<ReceiptBulkPreviewResult>({ rows, truncated });
  }

  function createClients(rows: ReceiptBulkPreviewRow[] = [first, second], truncated = false) {
    const clients = fakeClients(rows.map((row) => row.receipt));
    const preview = vi.fn<NonNullable<ReceiptsApi["receiptsBulkPreview"]>>(() => previewResult(rows, truncated));
    clients.rApi.receiptsBulkPreview = preview;
    return { ...clients, preview };
  }

  function outcome(scope: HTMLElement, row: number): string | undefined {
    return scope.querySelectorAll("tbody tr")[row]?.lastElementChild?.textContent;
  }

  function importedRow(id: string, merchant: string, fields: Partial<ReceiptSummary> = {}) {
    return receiptSummary({
      receipt_id: id, status: "imported", source_kind: "email", raw_shop_name: merchant, raw_nip: null, ...fields,
    });
  }

  function dialogRow(scope: HTMLElement, merchant: string): HTMLTableRowElement {
    const row = [...scope.querySelectorAll("tbody tr")].find((item) => item.textContent.includes(merchant));
    if (!(row instanceof HTMLTableRowElement)) throw new Error("Preview row missing");
    return row;
  }

  function rowChoice(row: HTMLTableRowElement): HTMLInputElement {
    const choice = row.querySelector<HTMLInputElement>('input[type="checkbox"]');
    if (choice === null) throw new Error("Confirmation choice missing");
    return choice;
  }

  it("links the selected strong match by default and leaves the explicit no-link choice unchecked", async () => {
    const linked = { ...first, receipt: importedRow(first.receipt.receipt_id, "Synthetic Market", { version: 4 }) };
    const empty = importedRow("empty-receipt", "Synthetic Bakery");
    const clients = fakeClients([linked.receipt, empty]);
    clients.rApi.receiptsBulkPreview = vi.fn(() => previewResult([linked]));
    vi.mocked(clients.rApi.receiptDetail).mockImplementation(() =>
      ok({ receipt: receiptDetail(empty), candidates: [] }));

    await renderReceipts(clients, allowed);
    expect(host.querySelectorAll(".budget-status-region:empty")).toHaveLength(2);
    await click(inputByName("select_all_loaded"));
    await click(button("Confirm selected (2)"));
    const modal = dialog();
    expect(rowChoice(dialogRow(modal, "Synthetic Market")).checked).toBe(true);
    const emptyRow = dialogRow(modal, "Synthetic Bakery");
    expect(emptyRow.textContent).toContain("Confirm without linking");
    expect(rowChoice(emptyRow).checked).toBe(false);
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();

    await click(button(action, modal));
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      receipt_id: linked.receipt.receipt_id,
      expected_version: 4,
      link: { account_id: "local-a", entry_reference: "a".repeat(64), candidate_token: "shown-token" },
    }));
  });

  it.each(["neither", "detail", "preview"])("rechecks an explicit no-link choice (new candidate in %s)", async (source) => {
    const empty = importedRow("empty-receipt", "Synthetic Bakery", { version: 7 });
    const clients = fakeClients([empty]);
    clients.rApi.receiptsBulkPreview = vi.fn(() => previewResult(source === "preview" ? [{ ...first, receipt: empty }] : []))
      .mockImplementationOnce(() => previewResult([]));
    vi.mocked(clients.rApi.receiptDetail)
      .mockImplementationOnce(() => ok({ receipt: receiptDetail(empty), candidates: [] }))
      .mockImplementation(() => ok({ receipt: receiptDetail(empty), candidates: source === "detail" ? [first.candidate] : [] }));

    await renderReceipts(clients, { ...allowed, locale: "pl" });
    await click(inputByName("select_all_loaded"));
    await click(button("Zatwierdź zaznaczone (1)"));
    const modal = dialog();
    const row = dialogRow(modal, "Synthetic Bakery");
    const choice = rowChoice(row);
    expect(row.textContent).toContain("Zatwierdź bez powiązania");
    expect(choice.checked).toBe(false);
    const submit = button("Zatwierdź zaznaczone", modal);
    expect(submit.disabled).toBe(true);
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();

    await click(choice);
    await click(submit);
    expect(clients.rApi.receiptDetail).toHaveBeenCalledTimes(source === "preview" ? 1 : 2);
    if (source !== "neither") {
      expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
      expect(outcome(modal, 0)).toContain("Pominięto");
    } else {
      expect(clients.rApi.confirmReceipt).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
        receipt_id: empty.receipt_id, expected_version: 7, link: null,
      }));
      expect(outcome(modal, 0)).toBe("Potwierdzony");
    }
  });

  it("opens details for weak, multiple, reserved strong, or unverified candidates", async () => {
    const weak = importedRow("weak-receipt", "Synthetic Weak");
    const several = importedRow("multiple-receipt", "Synthetic Several");
    const reserved = importedRow("reserved-receipt", "Synthetic Reserved");
    const unknown = importedRow("unknown-receipt", "Synthetic Unknown");
    const rows = [weak, several, reserved, unknown];
    const details: Record<string, ReceiptDetailResult> = {
      [weak.receipt_id]: { receipt: receiptDetail(weak), candidates: [receiptCandidate({ match_strength: "weak" })] },
      [several.receipt_id]: { receipt: receiptDetail(several), candidates: [first.candidate, second.candidate] },
      [reserved.receipt_id]: { receipt: receiptDetail(reserved), candidates: [first.candidate] },
      [unknown.receipt_id]: { receipt: receiptDetail(unknown) },
    };
    const clients = fakeClients(rows);
    clients.rApi.receiptsBulkPreview = vi.fn(() => previewResult([], true));
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => {
      const detail = details[id];
      if (detail === undefined) throw new Error("Unexpected receipt lookup");
      return ok(detail);
    });

    await renderReceipts(clients, allowed);
    await click(inputByName("select_all_loaded"));
    await click(button("Confirm selected (4)"));
    const modal = dialog();
    expect(modal.querySelectorAll('tbody input[type="checkbox"]')).toHaveLength(0);
    expect(modal.textContent).not.toContain("Limited preview");
    expect(modal.textContent).not.toContain("Confirm without linking");
    for (const receipt of rows) {
      expect(button("Open details", dialogRow(modal, receipt.raw_shop_name ?? ""))).toBeDefined();
    }
    await click(button("Open details", dialogRow(modal, "Synthetic Weak")));
    expect(dialog().textContent).toContain("Synthetic Weak");
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
  });

  it("selects only the merchant's loaded receipts and opens the shared dialog on the selected action", async () => {
    const merchantA = importedRow("a-receipt", "Acme Power", { raw_nip: "1111111111" });
    const merchantB = importedRow("b-receipt", "Acme Power", { raw_nip: "2222222222" });
    const preview = [{ ...first, receipt: merchantA }, { ...second, receipt: merchantB }];
    const clients = fakeClients([merchantA, merchantB]);
    clients.rApi.receiptsBulkPreview = vi.fn(() => previewResult(preview));

    await renderReceipts(clients, allowed);
    await click(inputByName("select_all_loaded"));
    await click(button("Select receipts from Acme Power (NIP 1111111111)"));
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    expect(clients.rApi.receiptsBulkPreview).not.toHaveBeenCalled();
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
    await click(button("Confirm selected (1)"));

    expect(dialog().querySelectorAll("tbody tr")).toHaveLength(1);
    expect(dialog().textContent).toContain(first.counterparty);
    expect(dialog().textContent).not.toContain(second.counterparty);
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
  });

  it("previews receipt, transaction and delta, checks all rows and only confirms explicit selections with the shown token", async () => {
    const clients = createClients();
    clients.preview.mockImplementationOnce(() => previewResult([first, second]))
      .mockImplementationOnce(() => previewResult([
        { ...first, candidate: { ...first.candidate, candidate_token: "fresh-token" } }, second,
      ]));
    await renderReceipts(clients, allowed);
    const opener = button(title);
    expect(clients.preview).not.toHaveBeenCalled();
    await click(opener);
    const modal = dialog();
    expect(clients.preview).toHaveBeenCalledTimes(1);
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(button("Close", modal));
    const cells = [...modal.querySelectorAll("tbody tr:first-child td")].map((cell) => cell.textContent);
    expect(cells).toEqual([
      "", "Synthetic Market2026-11-1442.50 PLN", "Synthetic Market Card2026-11-15−43.00 PLN", "0.50 PLN",
    ]);
    const boxes = [...modal.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')];
    expect(boxes.map((box) => box.checked)).toEqual([true, true]);
    const [firstBox, secondBox] = boxes;
    if (firstBox === undefined || secondBox === undefined) throw new Error("Missing preview selections");
    await click(secondBox);
    await click(firstBox);
    expect(button(action, modal).disabled).toBe(true);
    await click(firstBox);
    await click(button(action, modal));
    expect(clients.preview).toHaveBeenCalledTimes(2);
    expect(clients.rApi.receiptDetail).not.toHaveBeenCalled();
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledExactlyOnceWith({
      receipt_id: first.receipt.receipt_id, expected_version: 4, receipt_kind: "purchase",
      receipt_date: "2026-11-14", receipt_time: "12:15", total_amount: "42.50", currency: "PLN",
      payment_method: "card", lines: null,
      link: { account_id: "local-a", entry_reference: "a".repeat(64), candidate_token: "shown-token" },
    });
    expect(outcome(modal, 0)).toBe("Confirmed");
    expect(outcome(modal, 1)).toContain("Not selected");
    await click(button("Close", modal));
    expect(document.activeElement).toBe(opener);
    expect(host.querySelector('[role="dialog"]')).toBeNull();
  });

  it("skips changed or vanished candidates after revalidation without choosing a replacement", async () => {
    const clients = createClients();
    const replacement = { ...first, candidate: { ...first.candidate, entry_reference: "c".repeat(64) } };
    clients.preview.mockImplementationOnce(() => previewResult([first, second]))
      .mockImplementationOnce(() => previewResult([replacement]));
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) =>
      ok({ receipt: receiptDetail({ receipt_id: id }), candidates: [] }));
    await renderReceipts(clients, allowed);
    await click(button(title));
    const modal = dialog();
    await click(button(action, modal));
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
    expect(clients.rApi.receiptDetail).toHaveBeenCalledExactlyOnceWith(second.receipt.receipt_id);
    expect(outcome(modal, 0)).toContain("changed after the preview");
    expect(outcome(modal, 1)).toContain("changed after the preview");
  });

  it("reports a stale token per row and continues confirming the other rows", async () => {
    const clients = createClients();
    vi.mocked(clients.rApi.confirmReceipt)
      .mockImplementationOnce(() => fail(409, "budget_receipt_stale_source"));
    await renderReceipts(clients, allowed);
    await click(button(title));
    const modal = dialog();
    await click(button(action, modal));
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(2);
    expect(outcome(modal, 0)).toContain("changed after the preview");
    expect(outcome(modal, 0)).toContain("budget_receipt_stale_source");
    expect(outcome(modal, 1)).toBe("Confirmed");
  });

  it("submits once on a double click and recognizes the same link after a lost response", async () => {
    const clients = createClients([first]);
    const inFlight = deferred<ReceiptConfirmResult>();
    vi.mocked(clients.rApi.confirmReceipt).mockImplementationOnce(() => inFlight.promise);
    vi.mocked(clients.rApi.receiptDetail).mockImplementationOnce(() => ok({
      receipt: receiptDetail({
        ...first.receipt, status: "confirmed", version: 5, linked: true,
        linked_account_id: first.candidate.account_id, linked_entry_ref: first.candidate.entry_reference,
      }),
      candidates: [],
    }));
    await renderReceipts(clients, allowed);
    await click(button(title));
    const modal = dialog();
    const apply = button(action, modal);
    await act(async () => { apply.click(); apply.click(); await Promise.resolve(); });
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(1);
    expect(button("Close", modal).disabled).toBe(true);
    await act(async () => {
      inFlight.resolve({ ok: false, status: 0, error: "budget_network" });
      await Promise.resolve();
    });
    await settle();
    expect(outcome(modal, 0)).toBe("Confirmed");
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(1);
  });

  it("cancels the remaining rows while a confirmation is in flight", async () => {
    const clients = createClients();
    const inFlight = deferred<ReceiptConfirmResult>();
    vi.mocked(clients.rApi.confirmReceipt).mockImplementationOnce(() => inFlight.promise);
    await renderReceipts(clients, allowed);
    await click(button(title));
    const modal = dialog();
    await click(button(action, modal));
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(1);
    await click(button("Cancel", modal));
    await act(async () => {
      inFlight.resolve({ ok: true, data: {
        ok: true,
        receipt: receiptDetail({ ...first.receipt, status: "confirmed", linked: true, version: 5 }),
      } });
      await Promise.resolve();
    });
    await settle();
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(1);
    expect(outcome(modal, 0)).toBe("Confirmed");
    expect(outcome(modal, 1)).toContain("Cancelled");
  });

  it("closes the dialog and abandons later rows when the match grant is revoked", async () => {
    const clients = createClients();
    const inFlight = deferred<ReceiptConfirmResult>();
    vi.mocked(clients.rApi.confirmReceipt).mockImplementationOnce(() => inFlight.promise);
    await renderReceipts(clients, allowed);
    await click(button(title));
    await click(button(action, dialog()));
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(1);

    await renderReceipts(clients, { certainMatchesSupported: false });
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    expect(host.textContent).not.toContain(title);
    await act(async () => {
      inFlight.resolve({ ok: true, data: {
        ok: true,
        receipt: receiptDetail({ ...first.receipt, status: "confirmed", linked: true, version: 5 }),
      } });
      await Promise.resolve();
    });
    await renderReceipts(clients, allowed);
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    expect(button(title).disabled).toBe(false);
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(1);
  });

  it("recognizes a previously confirmed same link when retrying from an older preview", async () => {
    const clients = createClients([first]);
    clients.preview.mockImplementationOnce(() => previewResult([first]))
      .mockImplementationOnce(() => previewResult([]));
    vi.mocked(clients.rApi.receiptDetail).mockImplementationOnce(() => ok({
      receipt: receiptDetail({
        ...first.receipt, status: "confirmed", version: 5, linked: true,
        linked_account_id: first.candidate.account_id, linked_entry_ref: first.candidate.entry_reference,
      }),
      candidates: [],
    }));
    await renderReceipts(clients, allowed);
    await click(button(title));
    const modal = dialog();
    await click(button(action, modal));
    expect(outcome(modal, 0)).toBe("Confirmed");
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
  });

  it("fails closed when eligibility cannot be rechecked and reports the reason on every selected row", async () => {
    const clients = createClients();
    clients.preview.mockImplementationOnce(() => previewResult([first, second]))
      .mockImplementationOnce(() => fail(500, "unavailable"));
    await renderReceipts(clients, allowed);
    await click(button(title));
    const modal = dialog();
    await click(button(action, modal));
    expect(outcome(modal, 0)).toContain("Could not verify confirmation");
    expect(outcome(modal, 1)).toContain("Could not verify confirmation");
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
  });

  it("stops subsequent rows when the verified receipt gate interrupts a confirmation", async () => {
    const clients = createClients();
    vi.mocked(clients.rApi.confirmReceipt).mockImplementationOnce(() => fail(0, "budget_stale_epoch"));
    await renderReceipts(clients, allowed);
    await click(button(title));
    const modal = dialog();
    await click(button(action, modal));
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(1);
    expect(clients.rApi.receiptDetail).not.toHaveBeenCalled();
    expect(outcome(modal, 0)).toContain("Could not verify confirmation");
    expect(outcome(modal, 1)).toContain("Could not verify confirmation");
  });

  it("shows an empty preview with no confirmation action", async () => {
    const clients = createClients([]);
    await renderReceipts(clients, allowed);
    await click(button(title));
    expect(dialog().textContent).toContain("No certain matches to confirm.");
    expect([...dialog().querySelectorAll("button")].map((item) => item.textContent)).toEqual(["Close"]);
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
  });

  it("reports a limited preview with its shown count before and after confirming", async () => {
    const clients = createClients([first], true);
    clients.preview.mockImplementationOnce(() => previewResult([first], true))
      .mockImplementationOnce(() => previewResult([first, second], true));
    await renderReceipts(clients, allowed);
    await click(button(title));
    const modal = dialog();
    const notice = "Limited preview (1 shown). More matches may be available.";
    expect(modal.querySelector('[role="status"]')?.textContent).toBe(notice);
    await click(button(action, modal));
    expect(outcome(modal, 0)).toBe("Confirmed");
    expect(modal.querySelector('[role="status"]')?.textContent).toBe(notice);
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      receipt_id: first.receipt.receipt_id,
    }));
  });

  it("does not treat an empty limited preview as a complete search", async () => {
    const clients = createClients([], true);
    await renderReceipts(clients, allowed);
    await click(button(title));
    const modal = dialog();
    expect(modal.querySelector('[role="status"]')?.textContent).toBe(
      "Limited preview (0 shown). More matches may be available.",
    );
    expect(modal.textContent).not.toContain("No certain matches to confirm.");
    expect([...modal.querySelectorAll("button")].map((item) => item.textContent)).toEqual(["Close"]);
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
  });

  it("keeps receipts available when an older server does not have the preview route", async () => {
    const clients = createClients();
    clients.preview.mockImplementationOnce(() => fail(404, "budget_http_404"));
    await renderReceipts(clients, allowed);
    await click(button(title));
    expect(dialog().querySelector('[role="alert"]')?.textContent).toContain("Could not load certain matches.");
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
    await click(button("Close", dialog()));
    expect(openDetailButton(0)).toBeDefined();
  });

  it("requires owner permission and abandons a pending preview recheck when the actor changes", async () => {
    const clients = createClients([first]);
    await renderReceipts(clients);
    expect(host.textContent).not.toContain(title);
    expect(clients.preview).not.toHaveBeenCalled();
    await renderReceipts(clients, { ...allowed, actorKey: "first-owner" });
    const recheck = deferred<ReceiptBulkPreviewResult>();
    clients.preview.mockImplementationOnce(() => previewResult([first]))
      .mockImplementationOnce(() => recheck.promise);
    await click(button(title));
    await click(button(action, dialog()));
    await renderReceipts(clients, { ...allowed, actorKey: "another-owner" });
    await act(async () => {
      recheck.resolve({ ok: true, data: { rows: [first], truncated: false } });
      await Promise.resolve();
    });
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
  });
});

describe("manual bank transaction picker", () => {
  function picker(): HTMLElement {
    const element = document.body.querySelector<HTMLElement>(".budget-receipt-picker");
    if (element === null) throw new Error("transaction picker missing");
    return element;
  }

  it("is hidden without server capability even when the client implements search", async () => {
    const clients = fakeClients();
    const search = vi.fn<NonNullable<ReceiptsApi["searchReceiptTransactions"]>>();
    clients.rApi.searchReceiptTransactions = search;
    await renderReceipts(clients);
    await click(openDetailButton(0));
    expect(dialog().textContent).not.toContain("Choose transaction…");
    expect(search).not.toHaveBeenCalled();
  });

  it("prefills filters, traps focus, debounces search, pages results, and saves a guarded draft choice", async () => {
    const clients = fakeClients();
    const item: ReceiptTransactionSearchItem = {
      id: "7." + "a".repeat(64), amount: "41.73", currency: "PLN", date: "2026-11-13",
      account_label: "Synthetic Checking ••1001", counterparty: "Synthetic market", title: "Purchase",
      amount_delta: "-0.77", date_delta_days: -1, includes_fee: false,
    };
    const second: ReceiptTransactionSearchItem = {
      ...item, id: "8." + "b".repeat(64), title: "Another purchase", amount: "49.39", amount_delta: "6.89",
      date: "2026-11-16", date_delta_days: 2, includes_fee: true,
    };
    const search = vi.fn<NonNullable<ReceiptsApi["searchReceiptTransactions"]>>((request) =>
      ok(request.cursor === "page-2"
        ? { items: [second], next_cursor: null }
        : { items: [item], next_cursor: "page-2" }));
    clients.rApi.searchReceiptTransactions = search;
    await renderReceipts(clients, { transactionSearchSupported: true });
    await click(openDetailButton(0));
    const trigger = button("Choose transaction…", dialog());
    await click(trigger);
    const searchBox = () => {
      const element = picker().querySelector<HTMLInputElement>('input[type="search"]');
      if (element === null) throw new Error("search field missing");
      return element;
    };
    const initial = {
      receipt_id: receiptSummary().receipt_id, receipt_date: "2026-11-14", total_amount: "42.50", currency: "PLN",
      date_from: "2026-10-15", date_to: "2027-01-13", account_id: null, query: "", wide: false,
      sort: "date", include_linked: false,
    };
    expect(search).toHaveBeenLastCalledWith(initial);
    expect(picker().textContent).toContain("−0.77 PLN · −1 d");
    expect([...picker().querySelectorAll<HTMLInputElement>('input[inputmode="decimal"]')]
      .map((input) => input.placeholder)).toEqual(["40.375", "44.625"]);
    expect(document.activeElement).toBe(searchBox());
    expect(dialog().hasAttribute("inert")).toBe(true);
    const trapFirst = button("Close", picker());
    trapFirst.focus();
    trapFirst.dispatchEvent(new KeyboardEvent("keydown", { key: "Tab", bubbles: true, shiftKey: true }));
    expect(document.activeElement).toBe(button("Load more", picker()));
    await act(async () => {
      searchBox().dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      await Promise.resolve();
    });
    expect(document.body.querySelector(".budget-receipt-picker")).toBeNull();
    expect(document.activeElement).toBe(trigger);
    expect(dialog().textContent).not.toContain("You have unsaved changes");

    await click(trigger);
    for (const key of ["date_from", "date_to"] as const) {
      const input = inputByName(key, picker());
      expect(input.value).toBe(initial[key]);
      await typeInto(input, "2026-11-15");
      expect(search).toHaveBeenLastCalledWith({ ...initial, [key]: "2026-11-15" });
      await typeInto(input, "");
      expect(input.value).toBe(initial[key]);
      expect(search).toHaveBeenLastCalledWith(initial);
    }
    const wide = picker().querySelector<HTMLInputElement>('input[type="checkbox"]');
    if (wide === null) throw new Error("wide toggle missing");
    await click(wide);
    expect(search).toHaveBeenLastCalledWith({ ...initial, wide: true });
    expect([...picker().querySelectorAll<HTMLInputElement>('input[inputmode="decimal"]')]
      .map((input) => input.placeholder)).toEqual(["34", "51"]);
    await click(wide);
    vi.useFakeTimers();
    try {
      const before = search.mock.calls.length;
      await typeInto(searchBox(), "market");
      await act(async () => { await vi.advanceTimersByTimeAsync(299); });
      expect(search).toHaveBeenCalledTimes(before);
      await act(async () => { await vi.advanceTimersByTimeAsync(1); });
      expect(search).toHaveBeenLastCalledWith({ ...initial, query: "market" });
    } finally {
      vi.useRealTimers();
    }
    const account = picker().querySelector("select");
    if (account === null) throw new Error("account filter missing");
    await choose(account, "local-a");
    expect(search).toHaveBeenLastCalledWith({ ...initial, query: "market", account_id: "local-a" });
    await click(button("Load more", picker()));
    expect(search).toHaveBeenLastCalledWith({ ...initial, query: "market", account_id: "local-a", cursor: "page-2" });
    const result = [...picker().querySelectorAll("button")].find((candidate) =>
      candidate.textContent.includes("Another purchase"));
    if (result === undefined) throw new Error("next-page transaction missing");
    expect(result.textContent).toContain("+6.89 PLN · +2 d · with fee");
    await click(result);
    expect(linkRadio("manual", dialog()).checked).toBe(true);
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
    await click(button("Close", dialog()));
    expect(dialog().textContent).toContain("You have unsaved changes");
    await click(button("Save", dialog()));
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledWith(expect.objectContaining({
      receipt_id: receiptSummary().receipt_id, link: { transaction_id: second.id },
    }));
  });

  it("shows PLN estimates beside EUR debits and applies amount overrides before manual confirmation", async () => {
    const source = receiptSummary({ currency: "EUR" });
    const clients = fakeClients([source], receiptDetail(source));
    const euro: ReceiptTransactionSearchItem = {
      id: "1." + "a".repeat(64), amount: "42.50", currency: "EUR", date: source.receipt_date,
      account_label: "Konto EUR", counterparty: "Sklep testowy", title: "Płatność w EUR",
      amount_delta: "0", date_delta_days: 0, includes_fee: false,
    };
    const pln: ReceiptTransactionSearchItem = {
      ...euro, id: "2." + "b".repeat(64), amount: "188.70", currency: "PLN", amount_delta: null,
      account_label: "Konto PLN", title: "Płatność w PLN", pln_estimate: "170", delta_pct: "11",
    };
    const outOfWindow: ReceiptTransactionSearchItem = {
      ...pln, id: "3." + "c".repeat(64), amount: "204", title: "Płatność poza domyślnym zakresem", delta_pct: "20",
    };
    const search = vi.fn<NonNullable<ReceiptsApi["searchReceiptTransactions"]>>((request) => ok({
      items: request.amount_min === "200.25"
        ? [outOfWindow]
        : [euro, pln],
      next_cursor: null,
    }));
    clients.rApi.searchReceiptTransactions = search;

    await renderReceipts(clients, { transactionSearchSupported: true, locale: "pl" });
    await click(openDetailButton(0, "Szczegóły"));
    await click(button("Wybierz transakcję…", dialog()));
    expect(search).toHaveBeenLastCalledWith(expect.objectContaining({ currency: "EUR", fx: true }));
    expect(search.mock.lastCall?.[0]).not.toHaveProperty("amount_min");
    expect(search.mock.lastCall?.[0]).not.toHaveProperty("amount_max");
    const rows = () => [...picker().querySelectorAll<HTMLButtonElement>(".budget-receipt-picker-results button")];
    expect(rows()[0]?.textContent).toContain("Płatność w EUR");
    expect(rows()[0]?.textContent).not.toContain("NBP");
    expect(rows()[1]?.textContent).toMatch(/≈ 170,00 PLN wg NBP · Δ \+11\s*%/);
    expect(dialog().querySelector('input[value="manual"]')).toBeNull();

    const min = inputByName("amount_min", picker());
    const max = inputByName("amount_max", picker());
    expect(min.closest("fieldset")?.querySelector("legend")?.textContent).toBe("Kwota");
    expect(max.closest("fieldset")).toBe(min.closest("fieldset"));
    await typeInto(min, "200,25");
    expect(search).toHaveBeenLastCalledWith(expect.objectContaining({ amount_min: "200.25" }));
    expect(rows()).toHaveLength(1);
    await typeInto(max, "205,50");
    expect(search).toHaveBeenLastCalledWith(expect.objectContaining({ fx: true, amount_min: "200.25", amount_max: "205.50" }));
    const result = rows()[0];
    if (result === undefined) throw new Error("PLN transaction outside the default window missing");
    expect(result.textContent).toMatch(/≈ 170,00 PLN wg NBP · Δ \+20\s*%/);
    await click(result);
    expect(linkRadio("manual", dialog()).checked).toBe(true);
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
    await click(button("Zatwierdź dokument", dialog()));
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      receipt_id: source.receipt_id, currency: "EUR", link: { transaction_id: outOfWindow.id },
    }));
  });

  it("changes sort and shows linked rows with a separate action only for eligible evidence", async () => {
    const source = receiptSummary({ status: "imported", version: 3 });
    const clients = fakeClients([source], receiptDetail(source));
    const available: ReceiptTransactionSearchItem = {
      id: "1." + "a".repeat(64), amount: "42.50", currency: "PLN", date: source.receipt_date,
      account_label: "Konto testowe", counterparty: "Sklep testowy", title: "Wolna transakcja",
      amount_delta: "0", date_delta_days: 0, includes_fee: false, linked_to: null,
    };
    const evidence = { target_receipt_id: "target", target_expected_version: 9 };
    const occupied: ReceiptTransactionSearchItem[] = [
      { ...available, id: "2." + "b".repeat(64), title: "Powiązana transakcja",
        linked_to: { kind: "receipt", raw_shop_name: "Sklep [redacted]", receipt_date: "2026-11-13", evidence } },
      { ...available, id: "3." + "c".repeat(64), title: "Druga powiązana transakcja",
        linked_to: { kind: "receipt", raw_shop_name: "Inny sklep", receipt_date: "2026-11-12" } },
      { ...available, id: "4." + "d".repeat(64), title: "Rezerwacja", linked_to: { kind: "group" } },
      { ...available, id: "5." + "e".repeat(64), title: "Przelew", linked_to: { kind: "transfer" } },
    ];
    const search = vi.fn<NonNullable<ReceiptsApi["searchReceiptTransactions"]>>((request) =>
      ok({ items: request.include_linked === true ? [available, ...occupied] : [available], next_cursor: null }));
    clients.rApi.searchReceiptTransactions = search;
    const attach = vi.fn<NonNullable<ReceiptsApi["attachReceiptEvidence"]>>(() => ok({
      ok: true,
      receipt: receiptDetail({ ...source, status: "confirmed", version: 4, evidence_for_receipt_id: evidence.target_receipt_id }),
    }));
    clients.rApi.attachReceiptEvidence = attach;

    await renderReceipts(clients, { transactionSearchSupported: true, locale: "pl" });
    await click(openDetailButton(0, "Szczegóły"));
    await click(button("Wybierz transakcję…", dialog()));
    const sort = picker().querySelector<HTMLSelectElement>('select[name="sort"]');
    if (sort === null) throw new Error("sort control missing");
    const includeLinked = inputByName("include_linked", picker());
    expect(sort.value).toBe("date");
    expect([...sort.options].map((option) => option.textContent)).toEqual(["Najbliższa data", "Najbliższa kwota"]);
    expect(includeLinked.closest("label")?.textContent).toBe("Pokaż powiązane");
    expect(includeLinked.checked).toBe(false);
    expect(search).toHaveBeenLastCalledWith(expect.objectContaining({ sort: "date", include_linked: false }));
    expect(picker().textContent).toContain("0 d");
    expect(picker().querySelector(".budget-chip")).toBeNull();

    await choose(sort, "amount");
    expect(search).toHaveBeenLastCalledWith(expect.objectContaining({ sort: "amount", include_linked: false }));
    await click(includeLinked);
    expect(search).toHaveBeenLastCalledWith(expect.objectContaining({ sort: "amount", include_linked: true }));
    const rows = [...picker().querySelectorAll(".budget-receipt-picker-results li")];
    expect(rows.map((row) => row.querySelector("button")?.disabled)).toEqual([false, true, true, true, true]);
    expect(rows.slice(1).map((row) => row.querySelector(".budget-chip")?.textContent)).toEqual([
      "Powiązany paragon: Sklep [redacted] (2026-11-13)",
      "Powiązany paragon: Inny sklep (2026-11-12)",
      "Zarezerwowana dla grupy paragonów",
      "Część przelewu",
    ]);
    const disabledSelect = rows[1]?.querySelector("button");
    if (disabledSelect == null) throw new Error("linked row missing");
    await click(disabledSelect);

    const evidenceActions = rows.flatMap((row) => [...row.querySelectorAll("button")])
      .filter((action) => action.textContent === "Dołącz jako dowód do paragonu");
    expect(evidenceActions).toHaveLength(1);
    const action = button("Dołącz jako dowód do paragonu", picker());
    expect(action.closest("li")).toBe(rows[1]);
    expect(action.disabled).toBe(false);
    expect(attach).not.toHaveBeenCalled();
    await click(action);
    expect(attach).toHaveBeenCalledExactlyOnceWith({
      receipt_id: source.receipt_id, expected_version: source.version, ...evidence,
    });
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
    expect(document.body.querySelector(".budget-receipt-picker")).toBeNull();
  });

  it.each([
    ["en", "Details", "Password-protected PDF"],
    ["pl", "Szczegóły", "PDF zabezpieczony hasłem"],
  ] as const)("shows the attachment review reason in the %s receipt drawer", async (locale, detailsLabel, reason) => {
    const detail = receiptDetail({
      status: "needs_review", document_kind: "invoice", source_kind: "attachment",
      forwarded_manually: true, forwarded_sender_domain: "billing.example.test", review_reason: "encrypted_pdf",
      receipt_date: null, total_amount: null, currency: null, payment_method: null, lines: [],
    });
    await renderReceipts(fakeClients([detail], detail), { locale });
    await click(openDetailButton(0, detailsLabel));
    expect(dialog().textContent).toContain(reason);
  });

  it.each([
    ["a draft is deleted after two weeks", { status: "draft" }, "Nov 28, 2026"],
    ["or with its text, if that ends sooner", { status: "draft", raw_text_expires_at: Date.UTC(2026, 10, 20, 12) / 1000 },
      "Nov 20, 2026"],
    ["the text can't make it stay longer", { status: "draft", raw_text_expires_at: Date.UTC(2027, 0, 20, 12) / 1000 },
      "Nov 28, 2026"],
    ["only drafts are deleted", { status: "needs_review", raw_text_expires_at: Date.UTC(2026, 10, 20, 12) / 1000 }, null],
  ] as const)("says when an unfinished receipt is deleted: %s", async (_, changes, day) => {
    const detail = receiptDetail({ created_at: Date.UTC(2026, 10, 14, 12) / 1000, ...changes });
    await renderReceipts(fakeClients([detail], detail));
    await click(openDetailButton(0));
    const text = dialog().textContent;
    if (day === null) expect(text).not.toContain("deleted automatically");
    else expect(text).toContain(`An unconfirmed draft is deleted automatically after ${day}`);
  });

  it.each([
    ["assumed draft date", { status: "draft", date_assumed: true }, true],
    ["read draft date", { status: "draft", date_assumed: false }, false],
    ["older server without date_assumed", { status: "draft" }, false],
    ["confirmed receipt", { status: "confirmed", date_assumed: true }, false],
  ] as const)("warns about an assumed date only on an unconfirmed draft: %s", async (_, changes, shown) => {
    const detail = receiptDetail({ ...changes });
    await renderReceipts(fakeClients([detail], detail));
    await click(openDetailButton(0));
    const text = dialog().textContent;
    if (shown) expect(text).toContain("The date could not be read, so today's date was filled in. Please check it.");
    else expect(text).not.toContain("The date could not be read");
  });

  it("knows how long the server keeps a draft", async () => {
    const fsModule = "node:fs";
    const { readFileSync } = (await import(/* @vite-ignore */ fsModule)) as {
      readFileSync: (path: string, encoding: "utf8") => string;
    };
    const parser = readFileSync("../hestia/budget/receipt_parser.py", "utf8");
    const product = /^RECEIPT_DRAFT_TTL_SECONDS = ([\d* ]+)$/m.exec(parser)?.[1] ?? "";
    expect(product.split("*").reduce((seconds, factor) => seconds * Number(factor), 1)).toBe(RECEIPT_DRAFT_TTL_SECONDS);
  });

  it("uses the date and total typed on a partial forward and confirms through the same form", async () => {
    const detail = receiptDetail({
      document_kind: "invoice", source_kind: "email", forwarded_manually: true, raw_shop_name: "przekazane ręcznie",
      receipt_date: null, receipt_time: null, total_amount: null, currency: null, payment_method: null,
      math_delta: null, raw_nip: null, lines: [],
    });
    const item: ReceiptTransactionSearchItem = {
      id: "1." + "f".repeat(64), amount: "28", amount_delta: "-0.77", includes_fee: false, currency: "PLN",
      date: "2026-08-25", account_label: "Synthetic Checking ••1001", counterparty: "Test shop", title: null,
    };
    const clients = fakeClients([detail], detail);
    const search = vi.fn<NonNullable<ReceiptsApi["searchReceiptTransactions"]>>((request) =>
      ok({ items: request.total_amount === undefined ? [] : [item], next_cursor: null }));
    clients.rApi.searchReceiptTransactions = search;

    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-03T12:00:00Z"));
    try {
      await renderReceipts(clients, { transactionSearchSupported: true, locale: "pl" });
      await click(openDetailButton(0, "Szczegóły"));
      const drawer = dialog();
      const trigger = button("Wybierz transakcję…", drawer);
      const date = inputByName("receipt_date", drawer);
      const total = inputByName("total_amount", drawer);
      expect(date.value).toBe("");
      expect(total.value).toBe("");
      await click(trigger);
      const request = {
        receipt_id: detail.receipt_id, currency: "PLN", account_id: null, query: "", wide: false,
        sort: "date", include_linked: false,
      };
      expect(search).toHaveBeenLastCalledWith({ ...request, date_from: "2026-09-04", date_to: "2026-12-03" });
      expect(picker().textContent).toContain("Pokaż wszystkie kwoty i sprzedawców");
      await click(button("Zamknij", picker()));

      await typeInto(date, "2026-08-20");
      await typeInto(total, "28,77");
      await click(trigger);
      expect(search).toHaveBeenLastCalledWith({
        ...request, receipt_date: "2026-08-20", total_amount: "28.77", date_from: "2026-07-21", date_to: "2026-10-19",
      });
      const result = picker().querySelector<HTMLButtonElement>(".budget-receipt-picker-results button");
      if (result === null) throw new Error("transaction result missing");
      expect(result.textContent).toContain("−0,77 zł");
      await click(result);
      expect(linkRadio("manual", drawer).checked).toBe(true);
      await click(button("Zatwierdź dokument", drawer));
      expect(clients.rApi.confirmReceipt).toHaveBeenCalledWith(expect.objectContaining({
        receipt_date: "2026-08-20", total_amount: "28.77", currency: "PLN", link: { transaction_id: item.id },
      }));
    } finally {
      vi.useRealTimers();
    }
  });
});

function alertBox(scope: ParentNode = host): HTMLElement {
  const found = scope.querySelector<HTMLElement>('[role="alertdialog"]');
  if (found === null) throw new Error("alertdialog missing");
  return found;
}

function openDetailButton(index: number, label = "Details"): HTMLButtonElement {
  const found = [...host.querySelectorAll("button")].filter((btn) => btn.textContent === label)[index];
  if (found === undefined) throw new Error(`${label} button #${String(index)} missing`);
  return found;
}

function openDetailById(receiptId: string, label = "Details"): HTMLButtonElement {
  const row = host.querySelector<HTMLElement>(`li[data-receipt-id="${receiptId}"]`);
  if (row === null) throw new Error(`receipt row ${receiptId} missing`);
  return button(label, row);
}

function linkRadio(value: string, scope: ParentNode): HTMLInputElement {
  const found = scope.querySelector<HTMLInputElement>(`input[name="link_choice"][value="${value}"]`);
  if (found === null) throw new Error(`link radio ${value} missing`);
  return found;
}

function inputByName(name: string, scope: ParentNode = host): HTMLInputElement {
  const found = scope.querySelector<HTMLInputElement>(`input[name="${name}"]`);
  if (found === null) throw new Error(`input ${name} missing`);
  return found;
}

function selectByName(name: string, scope: ParentNode = host): HTMLSelectElement {
  const found = scope.querySelector<HTMLSelectElement>(`select[name="${name}"]`);
  if (found === null) throw new Error(`select ${name} missing`);
  return found;
}

async function click(element: HTMLElement): Promise<void> {
  await act(async () => {
    element.click();
    await Promise.resolve();
  });
  await settle();
}

async function typeInto(input: HTMLInputElement, value: string): Promise<void> {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
    await Promise.resolve();
  });
}

async function choose(element: HTMLSelectElement, value: string): Promise<void> {
  await act(async () => {
    element.value = value;
    element.dispatchEvent(new Event("change", { bubbles: true }));
    await Promise.resolve();
  });
}

async function submit(form: HTMLFormElement | null): Promise<void> {
  await act(async () => {
    form?.requestSubmit();
    await Promise.resolve();
  });
  await settle();
}

describe("ReceiptsView", () => {
  it("offers evidence attachment in Polish and submits only on explicit click", async () => {
    const source = receiptSummary({
      receipt_id: "evidence", status: "imported", raw_shop_name: "Fikcjusz Bistro", version: 3,
    });
    const initial = receiptDetail(source);
    const target = { receipt_id: "target", version: 9, raw_shop_name: "Fikcjusz", receipt_date: "2026-04-15" };
    const clients = fakeClients([source], initial);
    vi.mocked(clients.rApi.receiptDetail).mockImplementationOnce(() => ok({
      receipt: initial, candidates: [], evidence_target: target,
    }));
    const attach = vi.fn<NonNullable<ReceiptsApi["attachReceiptEvidence"]>>(() => ok({
      ok: true,
      receipt: receiptDetail({ ...source, status: "confirmed", version: 4, evidence_for_receipt_id: target.receipt_id }),
    }));
    clients.rApi.attachReceiptEvidence = attach;

    await renderReceipts(clients, { locale: "pl" });
    await click(openDetailById(source.receipt_id, "Szczegóły"));
    const action = button("Dołącz jako dowód do paragonu Fikcjusz (2026-04-15)", dialog());
    expect(action.disabled).toBe(false);
    expect(attach).not.toHaveBeenCalled();
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();

    await click(action);
    expect(attach).toHaveBeenCalledExactlyOnceWith({
      receipt_id: source.receipt_id, expected_version: source.version,
      target_receipt_id: target.receipt_id, target_expected_version: target.version,
    });
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
    expect(host.querySelector('[role="dialog"]')).toBeNull();
  });

  it("shows grouped members and gateway evidence in the same drawer without legacy write actions", async () => {
    const groupDetail = receiptGroupDetail();
    const rows = [...groupDetail.members, ...(groupDetail.evidence === null ? [] : [groupDetail.evidence])];
    const clients = fakeClients(rows);
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => ok({
      receipt: receiptDetail(rows.find((row) => row.receipt_id === id)),
      candidates: [receiptCandidate()],
    }));
    const loadGroup = vi.fn(() => ok(groupDetail));
    clients.rApi.fetchReceiptLinkGroupDetail = loadGroup;

    await renderReceipts(clients);
    expect([...host.querySelectorAll(".budget-receipt-row")].map((row) => row.textContent)).toEqual([
      expect.stringContaining("Grouped (2)"),
      expect.stringContaining("Grouped (2)"),
      expect.stringContaining("Grouped (2)"),
    ]);
    const opener = openDetailButton(0);
    await click(opener);
    expect(loadGroup).toHaveBeenCalledWith(groupDetail.group.group_id);
    const group = dialog().querySelector<HTMLElement>('[aria-label="Linked group"]');
    if (group === null) throw new Error("group missing");
    expect(group.querySelector('[aria-label="Documents in group"]')?.textContent).toContain("Synthetic first shop");
    expect(group.querySelector('[aria-current="true"]')?.textContent).toContain("25.00 PLN");
    expect(group.querySelector('[aria-label="Payment evidence"]')?.textContent).toContain("Synthetic gateway");
    expect(group.textContent).toContain("fee 0.50 PLN");
    expect(group.textContent).toContain("Needs review");
    expect(group.textContent).not.toContain("Account:");
    expect(dialog().querySelector('[aria-label="Linked bank transaction"]')).toBeNull();
    expect(dialog().querySelector('[name="link_choice"]')).toBeNull();
    expect(dialog().textContent).not.toContain("Confirm receipt");
    expect(dialog().textContent).not.toContain("Delete document");

    await click(button("Synthetic second shop", group));
    expect(clients.rApi.receiptDetail).toHaveBeenLastCalledWith(rows[1]?.receipt_id);
    expect(dialog().querySelector('[aria-current="true"]')?.textContent).toContain("Synthetic second shop");
    expect(document.activeElement).toBe(button("Close", dialog()));
    await click(button("Close", dialog()));
    expect(document.activeElement).toBe(opener);
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
    expect(clients.rApi.deleteReceipt).not.toHaveBeenCalled();
  });

  it("keeps the receipt open when a group read is unavailable and retries the group alone", async () => {
    const groupDetail = receiptGroupDetail();
    const firstRow = groupDetail.members[0];
    if (firstRow === undefined) throw new Error("member missing");
    const clients = fakeClients([firstRow], receiptDetail(firstRow));
    clients.rApi.fetchReceiptLinkGroupDetail = vi.fn<NonNullable<ReceiptsApi["fetchReceiptLinkGroupDetail"]>>()
      .mockResolvedValueOnce({ ok: false, status: 404, error: "budget_http_404" })
      .mockImplementation(() => ok(groupDetail));

    await renderReceipts(clients);
    await click(openDetailButton(0));
    expect(dialog().querySelector('[role="alert"]')?.textContent).toContain("Document details could not be loaded.");
    expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(1);
    await click(button("Retry", dialog()));
    expect(dialog().textContent).toContain("Synthetic second shop");
    expect(clients.rApi.receiptDetail).toHaveBeenCalledTimes(1);
    expect(clients.rApi.fetchReceiptLinkGroupDetail).toHaveBeenCalledTimes(2);
  });

  it("drops an unfinished group response when the active receipt session changes", async () => {
    const groupDetail = receiptGroupDetail();
    const firstRow = groupDetail.members[0];
    if (firstRow === undefined) throw new Error("member missing");
    const clients = fakeClients([firstRow], receiptDetail(firstRow));
    const response = deferred<ReceiptGroupDetail>();
    clients.rApi.fetchReceiptLinkGroupDetail = vi.fn(() => response.promise);

    await renderReceipts(clients);
    await click(openDetailButton(0));
    expect(dialog().textContent).toContain("Loading document details…");
    await renderReceipts(fakeClients(), { actorKey: "new-owner" });
    await click(openDetailButton(0));
    await act(async () => {
      response.resolve({ ok: true, data: groupDetail });
      await response.promise;
    });
    expect(dialog().querySelector('[aria-label="Linked group"]')).toBeNull();
    expect(dialog().textContent).not.toContain("Synthetic second shop");
    expect(dialog().textContent).toContain("Confirm receipt");
  });

  it("lists receipts and documents, labels actual searchable fields, and localizes in Polish", async () => {
    localStorage.setItem(STATUS_FILTER_KEY, "");
    const clients = fakeClients([
      receiptSummary({
        receipt_id: "rec-1",
        status: "needs_review",
        document_kind: "receipt",
        source_kind: "local_ocr",
        raw_shop_name: "Synthetic Grocery",
        total_amount: "42.50",
        currency: "PLN",
        linked: false,
      }),
      receiptSummary({
        receipt_id: "rec-2",
        status: "imported",
        document_kind: "invoice",
        source_kind: "attachment",
        raw_shop_name: null,
        forwarded_manually: true,
        forwarded_sender_domain: "billing.example.test",
        total_amount: "199.00",
        currency: "EUR",
        linked: true,
      }),
      receiptSummary({
        receipt_id: "rec-3",
        status: "confirmed",
        document_kind: "payment_confirmation",
        source_kind: "email",
        raw_shop_name: "Synthetic Energy",
        total_amount: "310.25",
        currency: "PLN",
        linked: true,
      }),
    ]);

    await renderReceipts(clients);
    expect(clients.rApi.receiptsList).toHaveBeenCalledWith({ limit: 50 });
    expect(inputByName("query").placeholder).toBe("Merchant, NIP or item");

    const renderedRows = [...host.querySelectorAll(".budget-receipt-row")].map((item) => item.textContent);
    expect(renderedRows).toHaveLength(3);
    expect(renderedRows[0]).toContain("Synthetic Grocery");
    expect(renderedRows[0]).toContain("42.50 PLN");
    expect(renderedRows[0]).toContain("Needs review");
    expect(renderedRows[0]).toContain("Unlinked");
    expect(renderedRows[1]).toContain("billing.example.test");
    expect(renderedRows[1]).toContain("199.00 EUR");
    expect(renderedRows[1]).toContain("Invoice");
    expect(renderedRows[1]).toContain("Imported");
    expect(renderedRows[1]).toContain("Linked");
    expect(renderedRows[2]).toContain("Payment confirmation");
    expect(host.querySelector('[data-source-kind="local_ocr"] svg')).not.toBeNull();
    expect(host.querySelector('[data-source-kind="attachment"] svg')).not.toBeNull();
    expect(host.querySelector('[data-source-kind="email"] svg')).not.toBeNull();

    await renderReceipts(clients, { locale: "pl" });
    expect(host.textContent).toContain("Paragony i dowody");
    expect(inputByName("query").placeholder).toBe("Sklep, NIP lub pozycja");
    expect(host.textContent).toContain("Do przeglądu");
    expect(host.textContent).toContain("Potwierdzenie płatności");
    expect(host.textContent).toContain("Powiązany");
  });

  it("defaults to unconfirmed receipts and persists Show all across remounts", async () => {
    const rows = [
      receiptSummary({ receipt_id: "filter-imported", status: "imported" }),
      receiptSummary({ receipt_id: "filter-confirmed", status: "confirmed" }),
      receiptSummary({ receipt_id: "filter-review", status: "needs_review" }),
      receiptSummary({ receipt_id: "filter-draft", status: "draft" }),
    ];
    const clients = fakeClients();
    vi.mocked(clients.rApi.receiptsList).mockImplementation((req) => ok({
      receipts: rows.filter((row) => req?.statuses?.includes(row.status) ?? true),
      next_cursor: null,
    }));

    await renderReceipts(clients, { locale: "pl" });
    const status = selectByName("status");
    expect(status.value).toBe("needs_action");
    expect(status.selectedOptions[0]?.textContent).toBe("Wymaga działania");
    expect([...status.options].map((option) => option.value).sort()).toEqual(
      ["", "confirmed", "draft", "imported", "needs_action", "needs_review"],
    );
    expect(clients.rApi.receiptsList).toHaveBeenCalledExactlyOnceWith({
      limit: 50,
      statuses: NEEDS_ACTION_STATUSES,
    });
    expect([...host.querySelectorAll<HTMLElement>("li[data-receipt-id]")].map((row) => row.dataset.receiptId))
      .toEqual(["filter-imported", "filter-review", "filter-draft"]);
    expect(host.textContent).toContain("Zatwierdzone są ukryte · Pokaż wszystkie");

    await click(button("Pokaż wszystkie"));
    expect(selectByName("status").selectedOptions[0]?.textContent).toBe("Wszystkie");
    expect(clients.rApi.receiptsList).toHaveBeenLastCalledWith({ limit: 50 });
    expect(host.querySelector('[data-receipt-id="filter-confirmed"]')).not.toBeNull();
    expect(host.textContent).not.toContain("Zatwierdzone są ukryte");
    expect(localStorage.getItem(STATUS_FILTER_KEY)).toBe("");

    await act(async () => {
      root.unmount();
      root = createRoot(host);
      await Promise.resolve();
    });
    await renderReceipts(clients);
    expect(selectByName("status").value).toBe("");
    expect(clients.rApi.receiptsList).toHaveBeenLastCalledWith({ limit: 50 });
    expect(host.querySelector('[data-receipt-id="filter-confirmed"]')).not.toBeNull();
  });

  it("restores individual and needs-action status choices and ignores an invalid saved status", async () => {
    localStorage.setItem(STATUS_FILTER_KEY, "obsolete-status");
    const clients = fakeClients();

    await renderReceipts(clients);
    expect(selectByName("status").value).toBe("needs_action");
    await choose(selectByName("status"), "draft");
    expect(localStorage.getItem(STATUS_FILTER_KEY)).toBe("draft");

    await act(async () => {
      root.unmount();
      root = createRoot(host);
      await Promise.resolve();
    });
    await renderReceipts(clients);
    expect(selectByName("status").value).toBe("draft");
    expect(clients.rApi.receiptsList).toHaveBeenLastCalledWith({ limit: 50, status: "draft" });
    expect(host.textContent).toContain("Confirmed receipts are hidden");

    await choose(selectByName("status"), "needs_action");
    expect(localStorage.getItem(STATUS_FILTER_KEY)).toBe("needs_action");
    await act(async () => {
      root.unmount();
      root = createRoot(host);
      await Promise.resolve();
    });
    await renderReceipts(clients);
    expect(selectByName("status").value).toBe("needs_action");
    expect(clients.rApi.receiptsList).toHaveBeenLastCalledWith({ limit: 50, statuses: NEEDS_ACTION_STATUSES });
  });

  it("still switches status filters when reading and writing localStorage throw", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("blocked read"); });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("blocked write"); });
    const clients = fakeClients();

    await renderReceipts(clients);
    expect(selectByName("status").value).toBe("needs_action");
    expect(clients.rApi.receiptsList).toHaveBeenLastCalledWith({ limit: 50, statuses: NEEDS_ACTION_STATUSES });

    await click(button("Show all"));
    expect(selectByName("status").value).toBe("");
    expect(clients.rApi.receiptsList).toHaveBeenLastCalledWith({ limit: 50 });
    expect(host.textContent).not.toContain("Confirmed receipts are hidden");
  });

  it("displays the OCR issuer from the server while keeping the raw name in the editor", async () => {
    const raw = "TL Centrun Testowe Sp. 2 O.O.";
    const canonical = "Centrum Testowe";
    const ocr = receiptSummary({
      receipt_id: "ocr-test",
      raw_nip: "1010101016",
      raw_shop_name: raw,
      display_shop_name: canonical,
    });
    const legacy = receiptSummary({ receipt_id: "legacy-test", raw_shop_name: "Legacy Vendor" });
    const clients = fakeClients([ocr, legacy], receiptDetail(ocr));
    vi.mocked(clients.rApi.receiptsSearch).mockImplementation(() =>
      ok<ReceiptListResult>({ receipts: [ocr], next_cursor: null }));

    await renderReceipts(clients);
    const merchantLabels = () => [...host.querySelectorAll(".budget-receipt-merchant")].map((row) => row.textContent);
    expect(merchantLabels()).toEqual([canonical, "Legacy Vendor"]);

    await typeInto(inputByName("query"), canonical);
    await submit(host.querySelector(".budget-range"));
    expect(clients.rApi.receiptsSearch).toHaveBeenLastCalledWith({ query: canonical, limit: 50 });
    expect(merchantLabels()).toEqual([canonical]);

    await click(openDetailById(ocr.receipt_id));
    expect(dialog().querySelector(".budget-receipt-hero-merchant")?.textContent).toBe(canonical);
    expect(inputByName("raw_shop_name", dialog()).value).toBe(raw);
    await click(button("Confirm receipt", dialog()));
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(1);
    expect(vi.mocked(clients.rApi.confirmReceipt).mock.lastCall?.[0]).not.toHaveProperty("raw_shop_name");
  });

  it("applies server filters, client-side hints, search API, cursor pagination, and recovers once from expired cursors", async () => {
    const clients = fakeClients([
      receiptSummary({ receipt_id: "p1-a", status: "needs_review", document_kind: "invoice", source_kind: "attachment", receipt_date: "2026-11-10", linked: true }),
      receiptSummary({ receipt_id: "p1-b", status: "needs_review", document_kind: "invoice", source_kind: "email", receipt_date: "2026-11-10", linked: true }),
      receiptSummary({ receipt_id: "p1-c", status: "needs_review", document_kind: "invoice", source_kind: "attachment", receipt_date: "2026-11-28", linked: true }),
    ]);
    let filteredPage1Loads = 0;
    vi.mocked(clients.rApi.receiptsList).mockImplementation((req) => {
      if (req?.cursor === "cursor-page-2") {
        return ok<ReceiptListResult>({
          receipts: [
            receiptSummary({ receipt_id: "p2-a", status: "needs_review", document_kind: "invoice", source_kind: "attachment", receipt_date: "2026-11-12", raw_shop_name: "Second Page Vendor", linked: true }),
          ],
          next_cursor: "cursor-expired",
        });
      }
      if (req?.cursor === "cursor-expired" || req?.cursor === "cursor-second-bad") {
        return fail(400, "budget_receipt_invalid_request");
      }
      if (req?.month === "2026-11" && req.status === "needs_review" && req.document_kind === "invoice" && req.linked === true) {
        filteredPage1Loads += 1;
        if (filteredPage1Loads === 1) {
          return ok<ReceiptListResult>({
            receipts: [
              receiptSummary({ receipt_id: "p1-a", status: "needs_review", document_kind: "invoice", source_kind: "attachment", receipt_date: "2026-11-10", linked: true }),
              receiptSummary({ receipt_id: "p1-b", status: "needs_review", document_kind: "invoice", source_kind: "email", receipt_date: "2026-11-10", linked: true }),
              receiptSummary({ receipt_id: "p1-c", status: "needs_review", document_kind: "invoice", source_kind: "attachment", receipt_date: "2026-11-28", linked: true }),
            ],
            next_cursor: "cursor-page-2",
          });
        }
        return ok<ReceiptListResult>({
          receipts: [
            receiptSummary({ receipt_id: "reloaded-p1", status: "needs_review", document_kind: "invoice", source_kind: "attachment", receipt_date: "2026-11-10", raw_shop_name: "Fresh Page 1 Vendor", linked: true }),
          ],
          next_cursor: "cursor-second-bad",
        });
      }
      return ok<ReceiptListResult>({ receipts: [receiptSummary()], next_cursor: null });
    });

    vi.mocked(clients.rApi.receiptsSearch).mockImplementationOnce(() => ok<ReceiptListResult>({
      receipts: [
        receiptSummary({ receipt_id: "s-1", status: "confirmed", source_kind: "photo", raw_shop_name: "Lidl Warszawa" }),
        receiptSummary({ receipt_id: "s-2", status: "needs_review", source_kind: "attachment", raw_shop_name: "Lidl Faktura", receipt_date: "2026-11-11", linked: true, document_kind: "invoice" }),
      ],
      next_cursor: null,
    }));

    await renderReceipts(clients);
    expect([...host.querySelectorAll("button")].some((b) => b.textContent === "Apply filters")).toBe(false);
    expect(host.textContent).not.toContain("Filtering loaded pages only");

    await choose(selectByName("status"), "needs_review");
    await choose(selectByName("document_kind"), "invoice");
    await choose(selectByName("source_kind"), "attachment");
    await choose(selectByName("linked"), "linked");
    await typeInto(inputByName("date_from"), "2026-11-05");
    await typeInto(inputByName("date_to"), "2026-11-20");
    await settle();

    expect(clients.rApi.receiptsList).toHaveBeenLastCalledWith({
      limit: 50,
      month: "2026-11",
      status: "needs_review",
      document_kind: "invoice",
      linked: true,
    });
    expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(1);
    expect(host.textContent).toContain("Filtering loaded pages only — load more to check older entries.");

    await click(button("Load more"));
    expect(clients.rApi.receiptsList).toHaveBeenLastCalledWith({
      limit: 50,
      month: "2026-11",
      status: "needs_review",
      document_kind: "invoice",
      linked: true,
      cursor: "cursor-page-2",
    });
    expect(host.textContent).toContain("Second Page Vendor");

    await click(button("Load more"));
    expect(host.textContent).toContain("Page cursor expired — reloaded from page 1.");
    expect(host.textContent).toContain("Fresh Page 1 Vendor");

    await click(button("Load more"));
    expect(host.textContent).toContain("Receipts could not be loaded.");
    expect([...host.querySelectorAll("button")].some((b) => b.textContent === "Load more")).toBe(false);

    await typeInto(inputByName("query"), "Lidl");
    await submit(host.querySelector(".budget-range"));
    expect(clients.rApi.receiptsSearch).toHaveBeenCalledWith({ query: "Lidl", limit: 50 });
    expect(host.textContent).toContain("Lidl Faktura");
    expect(host.textContent).not.toContain("Lidl Warszawa");

    await click(button("Reset filters"));
    expect(host.textContent).not.toContain("Filtering loaded pages only");
    expect(clients.rApi.receiptsList).toHaveBeenLastCalledWith({ limit: 50 });
  });

  const confirmedLinkedReceipt = receiptDetail({
    receipt_id: "synthetic-booked-payment",
    status: "confirmed",
    receipt_date: "2026-11-14",
    total_amount: "42.50",
    currency: "PLN",
    linked: true,
    linked_account_id: "local-a",
    linked_entry_ref: "a".repeat(64),
    version: 3,
  });
  const bookedTransaction = {
    account_label: "Synthetic Bank",
    amount: "43.00",
    currency: "PLN",
    booking_date: "2026-11-15",
  };

  it("shows the booked amount and bank date separately from the confirmed document", async () => {
    const row = receiptSummary({ ...confirmedLinkedReceipt, linked_transaction: bookedTransaction });
    await renderReceipts(fakeClients([row], confirmedLinkedReceipt));
    await choose(selectByName("status"), "confirmed");
    await click(openDetailById(row.receipt_id));

    expect(dialog().querySelector(".budget-receipt-hero-total")?.textContent).toBe("42.50 PLN");
    const payment = dialog().querySelector(".budget-receipt-linked-tx");
    expect(payment?.querySelector("strong")?.textContent).toBe("43.00 PLN");
    expect(payment?.textContent).toContain("2026-11-15");
    expect(payment?.textContent).not.toContain("2026-11-14");
  });

  it.each<{ scenario: string; changes: Partial<ReceiptSummary> | null }>([
    { scenario: "the bank summary is unavailable", changes: { linked_transaction: null } },
    { scenario: "the receipt version changed", changes: { version: 2 } },
    { scenario: "the account changed", changes: { linked_account_id: "local-b" } },
    { scenario: "the receipt was relinked within the same account", changes: { linked_entry_ref: "b".repeat(64) } },
    { scenario: "the receipt was opened directly without a list row", changes: null },
  ])("keeps the link note without a date or amount when $scenario", async ({ changes }) => {
    const receipt = confirmedLinkedReceipt;
    if (changes === null) {
      await renderReceipts(fakeClients([], receipt), { initialReceiptId: receipt.receipt_id });
    } else {
      const row = receiptSummary({ ...receipt, linked_transaction: bookedTransaction, ...changes });
      await renderReceipts(fakeClients([row], receipt));
      await choose(selectByName("status"), "confirmed");
      await click(openDetailById(receipt.receipt_id));
    }

    expect(dialog().querySelector(".budget-receipt-hero-total")?.textContent).toBe("42.50 PLN");
    const payment = dialog().querySelector(".budget-receipt-linked-tx");
    expect(payment?.textContent).toContain("Linked to this account; bank counterparty details stay on the ledger.");
    expect(payment?.textContent).not.toMatch(/42\.50 PLN|43\.00 PLN|2026-11-1[45]/);
  });

  it("shows link state without GET lookups, hides image preview cleanly on 404, and revokes valid image blobs", async () => {
    const createUrlSpy = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:synthetic-receipt");
    const revokeUrlSpy = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);

    const clients = fakeClients([
      receiptSummary({ receipt_id: "rec-no-img", image_available: false, linked: true }),
      receiptSummary({ receipt_id: "rec-img-404", image_available: true, linked: true, raw_shop_name: "Missing Scan Market" }),
      receiptSummary({ receipt_id: "rec-with-img", image_available: true, linked: true, raw_shop_name: "Image Market" }),
    ]);

    const storageGetSpy = vi.spyOn(Storage.prototype, "getItem");
    const storageSetSpy = vi.spyOn(Storage.prototype, "setItem");

    vi.mocked(clients.rApi.receiptDetail).mockImplementationOnce(() => ok({
      receipt: receiptDetail({
        receipt_id: "rec-no-img",
        image_available: false,
        linked: true,
        linked_account_id: "local-a",
        linked_entry_ref: "a".repeat(64),
        payment_method: "blik",
        invoice_number: "FV/2026/11",
        due_date: "2026-11-30",
        math_delta: "1.00",
      }),
      candidates: [],
    }));

    await renderReceipts(clients);
    await click(openDetailButton(0));

    expect(clients.rApi.receiptImage).not.toHaveBeenCalled();
    const drawer = dialog();
    expect(drawer.textContent).toContain("FV/2026/11");
    expect(drawer.textContent).toContain("BLIK");
    expect(drawer.textContent).toContain("Oat Milk");
    expect(drawer.textContent).toContain("Linked to this account; bank counterparty details stay on the ledger.");
    expect(drawer.querySelector(".budget-redacted")?.textContent).toBe("Removed");
    expect(drawer.textContent).not.toContain(REDACTED_VALUE);
    await click(button("Close", drawer));

    vi.mocked(clients.rApi.receiptDetail).mockImplementationOnce(() => ok({
      receipt: receiptDetail({ receipt_id: "rec-img-404", raw_shop_name: "Missing Scan Market", image_available: true }),
      candidates: [],
    }));
    vi.mocked(clients.rApi.receiptImage).mockImplementationOnce(() => fail(404, "budget_receipt_not_found"));

    await click(openDetailButton(1));
    const drawer404 = dialog();
    expect(drawer404.textContent).toContain("Missing Scan Market");
    expect(drawer404.querySelector("img.budget-receipt-image")).toBeNull();
    expect(drawer404.textContent).not.toContain("Image preview is unavailable.");
    expect(drawer404.textContent).not.toContain("Receipt image");
    await click(button("Close", drawer404));

    vi.mocked(clients.rApi.receiptDetail).mockImplementationOnce(() => ok({
      receipt: receiptDetail({
        receipt_id: "rec-with-img",
        image_available: true,
        linked: true,
        linked_account_id: "local-a",
        linked_entry_ref: "b".repeat(64),
      }),
      candidates: [],
    }));

    await click(openDetailButton(2));
    expect(clients.rApi.receiptImage).toHaveBeenCalledWith("rec-with-img");
    expect(createUrlSpy).toHaveBeenCalledTimes(1);
    const img = host.querySelector<HTMLImageElement>("img.budget-receipt-image");
    expect(img?.getAttribute("src")).toBe("blob:synthetic-receipt");
    await click(button("Close", dialog()));
    expect(revokeUrlSpy).toHaveBeenCalledWith("blob:synthetic-receipt");
    expect(new Set(storageGetSpy.mock.calls.map(([key]) => key))).toEqual(
      new Set(["hestia.receipts.autoAdvance", STATUS_FILTER_KEY]),
    );
    expect(storageSetSpy).not.toHaveBeenCalled();
  });

  it("never implicitly unlinks linked receipts, disables stale tokens on field edits before submit, and handles server 409 stale_source", async () => {
    const candKeep = receiptCandidate({ entry_reference: "a".repeat(64), candidate_token: "tok-keep" });
    const candAlt = receiptCandidate({
      entry_reference: "b".repeat(64),
      candidate_token: "tok-alt",
      date_distance: 2,
      booking_date: "2026-11-16",
      merchant_token_hit: false,
    });
    const clients = fakeClients([
      receiptSummary({ receipt_id: "rec-confirm", status: "needs_review" }),
    ]);

    // 1. Linked needs_review WITHOUT keep token -> Confirm is disabled until user explicitly selects Unlink.
    vi.mocked(clients.rApi.receiptDetail).mockImplementationOnce(() => ok({
      receipt: receiptDetail({
        receipt_id: "rec-confirm",
        status: "needs_review",
        linked: true,
        linked_account_id: "local-a",
        linked_entry_ref: "c".repeat(64),
        version: 2,
      }),
      candidates: [],
    }));

    await renderReceipts(clients);
    await click(button("Details"));
    const d1 = dialog();
    expect(d1.textContent).toContain("No matching keep token is available for this link");
    expect(d1.textContent).toContain("Explicitly select Unlink transaction before confirming");
    expect(linkRadio("unlink", d1).checked).toBe(false);
    expect(button("Confirm receipt", d1).disabled).toBe(true);
    await submit(d1.querySelector("form.budget-receipt-confirm"));
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();

    await click(linkRadio("unlink", d1));
    expect(button("Confirm receipt", d1).disabled).toBe(false);
    await click(button("Confirm receipt", d1));
    expect(clients.rApi.confirmReceipt).toHaveBeenLastCalledWith(expect.objectContaining({ link: null }));
    expect("lines" in (vi.mocked(clients.rApi.confirmReceipt).mock.calls.at(-1)?.[0] ?? {})).toBe(false);
    expect(host.querySelector('[role="dialog"]')).toBeNull();

    // 2. Confirmed linked receipt also requires explicit Unlink before Confirm becomes active.
    vi.mocked(clients.rApi.receiptDetail).mockImplementationOnce(() => ok({
      receipt: receiptDetail({
        receipt_id: "rec-confirm",
        status: "confirmed",
        linked: true,
        linked_account_id: "local-a",
        linked_entry_ref: candKeep.entry_reference,
        version: 3,
      }),
      candidates: [],
    }));
    await click(button("Details"));
    const d2 = dialog();
    expect(d2.textContent).toContain("Confirmed receipts cannot keep or choose candidates on edit");
    expect(linkRadio("unlink", d2).checked).toBe(false);
    expect(button("Confirm receipt", d2).disabled).toBe(true);
    await click(linkRadio("unlink", d2));
    expect(button("Confirm receipt", d2).disabled).toBe(false);

    // 3. Linked needs_review never preselects Keep; after user chooses Keep, editing fields disables it and blocks Confirm.
    vi.mocked(clients.rApi.receiptDetail).mockImplementationOnce(() => ok({
      receipt: receiptDetail({
        receipt_id: "rec-confirm",
        status: "needs_review",
        linked: true,
        linked_account_id: candKeep.account_id,
        linked_entry_ref: candKeep.entry_reference,
        version: 4,
      }),
      candidates: [candKeep, candAlt],
    }));
    await click(button("Close", dialog()));
    await click(button("Discard", dialog()));
    await click(button("Details"));
    const d3 = dialog();
    expect(d3.textContent).toContain("Choose whether to keep the link, change it or unlink");
    expect(d3.textContent).not.toContain("Explicitly select Unlink transaction");
    expect(linkRadio("keep", d3).checked).toBe(false);
    expect(linkRadio("unlink", d3).checked).toBe(false);
    expect(button("Confirm receipt", d3).disabled).toBe(true);
    await click(linkRadio("keep", d3));
    expect(button("Confirm receipt", d3).disabled).toBe(false);
    await typeInto(inputByName("raw_shop_name", d3), "Edited Store Before Submit");
    expect(d3.textContent).toContain("Editing merchant, NIP, amount, date, currency or type invalidates candidate tokens");
    expect(d3.textContent).toContain("Explicitly select Unlink transaction");
    expect(linkRadio("keep", d3).disabled).toBe(true);
    expect(linkRadio("keep", d3).checked).toBe(false);
    expect(linkRadio("unlink", d3).checked).toBe(false);
    expect(button("Confirm receipt", d3).disabled).toBe(true);

    // Reverting merchant restores Keep; editing NIP or amount also disables tokens immediately.
    await typeInto(inputByName("raw_shop_name", d3), "Synthetic Grocery");
    expect(linkRadio("keep", d3).disabled).toBe(false);
    await click(linkRadio("keep", d3));
    await typeInto(inputByName("total_amount", d3), "99.99");
    expect(linkRadio("keep", d3).disabled).toBe(true);
    expect(linkRadio("candidate:1", d3).disabled).toBe(true);
    expect(button("Confirm receipt", d3).disabled).toBe(true);
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(1);

    // 4. Unlinked needs_review with candidate never preselects candidate:0 or unlink; editing NIP clears choice & disables Confirm.
    vi.mocked(clients.rApi.receiptDetail)
      .mockImplementationOnce(() => ok({
        receipt: receiptDetail({ receipt_id: "rec-confirm", status: "needs_review", linked: false, version: 5 }),
        candidates: [candAlt],
      }))
      // Subsequent concurrent ledger 409 stale_source test reloads detail cleanly.
      .mockImplementationOnce(() => ok({
        receipt: receiptDetail({ receipt_id: "rec-confirm", status: "needs_review", linked: false, version: 5 }),
        candidates: [candAlt],
      }))
      .mockImplementationOnce(() => ok({
        receipt: receiptDetail({ receipt_id: "rec-confirm", status: "needs_review", linked: false, version: 5 }),
        candidates: [receiptCandidate({ entry_reference: "b".repeat(64), candidate_token: "tok-refreshed" })],
      }));

    await click(button("Close", dialog()));
    await click(button("Discard", dialog()));
    await click(button("Details"));
    const d4 = dialog();
    expect(linkRadio("candidate:0", d4).checked).toBe(false);
    expect(linkRadio("unlink", d4).checked).toBe(false);
    expect(button("Confirm receipt", d4).disabled).toBe(true);
    await click(linkRadio("candidate:0", d4));
    expect(button("Confirm receipt", d4).disabled).toBe(false);
    await typeInto(inputByName("raw_nip", d4), "5261040829");
    expect(linkRadio("candidate:0", d4).disabled).toBe(true);
    expect(linkRadio("candidate:0", d4).checked).toBe(false);
    expect(linkRadio("unlink", d4).checked).toBe(false);
    expect(button("Confirm receipt", d4).disabled).toBe(true);
    expect(d4.textContent).toContain("Editing merchant, NIP, amount, date, currency or type invalidates candidate tokens");

    // 5. Server 409 budget_receipt_stale_source (ledger update while fields untouched) reloads detail and explains.
    await click(button("Close", dialog()));
    await click(button("Discard", dialog()));
    await click(button("Details"));
    await click(linkRadio("candidate:0", dialog()));
    vi.mocked(clients.rApi.confirmReceipt).mockImplementationOnce(() => fail(409, "budget_receipt_stale_source"));
    await click(button("Confirm receipt", dialog()));
    expect(dialog().textContent).toContain("The candidate link token is no longer valid");
    expect(button("Confirm receipt", dialog()).disabled).toBe(true);
    await click(linkRadio("candidate:0", dialog()));
    await click(button("Confirm receipt", dialog()));
    expect(clients.rApi.confirmReceipt).toHaveBeenLastCalledWith(expect.objectContaining({
      link: expect.objectContaining({ candidate_token: "tok-refreshed" }) as unknown,
    }));
  });

  it("ignores stale detail responses older than the latest Confirm version and clears detailState when closed after 404", async () => {
    const clients = fakeClients([
      receiptSummary({ receipt_id: "rec-a", raw_shop_name: "Secret Store A", version: 5 }),
      receiptSummary({ receipt_id: "rec-b", raw_shop_name: "Receipt B", version: 1 }),
    ]);

    const slowDetailReload = deferred<ReceiptDetailResult>();
    vi.mocked(clients.rApi.receiptDetail)
      .mockImplementationOnce(() => ok({ receipt: receiptDetail({ receipt_id: "rec-a", raw_shop_name: "Secret Store A", version: 5 }), candidates: [] }))
      .mockImplementationOnce(() => slowDetailReload.promise);

    await renderReceipts(clients, { revision: 1 });
    await click(openDetailButton(0));
    expect(dialog().textContent).toContain("Version 5");
    await click(inputByName("auto_advance_on_confirm", dialog()));

    // Simulate a Budget reload bumping revision while Confirm starts: slowDetailReload (v5) is in flight.
    await renderReceipts(clients, { revision: 2 });
    await click(button("Confirm receipt", dialog()));
    expect(dialog().textContent).toContain("Version 6");

    // Now the stale reload finishes with Version 5 — it MUST NOT overwrite saved Version 6.
    await act(async () => {
      slowDetailReload.resolve({
        ok: true,
        data: { receipt: receiptDetail({ receipt_id: "rec-a", raw_shop_name: "Secret Store A", version: 5 }), candidates: [] },
      });
      await Promise.resolve();
    });
    await settle();
    expect(dialog().textContent).toContain("Version 6");
    expect(dialog().textContent).not.toContain("Version 5");

    await click(button("Confirm receipt", dialog()));
    expect(clients.rApi.confirmReceipt).toHaveBeenLastCalledWith(expect.objectContaining({ expected_version: 6 }));

    // Close via 404 on Confirm -> clears detailState cleanly so opening Receipt B never flashes Secret Store A.
    vi.mocked(clients.rApi.confirmReceipt).mockImplementationOnce(() => fail(404, "budget_receipt_not_found"));
    await click(button("Confirm receipt", dialog()));
    expect(host.querySelector('[role="dialog"]')).toBeNull();

    const loadingB = deferred<ReceiptDetailResult>();
    vi.mocked(clients.rApi.receiptDetail).mockImplementationOnce(() => loadingB.promise);
    await click(openDetailById("rec-b"));
    const drawerB = dialog();
    expect(drawerB.textContent).toContain("Loading document details");
    expect(drawerB.textContent).not.toContain("Secret Store A");

    await act(async () => {
      loadingB.resolve({
        ok: true,
        data: { receipt: receiptDetail({ receipt_id: "rec-b", raw_shop_name: "Receipt B", version: 1 }), candidates: [] },
      });
      await Promise.resolve();
    });
    await settle();
    expect(dialog().textContent).toContain("Receipt B");
  });

  it("keeps mutation locks across panel unmount/remount, prevents double-submit, and respects confirmation dialog", async () => {
    const clients = fakeClients([
      receiptSummary({ receipt_id: "rec-a", raw_shop_name: "Receipt A", version: 7 }),
      receiptSummary({ receipt_id: "rec-b", raw_shop_name: "Receipt B", version: 2 }),
    ]);
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => ok({
      receipt: receiptDetail({ receipt_id: id, raw_shop_name: id === "rec-a" ? "Receipt A" : "Receipt B", version: 7 }),
      candidates: [],
    }));

    const pendingConfirm = deferred<{ ok: true; receipt: ReceiptDetail }>();
    vi.mocked(clients.rApi.confirmReceipt).mockImplementationOnce(() => pendingConfirm.promise);

    await renderReceipts(clients);
    await click(openDetailButton(0));
    const drawer = dialog();

    const confirmBtn = button("Confirm receipt", drawer);
    await act(async () => {
      confirmBtn.click();
      confirmBtn.click();
      await Promise.resolve();
    });
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(1);
    expect(openDetailButton(1).disabled).toBe(true);

    // Unmount and remount ReceiptsView with the same rApi -> lock on rec-a survives remount until settled!
    await act(async () => {
      root.unmount();
      root = createRoot(host);
      await Promise.resolve();
    });
    await renderReceipts(clients);
    expect(host.textContent).toContain("Confirming…");
    await click(openDetailButton(0));
    expect(button("Confirming…", dialog()).disabled).toBe(true);
    await submit(dialog().querySelector<HTMLFormElement>("form.budget-receipt-confirm"));
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(1);

    await act(async () => {
      pendingConfirm.resolve({
        ok: true,
        data: { ok: true, receipt: receiptDetail({ receipt_id: "rec-a", status: "confirmed", version: 8 }) },
      });
      await Promise.resolve();
    });
    await settle();
    expect(openDetailButton(1).disabled).toBe(false);

    // Delete with confirmation dialog & double-click guard.
    const pendingDelete = deferred<{ ok: true; deleted: true }>();
    vi.mocked(clients.rApi.deleteReceipt).mockImplementationOnce(() => pendingDelete.promise);

    await click(button("Delete document", dialog()));
    const confirmBox = alertBox(dialog());
    await click(button("Cancel", confirmBox));
    expect(dialog().querySelector('[role="alertdialog"]')).toBeNull();

    await click(button("Delete document", dialog()));
    const delConfirmBtn = button("Confirm deletion", dialog());
    await act(async () => {
      delConfirmBtn.click();
      delConfirmBtn.click();
      await Promise.resolve();
    });
    expect(clients.rApi.deleteReceipt).toHaveBeenCalledTimes(1);

    await act(async () => {
      pendingDelete.resolve({ ok: true, data: { ok: true, deleted: true } });
      await Promise.resolve();
    });
    await settle();
    expect(host.querySelector('[role="dialog"]')).toBeNull();
  });

  it("propagates 401/403 even after unmounting, clears search text on 404 disable, and discards stale epochs", async () => {
    const revokeUrlSpy = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:temp-img");

    const clients = fakeClients([receiptSummary({ receipt_id: "rec-auth", image_available: true })]);
    const pendingList = deferred<ReceiptListResult>();

    vi.mocked(clients.rApi.receiptDetail).mockImplementationOnce(() => ok({
      receipt: receiptDetail({ receipt_id: "rec-auth", image_available: true }),
      candidates: [],
    }));

    const { onAccessLoss } = await renderReceipts(clients);
    await click(button("Details"));
    expect(host.querySelector("img.budget-receipt-image")).not.toBeNull();

    vi.mocked(clients.rApi.confirmReceipt).mockImplementationOnce(() => fail(403, "budget_forbidden"));
    await click(button("Confirm receipt"));
    expect(onAccessLoss).toHaveBeenCalled();
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    expect(revokeUrlSpy).toHaveBeenCalledWith("blob:temp-img");

    vi.mocked(clients.rApi.receiptsList)
      .mockImplementationOnce(() => pendingList.promise)
      .mockImplementationOnce(() => ok<ReceiptListResult>({
        receipts: [receiptSummary({ receipt_id: "rec-fresh", raw_shop_name: "Fresh Epoch Store" })],
        next_cursor: null,
      }));
    await renderReceipts(clients, { revision: 1 });
    await renderReceipts(clients, { revision: 2 });
    expect(host.textContent).toContain("Fresh Epoch Store");
    await act(async () => {
      pendingList.resolve({
        ok: true,
        data: { receipts: [receiptSummary({ receipt_id: "rec-stale", raw_shop_name: "Stale Epoch Store" })], next_cursor: null },
      });
      await Promise.resolve();
    });
    await settle();
    expect(host.textContent).toContain("Fresh Epoch Store");
    expect(host.textContent).not.toContain("Stale Epoch Store");

    vi.mocked(clients.rApi.receiptsSearch).mockImplementationOnce(() => fail(404, "budget_receipts_disabled"));
    await typeInto(inputByName("query"), "Sensitive Search");
    await submit(host.querySelector(".budget-range"));
    expect(host.textContent).toContain("Receipts are disabled on this server");
    expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(0);

    vi.mocked(clients.rApi.receiptsList).mockImplementationOnce(() => ok<ReceiptListResult>({ receipts: [], next_cursor: null }));
    await renderReceipts(clients, { revision: 3 });
    expect(inputByName("query").value).toBe("");
    expect(clients.rApi.receiptsList).toHaveBeenLastCalledWith({ limit: 50, statuses: NEEDS_ACTION_STATUSES });

    const unmountedRead = deferred<ReceiptListResult>();
    const accessLossUnmount = vi.fn(() => true);
    vi.mocked(clients.rApi.receiptsList).mockImplementationOnce(() => unmountedRead.promise);
    await renderReceipts(clients, { revision: 4, onAccessLoss: accessLossUnmount });
    await act(async () => {
      root.unmount();
      root = createRoot(host);
      unmountedRead.resolve({ ok: false, status: 401, error: "budget_http_401" });
      await Promise.resolve();
    });
    expect(accessLossUnmount).toHaveBeenCalledWith({ ok: false, status: 401, error: "budget_http_401" });
  });

  it("preserves discount when net line amount is reformatted or edited, and supports gross/discount/net editing", async () => {
    const clients = fakeClients([
      receiptSummary({ receipt_id: "rec-disc", status: "needs_review", total_amount: "9.00", linked: false }),
    ]);
    vi.mocked(clients.rApi.receiptDetail).mockImplementation(() => ok({
      receipt: receiptDetail({
        receipt_id: "rec-disc",
        status: "needs_review",
        total_amount: "9.00",
        linked: false,
        lines: [{
          line_no: 1,
          line_kind: "item",
          raw_name: "Roasted Coffee",
          raw_name_key: "roasted coffee",
          ptu_code: "A",
          quantity: "1",
          raw_unit: "szt",
          unit_price_raw: "10.00",
          gross_line_total: "10.00",
          discount_amount: "1.00",
          net_line_total: "9.00",
        }],
      }),
      candidates: [],
    }));

    await renderReceipts(clients);
    await click(openDetailButton(0));
    const drawer = dialog();

    // Reformatting net "9.00" -> "9," -> "9,00" preserves gross 10 and discount 1 and omits `lines` since decimal value is unchanged.
    await typeInto(inputByName("line_net", drawer), "9,");
    await typeInto(inputByName("line_net", drawer), "9,00");
    expect(inputByName("line_gross", drawer).value).toBe("10.00");
    expect(inputByName("line_discount", drawer).value).toBe("1.00");

    await click(button("Confirm receipt", drawer));
    const reformatCall = vi.mocked(clients.rApi.confirmReceipt).mock.calls[0]?.[0];
    expect(reformatCall).toMatchObject({ total_amount: "9", link: null });
    expect("lines" in (reformatCall ?? {})).toBe(false);

    // Reopen and edit net -> discount stays 1, gross updates cleanly; then edit discount -> net updates cleanly.
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    await click(openDetailButton(0));
    const drawer2 = dialog();
    await typeInto(inputByName("line_net", drawer2), "8.00");
    expect(inputByName("line_gross", drawer2).value).toBe("9");
    expect(inputByName("line_discount", drawer2).value).toBe("1.00");

    await typeInto(inputByName("line_gross", drawer2), "12.00");
    expect(inputByName("line_discount", drawer2).value).toBe("1.00");
    expect(inputByName("line_net", drawer2).value).toBe("11");

    await typeInto(inputByName("line_discount", drawer2), "2.50");
    expect(inputByName("line_gross", drawer2).value).toBe("12.00");
    expect(inputByName("line_net", drawer2).value).toBe("9.5");

    await typeInto(inputByName("total_amount", drawer2), "9.50");
    await click(button("Confirm receipt", drawer2));
    expect(clients.rApi.confirmReceipt).toHaveBeenLastCalledWith(expect.objectContaining({
      total_amount: "9.5",
      lines: [expect.objectContaining({
        gross_line_total: "12",
        discount_amount: "2.5",
        net_line_total: "9.5",
      }) as unknown],
    }));

    // Entering the redacted placeholder into an editable line is blocked before submit.
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    await click(openDetailButton(0));
    const drawer3 = dialog();
    await typeInto(inputByName("line_name", drawer3), REDACTED_VALUE);
    await click(button("Confirm receipt", drawer3));
    expect(drawer3.textContent).toContain("Line editing is disabled because one or more lines contain redacted data.");
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(2);
  });

  it("disables line editing with a hint and omits lines when confirming a receipt containing redacted lines", async () => {
    const clients = fakeClients(
      [receiptSummary({ receipt_id: "rec-red", status: "needs_review", total_amount: "42.50", linked: false })],
      receiptDetail({ receipt_id: "rec-red", status: "needs_review", total_amount: "42.50", linked: false }),
    );
    await renderReceipts(clients);
    await click(openDetailButton(0));
    const drawer = dialog();

    expect(drawer.textContent).toContain("Line editing is disabled because one or more lines contain redacted data.");
    expect(button("Add item", drawer).disabled).toBe(true);
    for (const field of ["line_name", "line_gross", "line_discount", "line_net"]) {
      for (const el of drawer.querySelectorAll<HTMLInputElement>(`input[name="${field}"]`)) {
        expect(el.disabled).toBe(true);
      }
    }
    for (const btn of [...drawer.querySelectorAll("button")].filter((b) => b.textContent === "Remove")) {
      expect(btn.disabled).toBe(true);
    }

    await typeInto(inputByName("raw_shop_name", drawer), "Updated Safe Shop");
    await click(button("Confirm receipt", drawer));
    const sent = vi.mocked(clients.rApi.confirmReceipt).mock.calls[0]?.[0];
    expect(sent).toMatchObject({ receipt_id: "rec-red", raw_shop_name: "Updated Safe Shop" });
    expect("lines" in (sent ?? {})).toBe(false);
    expect("raw_nip" in (sent ?? {})).toBe(false);
  });

  it("shows and submits only the total when a redacted receipt would need a remainder", async () => {
    const detail = receiptDetail({ status: "draft", total_amount: "50.00", math_delta: "-7.50" });
    const candidate = receiptCandidate({ amount: "50.00", match_strength: "nip" });
    const clients = fakeClients([detail], detail, [candidate]);

    await renderReceipts(clients, { locale: "pl" });
    await click(openDetailButton(0, "Szczegóły"));
    const drawer = dialog();

    expect(drawer.textContent).toContain("Pozycje odczytane częściowo — zostanie zapisana tylko suma.");
    expect(drawer.textContent).not.toContain("Przy zatwierdzaniu zachowane zostaną zapisane pozycje.");
    expect(drawer.textContent).not.toContain("różnica 7,50 zł jako pozostałe");
    expect(inputByName("line_name", drawer).disabled).toBe(true);
    expect(linkRadio("candidate:0", drawer).checked).toBe(true);
    const confirm = button("Zatwierdź dokument", drawer);
    expect(confirm.disabled).toBe(false);
    await click(confirm);

    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(1);
    const request = vi.mocked(clients.rApi.confirmReceipt).mock.calls[0]?.[0];
    expect(request).toMatchObject({
      total_amount: "50",
      link: {
        account_id: candidate.account_id,
        entry_reference: candidate.entry_reference,
        candidate_token: candidate.candidate_token,
      },
    });
    expect(request?.lines).toEqual([{
      line_kind: "other",
      raw_name: "Tylko suma",
      ptu_code: null,
      quantity: "1",
      raw_unit: null,
      unit_price_raw: null,
      gross_line_total: "50",
      discount_amount: "0",
      net_line_total: "50",
    }]);
  });

  it("omits redacted merchant name in bulk confirm instead of echoing [usunięto]", async () => {
    const redactedImportRow = receiptSummary({
      receipt_id: "imp-redacted-shop",
      status: "imported",
      source_kind: "email",
      document_kind: "payment_confirmation",
      raw_shop_name: REDACTED_VALUE,
      raw_nip: "7791011327",
      total_amount: "30.00",
      version: 4,
    });
    const clients = fakeClients([redactedImportRow]);
    clients.rApi.receiptsBulkPreview = vi.fn(() => ok({ rows: [], truncated: false }));
    vi.mocked(clients.rApi.receiptDetail).mockImplementation(() => ok({
      receipt: receiptDetail({
        receipt_id: "imp-redacted-shop",
        status: "imported",
        source_kind: "email",
        document_kind: "payment_confirmation",
        raw_shop_name: REDACTED_VALUE,
        raw_nip: "7791011327",
        payment_method: null,
        total_amount: "30.00",
        lines: [{
          line_no: 1,
          line_kind: "other",
          raw_name: REDACTED_VALUE,
          raw_name_key: "[usunieto]",
          ptu_code: null,
          quantity: "1",
          raw_unit: null,
          unit_price_raw: null,
          gross_line_total: "30.00",
          discount_amount: "0",
          net_line_total: "30.00",
        }],
        version: 4,
      }),
      candidates: [],
    }));
    await renderReceipts(clients, { certainMatchesSupported: true });
    await click(button("Select receipts from NIP 7791011327"));
    await click(button("Confirm selected (1)"));
    const modal = dialog();
    const choice = modal.querySelector<HTMLInputElement>('tbody input[type="checkbox"]');
    if (choice === null) throw new Error("Missing explicit no-link choice");
    await click(choice);
    await click(button("Confirm selected matches", modal));
    const payload = vi.mocked(clients.rApi.confirmReceipt).mock.calls[0]?.[0];
    expect(payload).toMatchObject({ receipt_id: "imp-redacted-shop", expected_version: 4 });
    expect("raw_shop_name" in (payload ?? {})).toBe(false);
    expect("raw_nip" in (payload ?? {})).toBe(false);
    expect("lines" in (payload ?? {})).toBe(false);
  });

  it("reloads the list after confirm or delete fails with a network or unknown error", async () => {
    const confirmedRow = receiptSummary({ status: "confirmed", version: 2 });
    const clients = fakeClients([receiptSummary({ status: "needs_review", version: 1 })]);
    await renderReceipts(clients);

    // Confirm commits on server, response fails with unknown error: mounted drawer shows error and list still reloads.
    await click(openDetailButton(0));
    vi.mocked(clients.rApi.receiptsList).mockImplementation(() => ok({ receipts: [confirmedRow], next_cursor: null }));
    vi.mocked(clients.rApi.confirmReceipt).mockImplementationOnce(() => fail(200, "budget_unknown_outcome"));
    const listCallsBeforeConfirm = vi.mocked(clients.rApi.receiptsList).mock.calls.length;
    await click(button("Confirm receipt", dialog()));
    expect(dialog().querySelector('[role="alert"]')).not.toBeNull();
    expect(vi.mocked(clients.rApi.receiptsList).mock.calls.length).toBeGreaterThan(listCallsBeforeConfirm);
    await click(button("Close", dialog()));
    expect(host.querySelector(".budget-receipts")?.textContent).toContain("Confirmed");

    // Delete commits on server, response fails with network error: mounted drawer shows error and list still reloads.
    vi.mocked(clients.rApi.receiptDetail).mockImplementation(() =>
      ok({ receipt: receiptDetail({ status: "confirmed", version: 2 }), candidates: [] }));
    await click(openDetailButton(0));
    vi.mocked(clients.rApi.receiptsList).mockImplementation(() => ok({ receipts: [], next_cursor: null }));
    vi.mocked(clients.rApi.deleteReceipt).mockImplementationOnce(() => fail(0, "budget_network_error"));
    const listCallsBeforeDelete = vi.mocked(clients.rApi.receiptsList).mock.calls.length;
    await click(button("Delete document", dialog()));
    await click(button("Confirm deletion", dialog()));
    expect(dialog().querySelector('[role="alert"]')).not.toBeNull();
    expect(vi.mocked(clients.rApi.receiptsList).mock.calls.length).toBeGreaterThan(listCallsBeforeDelete);
    await click(button("Close", dialog()));
    expect(host.querySelector(".budget-receipts")?.textContent).not.toContain("Synthetic Grocery");
  });

  it("shows candidates in the detail drawer for imported receipts without preselecting them", async () => {
    const candUnrelated = receiptCandidate({
      entry_reference: "b".repeat(64),
      candidate_token: "tok-imp-unrelated",
      date_distance: 25,
      merchant_token_hit: false,
    });
    const candHit = receiptCandidate({
      entry_reference: "a".repeat(64),
      candidate_token: "tok-imp-a",
      date_distance: 23,
      merchant_token_hit: true,
      match_strength: "distinctive",
    });
    const impSummary = receiptSummary({
      receipt_id: "imp-drawer",
      status: "imported",
      source_kind: "email",
      document_kind: "invoice",
      raw_shop_name: "Orange",
      due_date: "2026-11-30",
      payment_method: null,
      total_amount: "88.10",
    });
    const impDetail = receiptDetail({
      receipt_id: "imp-drawer",
      status: "imported",
      source_kind: "email",
      document_kind: "invoice",
      raw_shop_name: "Orange",
      due_date: "2026-11-30",
      payment_method: null,
      total_amount: "88.10",
      lines: [{
        line_no: 1,
        line_kind: "other",
        raw_name: "Invoice summary",
        raw_name_key: "invoice summary",
        ptu_code: null,
        quantity: "1",
        raw_unit: null,
        unit_price_raw: null,
        gross_line_total: "88.10",
        discount_amount: "0",
        net_line_total: "88.10",
      }],
    });
    const clients = fakeClients([impSummary]);
    vi.mocked(clients.rApi.receiptDetail)
      .mockImplementationOnce(() => ok({ receipt: impDetail, candidates: [candUnrelated] }))
      .mockImplementationOnce(() => ok({ receipt: impDetail, candidates: [candHit, candUnrelated] }));

    // 1. Ambiguous (unlinked + candidates present): Confirm disabled until user picks "no link" or a candidate.
    await renderReceipts(clients);
    await click(openDetailButton(0));
    const drawer1 = dialog();
    expect(linkRadio("unlink", drawer1).checked).toBe(false);
    expect(linkRadio("candidate:0", drawer1).checked).toBe(false);
    expect(linkRadio("candidate:0", drawer1).disabled).toBe(false);
    expect(button("Confirm receipt", drawer1).disabled).toBe(true);
    expect(drawer1.textContent).not.toContain("Candidates are only checked on review");

    await click(linkRadio("unlink", drawer1));
    expect(button("Confirm receipt", drawer1).disabled).toBe(false);
    await click(button("Confirm receipt", drawer1));
    expect(clients.rApi.confirmReceipt).toHaveBeenLastCalledWith(expect.objectContaining({
      receipt_id: "imp-drawer",
      link: null,
    }));

    // 2. Explicitly picking a candidate in the drawer links it on confirm.
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    await click(openDetailButton(0));
    const drawer2 = dialog();
    expect(linkRadio("unlink", drawer2).checked).toBe(false);
    expect(linkRadio("candidate:0", drawer2).checked).toBe(false);
    expect(button("Confirm receipt", drawer2).disabled).toBe(true);
    await click(linkRadio("candidate:1", drawer2));
    expect(button("Confirm receipt", drawer2).disabled).toBe(false);
    await click(button("Confirm receipt", drawer2));
    expect(clients.rApi.confirmReceipt).toHaveBeenLastCalledWith(expect.objectContaining({
      receipt_id: "imp-drawer",
      link: { account_id: "local-a", entry_reference: "b".repeat(64), candidate_token: "tok-imp-unrelated" },
    }));
  });

  it("preselects a single strong match in the detail drawer and supports Zmień and Odłącz flows", async () => {
    const candNip = receiptCandidate({
      entry_reference: "1".repeat(64),
      candidate_token: "tok-nip-1",
      date_distance: 0,
      merchant_token_hit: true,
      match_strength: "nip",
    });
    const candDist = receiptCandidate({
      entry_reference: "2".repeat(64),
      candidate_token: "tok-dist-1",
      date_distance: 2,
      booking_date: "2026-11-16",
      merchant_token_hit: true,
      match_strength: "distinctive",
    });
    const candGeneric = receiptCandidate({
      entry_reference: "3".repeat(64),
      candidate_token: "tok-gen-1",
      merchant_token_hit: true,
      match_strength: "generic",
    });
    const candNone = receiptCandidate({
      entry_reference: "4".repeat(64),
      candidate_token: "tok-none-1",
      merchant_token_hit: false,
      match_strength: "none",
    });

    const rows = [
      receiptSummary({ receipt_id: "rec-nip", status: "imported", raw_shop_name: "Biedronka" }),
      receiptSummary({ receipt_id: "rec-dist", status: "draft", raw_shop_name: "Biedronka" }),
      receiptSummary({ receipt_id: "rec-review", status: "needs_review", raw_shop_name: "Biedronka" }),
      receiptSummary({ receipt_id: "rec-gen", status: "imported", raw_shop_name: "Biedronka" }),
      receiptSummary({ receipt_id: "rec-none", status: "imported", raw_shop_name: "Biedronka" }),
      receiptSummary({ receipt_id: "rec-two", status: "imported", raw_shop_name: "Biedronka" }),
      receiptSummary({ receipt_id: "rec-conf-u", status: "confirmed", raw_shop_name: "Biedronka" }),
      receiptSummary({ receipt_id: "rec-conf-l", status: "confirmed", raw_shop_name: "Biedronka" }),
      receiptSummary({ receipt_id: "rec-cash", status: "imported", raw_shop_name: "Biedronka" }),
    ];
    const baseDetail = (overrides: Partial<ReceiptDetail> = {}) => receiptDetail({
      status: "imported",
      linked: false,
      linked_account_id: null,
      linked_entry_ref: null,
      payment_method: "card",
      ...overrides,
    });

    const clients = fakeClients(rows);
    vi.mocked(clients.rApi.receiptDetail)
      // 1. PL imported single "nip" -> banner + preselect + Zmień
      .mockImplementationOnce(() => ok({ receipt: baseDetail({ receipt_id: "rec-nip", status: "imported" }), candidates: [candNip] }))
      // 2. PL draft single "distinctive" -> banner + Odłącz / bez powiązania -> sends link: null (+ post-confirm detail reload)
      .mockImplementationOnce(() => ok({ receipt: baseDetail({ receipt_id: "rec-dist", status: "draft" }), candidates: [candDist] }))
      .mockImplementationOnce(() => ok({ receipt: baseDetail({ receipt_id: "rec-dist", status: "confirmed", version: 2 }), candidates: [] }))
      // 3. EN needs_review single "nip" -> 1-click Confirm sends candNip link (+ post-confirm detail reload)
      .mockImplementationOnce(() => ok({ receipt: baseDetail({ receipt_id: "rec-review", status: "needs_review" }), candidates: [candNip] }))
      .mockImplementationOnce(() => ok({ receipt: baseDetail({ receipt_id: "rec-review", status: "confirmed", linked: true, version: 2 }), candidates: [] }))
      // 4. EN single "generic" -> NO preselect
      .mockImplementationOnce(() => ok({ receipt: baseDetail({ receipt_id: "rec-gen", status: "imported" }), candidates: [candGeneric] }))
      // 5. EN single "none" -> NO preselect
      .mockImplementationOnce(() => ok({ receipt: baseDetail({ receipt_id: "rec-none", status: "imported" }), candidates: [candNone] }))
      // 6. EN two candidates even when first is "nip" -> NO preselect
      .mockImplementationOnce(() => ok({ receipt: baseDetail({ receipt_id: "rec-two", status: "imported" }), candidates: [candNip, candNone] }))
      // 7. EN linked / stored link changed -> NO preselect
      .mockImplementationOnce(() => ok({
        receipt: baseDetail({
          receipt_id: "rec-review",
          status: "needs_review",
          linked: false,
          linked_account_id: "local-a",
          linked_entry_ref: "9".repeat(64),
        }),
        candidates: [candNip],
      }))
      // 8. EN confirmed unlinked & confirmed linked re-edit with single "nip" -> NO preselect
      .mockImplementationOnce(() => ok({ receipt: baseDetail({ receipt_id: "rec-conf-u", status: "confirmed", linked: false }), candidates: [candNip] }))
      .mockImplementationOnce(() => ok({
        receipt: baseDetail({
          receipt_id: "rec-conf-l",
          status: "confirmed",
          linked: true,
          linked_account_id: "local-a",
          linked_entry_ref: "1".repeat(64),
        }),
        candidates: [candNip],
      }))
      // 9. EN cash payment unlinked with single "nip" -> NO banner, unlink selected
      .mockImplementationOnce(() => ok({
        receipt: baseDetail({ receipt_id: "rec-cash", status: "imported", payment_method: "cash" }),
        candidates: [candNip],
      }));

    // PL flow: banner content, Zmień focus & clear, then next receipt Odłącz flow.
    await renderReceipts(clients, { locale: "pl" });
    await click(openDetailButton(0, "Szczegóły"));
    const dPl1 = dialog();
    const bannerPl1 = dPl1.querySelector<HTMLElement>(".budget-receipt-suggested");
    expect(bannerPl1).not.toBeNull();
    expect(bannerPl1?.textContent).toContain("Sugerowane dopasowanie");
    expect(bannerPl1?.textContent).toContain("Synthetic Checking");
    expect(bannerPl1?.textContent).toContain("2026-11-14");
    expect(bannerPl1?.textContent).toContain("42,50");
    expect(bannerPl1?.querySelector('[data-match-strength="nip"]')?.textContent).toBe("NIP");
    expect(linkRadio("candidate:0", dPl1).checked).toBe(true);
    const submitPl1 = dPl1.querySelector<HTMLButtonElement>("form.budget-receipt-confirm button.budget-primary");
    expect(submitPl1?.disabled).toBe(false);

    await click(button("Zmień", dPl1));
    expect(dPl1.querySelector(".budget-receipt-suggested")).toBeNull();
    expect(linkRadio("candidate:0", dPl1).checked).toBe(false);
    expect(linkRadio("unlink", dPl1).checked).toBe(false);
    expect(submitPl1?.disabled).toBe(true);
    expect(document.activeElement).toBe(linkRadio("candidate:0", dPl1).closest("fieldset"));

    await click(linkRadio("candidate:0", dPl1));
    expect(submitPl1?.disabled).toBe(false);
    await click(button("Zamknij", dPl1));

    await click(openDetailButton(1, "Szczegóły"));
    const dPl2 = dialog();
    const bannerPl2 = dPl2.querySelector<HTMLElement>(".budget-receipt-suggested");
    expect(bannerPl2).not.toBeNull();
    expect(bannerPl2?.querySelector('[data-match-strength="distinctive"]')?.textContent).toBe("Sprzedawca");
    expect(linkRadio("candidate:0", dPl2).checked).toBe(true);
    await click(button("Odłącz / bez powiązania", dPl2));
    expect(dPl2.querySelector(".budget-receipt-suggested")).toBeNull();
    expect(linkRadio("unlink", dPl2).checked).toBe(true);
    await click(inputByName("auto_advance_on_confirm", dPl2));
    const submitPl2 = dPl2.querySelector<HTMLButtonElement>("form.budget-receipt-confirm button.budget-primary");
    if (submitPl2 === null) throw new Error("expected submit button");
    expect(submitPl2.disabled).toBe(false);
    await click(submitPl2);
    expect(clients.rApi.confirmReceipt).toHaveBeenLastCalledWith(expect.objectContaining({
      receipt_id: "rec-dist",
      link: null,
    }));
    await click(button("Zamknij", dPl2));

    // EN flow: one-click confirm on needs_review + all non-preselection cases.
    await renderReceipts(clients, { locale: "en" });
    await click(openDetailButton(2));
    const dEn1 = dialog();
    const bannerEn1 = dEn1.querySelector<HTMLElement>(".budget-receipt-suggested");
    expect(bannerEn1).not.toBeNull();
    expect(bannerEn1?.textContent).toContain("Suggested match");
    expect(bannerEn1?.querySelector('[data-match-strength="nip"]')?.textContent).toBe("NIP match");
    expect(linkRadio("candidate:0", dEn1).checked).toBe(true);
    expect(button("Confirm receipt", dEn1).disabled).toBe(false);
    await click(button("Confirm receipt", dEn1));
    expect(clients.rApi.confirmReceipt).toHaveBeenLastCalledWith(expect.objectContaining({
      receipt_id: "rec-review",
      link: { account_id: "local-a", entry_reference: "1".repeat(64), candidate_token: "tok-nip-1" },
    }));
    await click(button("Close", dEn1));

    // generic, none, 2+ candidates, stored link changed -> no banner, empty choice, Confirm disabled.
    for (const rowIdx of [3, 4, 5, 2]) {
      await click(openDetailButton(rowIdx));
      const d = dialog();
      expect(d.querySelector(".budget-receipt-suggested")).toBeNull();
      expect(linkRadio("candidate:0", d).checked).toBe(false);
      expect(linkRadio("unlink", d).checked).toBe(false);
      expect(button("Confirm receipt", d).disabled).toBe(true);
      await click(button("Close", d));
    }

    // confirmed unlinked -> no banner, unlink auto-selected, no candidate offered.
    await click(openDetailButton(6));
    const dConfirmedUnlinked = dialog();
    expect(dConfirmedUnlinked.querySelector(".budget-receipt-suggested")).toBeNull();
    expect(dConfirmedUnlinked.querySelector('input[name="link_choice"][value="candidate:0"]')).toBeNull();
    expect(linkRadio("unlink", dConfirmedUnlinked).checked).toBe(true);
    expect(button("Confirm receipt", dConfirmedUnlinked).disabled).toBe(false);
    await click(button("Close", dConfirmedUnlinked));

    // confirmed linked (re-edit) -> no banner, empty choice, Confirm disabled until explicit Unlink.
    await click(openDetailButton(7));
    const dConfirmedLinked = dialog();
    expect(dConfirmedLinked.querySelector(".budget-receipt-suggested")).toBeNull();
    expect(dConfirmedLinked.querySelector('input[name="link_choice"][value="candidate:0"]')).toBeNull();
    expect(linkRadio("unlink", dConfirmedLinked).checked).toBe(false);
    expect(button("Confirm receipt", dConfirmedLinked).disabled).toBe(true);
    await click(button("Close", dConfirmedLinked));

    // cash payment -> no banner, no candidate preselected (unlink auto-selected for cash).
    await click(openDetailButton(8));
    const dCash = dialog();
    expect(dCash.querySelector(".budget-receipt-suggested")).toBeNull();
    expect(linkRadio("unlink", dCash).checked).toBe(true);
    expect(button("Confirm receipt", dCash).disabled).toBe(false);
    await click(button("Close", dCash));
  });

  it.each(["weak", "medium", "strong"] as const)("shows a %s card round-up in the match and confirm rows", async (strength) => {
    const candidate = receiptCandidate({
      amount: "43",
      date_distance: strength === "strong" ? 0 : 1,
      transaction_date: strength === "strong" ? "2026-11-14" : "2026-11-15",
      merchant_token_hit: strength !== "weak",
      match_strength: strength,
      match_rule: "rounded_up",
      rounding_delta: "0.5",
    });
    const detail = receiptDetail({ status: "imported" });
    const clients = fakeClients([detail]);
    vi.mocked(clients.rApi.receiptDetail).mockImplementation(() => ok({ receipt: detail, candidates: [candidate] }));

    await renderReceipts(clients, { locale: "pl" });
    await click(openDetailButton(0, "Szczegóły"));

    const drawer = dialog();
    const radio = linkRadio("candidate:0", drawer);
    const matchRow = drawer.querySelector(".budget-receipt-suggested .budget-entry-main");
    expect(matchRow?.textContent ?? "").toContain("zaokrąglenie +0,50 zł");
    expect(radio.closest("form.budget-receipt-confirm label")?.textContent ?? "").toContain("zaokrąglenie +0,50 zł");
    // Without the shop in the bank's text only the amount speaks for it, so both rows say so.
    for (const row of [matchRow, radio.closest("label")]) {
      expect((row?.textContent ?? "").includes("To może być inny sprzedawca")).toBe(strength === "weak");
    }
    const badge = drawer.querySelector(".budget-receipt-suggested [data-match-strength]");
    expect(badge?.getAttribute("data-match-strength") ?? null).toBe(strength === "weak" ? null : strength);
    expect(radio.checked).toBe(strength === "strong");
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
  });

  it("shows what the bank calls each suggested transaction", async () => {
    const named = receiptCandidate({
      candidate_token: "tok-named", counterparty: "Synthetic Shop Centre", title: "Purchase 4711",
      match_rule: "rounded_up", match_strength: "medium", rounding_delta: "0.5",
    });
    const unnamed = receiptCandidate({
      entry_reference: "b".repeat(64), candidate_token: "tok-unnamed", counterparty: REDACTED_VALUE,
    });
    const detail = receiptDetail({ status: "imported" });
    const clients = fakeClients([detail], detail, [named, unnamed]);

    await renderReceipts(clients);
    await click(openDetailButton(0));

    const drawer = dialog();
    const rows = [
      drawer.querySelector(".budget-receipt-suggested .budget-entry-main"),
      ...["candidate:0", "candidate:1"].map((value) => linkRadio(value, drawer).closest("label")),
    ];
    expect(rows.map((row) => row?.querySelector("bdi")?.textContent ?? null)).toEqual([
      "Synthetic Shop Centre · Purchase 4711", "Synthetic Shop Centre · Purchase 4711", null,
    ]);
    expect(rows[2]?.textContent).not.toContain(REDACTED_VALUE);
  });

  it("warns about the same amount in another shop next to a round-up in the right one", async () => {
    const rounded = receiptCandidate({
      entry_reference: "a".repeat(64), amount: "43", candidate_token: "tok-rounded",
      merchant_token_hit: true, match_strength: "medium", match_rule: "rounded_up", rounding_delta: "0.5",
    });
    const elsewhere = receiptCandidate({
      entry_reference: "b".repeat(64), candidate_token: "tok-elsewhere", merchant_token_hit: false, match_strength: "none",
    });
    const detail = receiptDetail({ status: "imported" });
    const clients = fakeClients([detail], detail, [rounded, elsewhere]);

    await renderReceipts(clients);
    await click(openDetailButton(0));

    const drawer = dialog();
    const [right, other] = ["candidate:0", "candidate:1"].map((value) => linkRadio(value, drawer));
    expect(right?.closest("label")?.textContent).toContain("Merchant match");
    expect(right?.closest("label")?.textContent).not.toContain("May be a different merchant");
    expect(other?.closest("label")?.querySelector("strong")?.textContent).toBe("May be a different merchant");
    expect(right?.checked || other?.checked).toBe(false);
    expect(button("Confirm receipt", drawer).disabled).toBe(true);
  });

  it.each([
    { amount: "43.20", delta: "0.7", note: "Podobna kwota (+0,70 zł)" },
    { amount: "41.80", delta: "-0.7", note: "Podobna kwota (−0,70 zł)" },
  ])("shows a similar amount at $delta without preselecting the candidate", async ({ amount, delta, note }) => {
    const candidate = receiptCandidate({
      amount,
      amount_delta: delta,
      match_rule: "similar_amount",
      match_strength: "weak",
    });
    const detail = receiptDetail({ status: "imported", payment_method: null });
    const clients = fakeClients([detail], detail, [candidate]);

    await renderReceipts(clients, { locale: "pl" });
    await click(openDetailButton(0, "Szczegóły"));

    const drawer = dialog();
    const radio = linkRadio("candidate:0", drawer);
    expect(drawer.querySelector(".budget-receipt-suggested")?.textContent).toContain(note);
    expect(radio.closest("label")?.textContent).toContain(note);
    expect(radio.checked).toBe(false);
    expect(button("Zatwierdź dokument", drawer).disabled).toBe(true);
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();

    await click(radio);
    await click(button("Zatwierdź dokument", drawer));
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledOnce();
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledWith(expect.objectContaining({
      link: {
        account_id: candidate.account_id,
        entry_reference: candidate.entry_reference,
        candidate_token: candidate.candidate_token,
      },
    }));
  });

  it("preselects the bank candidate and confirms a partially read receipt on one click", async () => {
    const detail = receiptDetail({
      status: "draft",
      total_amount: "67.01",
      math_delta: "-7.01",
      lines: ["10.00", "20.00", "30.00"].map<ReceiptDetail["lines"][number]>((amount, index) => ({
        line_no: index + 1,
        line_kind: "item",
        raw_name: `Synthetic item ${String(index + 1)}`,
        raw_name_key: `synthetic item ${String(index + 1)}`,
        ptu_code: null,
        quantity: "1",
        raw_unit: null,
        unit_price_raw: null,
        gross_line_total: amount,
        discount_amount: "0",
        net_line_total: amount,
      })),
    });
    const candidate = receiptCandidate({ amount: "67.01", match_strength: "nip" });
    const clients = fakeClients([detail], detail, [candidate]);

    await renderReceipts(clients, { locale: "pl" });
    await click(openDetailButton(0, "Szczegóły"));
    const drawer = dialog();

    expect(clients.rApi.receiptDetail).toHaveBeenCalledWith(detail.receipt_id);
    expect(drawer.textContent).toContain("Sugerowane dopasowanie");
    expect(linkRadio("candidate:0", drawer).checked).toBe(true);
    expect(drawer.textContent).toContain("Pozycje odczytane częściowo — różnica 7,01 zł jako pozostałe.");
    expect(drawer.textContent).not.toContain("Suma pozycji musi być równa kwocie całkowitej.");
    const confirm = button("Zatwierdź dokument", drawer);
    expect(confirm.disabled).toBe(false);
    await click(confirm);

    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(1);
    const request = vi.mocked(clients.rApi.confirmReceipt).mock.calls[0]?.[0];
    expect(request).toMatchObject({
      total_amount: "67.01",
      link: {
        account_id: candidate.account_id,
        entry_reference: candidate.entry_reference,
        candidate_token: candidate.candidate_token,
      },
    });
    expect(request?.lines?.map((line) => line.net_line_total)).toEqual(["10", "20", "30", "7.01"]);
  });

  it("never confirms or links on implicit Enter or form submit with a preselected candidate", async () => {
    const candNip = receiptCandidate({
      entry_reference: "1".repeat(64),
      candidate_token: "tok-enter-nip",
      match_strength: "nip",
    });
    const clients = fakeClients(
      [receiptSummary({ receipt_id: "rec-enter", status: "imported" })],
      receiptDetail({ receipt_id: "rec-enter", status: "imported", linked: false }),
      [candNip],
    );

    await renderReceipts(clients);
    await click(openDetailButton(0));
    const d = dialog();
    expect(linkRadio("candidate:0", d).checked).toBe(true);
    const shopInput = inputByName("raw_shop_name", d);
    const form = d.querySelector<HTMLFormElement>("form.budget-receipt-confirm");
    await act(async () => {
      shopInput.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
      form?.requestSubmit();
      await Promise.resolve();
    });
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();

    await click(button("Confirm receipt", d));
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(1);
    expect(clients.rApi.confirmReceipt).toHaveBeenLastCalledWith(expect.objectContaining({
      receipt_id: "rec-enter",
      link: { account_id: "local-a", entry_reference: "1".repeat(64), candidate_token: "tok-enter-nip" },
    }));
  });

  it("keeps Odłącz across background refreshes in the same open session, resets fresh on reopen, and clears preselection if candidates change", async () => {
    const candNipA = receiptCandidate({
      entry_reference: "a".repeat(64),
      candidate_token: "tok-a",
      match_strength: "nip",
    });
    const candNipB = receiptCandidate({
      entry_reference: "b".repeat(64),
      candidate_token: "tok-b",
      match_strength: "nip",
    });
    const rows = [
      receiptSummary({ receipt_id: "rec-stay-unlink", status: "imported" }),
      receiptSummary({ receipt_id: "rec-cand-shift", status: "imported" }),
    ];
    const clients = fakeClients(rows);
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => {
      if (id === "rec-stay-unlink") {
        return ok({ receipt: receiptDetail({ receipt_id: id, status: "imported", linked: false }), candidates: [candNipA] });
      }
      return ok({ receipt: receiptDetail({ receipt_id: id, status: "imported", linked: false }), candidates: [candNipA] });
    });

    await renderReceipts(clients, { locale: "pl", revision: 1 });
    await click(openDetailButton(0, "Szczegóły"));
    expect(linkRadio("candidate:0", dialog()).checked).toBe(true);
    await click(button("Odłącz / bez powiązania", dialog()));
    expect(linkRadio("unlink", dialog()).checked).toBe(true);

    // Background refresh in the same open session returns the exact same strong candidate -> unlink stays selected, banner gone.
    await renderReceipts(clients, { locale: "pl", revision: 2 });
    expect(linkRadio("unlink", dialog()).checked).toBe(true);
    expect(dialog().querySelector(".budget-receipt-suggested")).toBeNull();

    // INV-B: Close (discarding Unlink edit) and re-open same receipt -> builds a fresh draft from server detail.
    await click(button("Zamknij", dialog()));
    await click(button("Odrzuć", dialog()));
    await click(openDetailButton(0, "Szczegóły"));
    expect(linkRadio("candidate:0", dialog()).checked).toBe(true);
    expect(linkRadio("unlink", dialog()).checked).toBe(false);
    expect(dialog().querySelector(".budget-receipt-suggested")).not.toBeNull();
    await click(button("Zamknij", dialog()));

    // Untouched receipt where background refresh changes candidate set -> preselection must not re-apply to candNipB.
    await renderReceipts(clients, { locale: "en", revision: 3 });
    await click(openDetailButton(1));
    expect(linkRadio("candidate:0", dialog()).checked).toBe(true);
    vi.mocked(clients.rApi.receiptDetail).mockImplementation(() =>
      ok({ receipt: receiptDetail({ receipt_id: "rec-cand-shift", status: "imported", linked: false }), candidates: [candNipB] }));
    await renderReceipts(clients, { locale: "en", revision: 4 });
    expect(dialog().querySelector(".budget-receipt-suggested")).toBeNull();
    expect(linkRadio("candidate:0", dialog()).checked).toBe(false);
    expect(linkRadio("unlink", dialog()).checked).toBe(false);
    expect(button("Confirm receipt", dialog()).disabled).toBe(true);
  });

  it("shows the dated NBP estimate and per-unit rate separately from the booked debit and requires selecting the FX candidate", async () => {
    const summary = receiptSummary({ receipt_id: "receipt-market-fx", total_amount: "10000", currency: "HUF", status: "imported" });
    const fx = receiptCandidate({
      amount: "117.30", currency: "PLN", match_strength: "medium", candidate_token: "fx-nbp-token",
      fx: {
        source: "nbp", receipt_amount: "10000", receipt_currency: "HUF", booked_amount: "117.30",
        booked_currency: "PLN", implied_rate: "0.01173", stated_rate: null, explicit_fee: null, conflicting: false,
        quote: {
          rate: "0.0115", unit_currency: "HUF", publication_date: "2026-11-13", table_number: "220/A/NBP/2026",
          estimated_amount: "115", difference: "2.30",
        },
      },
    });
    const clients = fakeClients([summary], receiptDetail(summary), [fx]);
    await renderReceipts(clients, { locale: "pl" });
    await click(openDetailButton(0, "Szczegóły"));
    const d = dialog();
    expect(d.textContent).toContain("10 000,00 HUF");
    expect(d.textContent).toContain("≈ 115,00 PLN (kurs NBP z dnia 2026-11-13, tabela 220/A/NBP/2026) · 0,0115 PLN/HUF");
    expect(d.textContent).toContain("Zaksięgowano 117,30 PLN · kurs wynikowy 0,01173 PLN/HUF");
    expect(d.textContent).toContain("Różnica względem szacunku 2,30 PLN");
    expect(linkRadio("candidate:0", d).checked).toBe(false);
    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();

    await click(linkRadio("candidate:0", d));
    await click(button("Zatwierdź dokument", d));
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledWith(expect.objectContaining({
      receipt_id: summary.receipt_id, total_amount: "10000", currency: "HUF",
      link: { account_id: fx.account_id, entry_reference: fx.entry_reference, candidate_token: fx.candidate_token },
    }));
  });

  it("shows conflicting FX evidence but disables selecting it", async () => {
    const summary = receiptSummary({ receipt_id: "receipt-conflicting-fx", currency: "EUR", status: "imported" });
    const fx = receiptCandidate({
      amount: "172.55", currency: "PLN", match_strength: "ambiguous",
      fx: {
        source: "bank_original", receipt_amount: "42.5", receipt_currency: "EUR", booked_amount: "172.55",
        booked_currency: "PLN", implied_rate: "4.06", quote: null, conflicting: true,
        stated_rate: { source: "bank_original", rate: "4.0600", unit_currency: "EUR", counter_currency: "PLN" },
        explicit_fee: { amount: "1.25", currency: "PLN" },
      },
    });
    await renderReceipts(fakeClients([summary], receiptDetail(summary), [fx]), { locale: "en" });
    await click(openDetailButton(0));
    const d = dialog();
    expect(d.textContent).toContain("Conflicting conversion evidence");
    expect(d.textContent).toContain("Stated rate (Bank’s original amount) 4.0600 PLN/EUR");
    expect(d.textContent).toContain("fee 1.25 PLN");
    expect(linkRadio("candidate:0", d).disabled).toBe(true);
  });

  it("confirms a zero-line Gmail invoice with a preselected strong candidate on single click", async () => {
    const candNip = receiptCandidate({
      entry_reference: "5".repeat(64),
      candidate_token: "tok-zero-inv",
      match_strength: "nip",
    });
    const invSummary = receiptSummary({
      receipt_id: "rec-zero-inv",
      status: "imported",
      source_kind: "attachment",
      document_kind: "invoice",
      invoice_number: "FV/2026/05",
      total_amount: "88.00",
      payment_method: null,
      math_delta: null,
    });
    const invDetail = receiptDetail({
      receipt_id: "rec-zero-inv",
      status: "imported",
      source_kind: "attachment",
      document_kind: "invoice",
      invoice_number: "FV/2026/05",
      total_amount: "88.00",
      payment_method: null,
      math_delta: null,
      lines: [],
      linked: false,
    });
    const clients = fakeClients([invSummary], invDetail, [candNip]);
    await renderReceipts(clients);
    await click(openDetailButton(0));
    const d = dialog();
    expect(d.textContent).not.toContain("Line math discrepancy");
    expect(d.querySelector(".budget-receipt-suggested")).not.toBeNull();
    expect(linkRadio("candidate:0", d).checked).toBe(true);
    expect(button("Confirm receipt", d).disabled).toBe(false);
    await click(button("Confirm receipt", d));
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledWith(expect.objectContaining({
      receipt_id: "rec-zero-inv",
      link: { account_id: "local-a", entry_reference: "5".repeat(64), candidate_token: "tok-zero-inv" },
      lines: [expect.objectContaining({ line_kind: "other", raw_name: "FV/2026/05", net_line_total: "88" }) as unknown],
    }));
  });

  it("shows suggested banner exact server distance date with optional booking note instead of booking_date", async () => {
    const candDiff = receiptCandidate({
      entry_reference: "7".repeat(64),
      candidate_token: "tok-date-diff",
      transaction_date: "2026-11-12",
      booking_date: "2026-11-14",
      value_date: "2026-11-14",
      date_distance: 0,
      match_strength: "nip",
    });
    const candValueDate = receiptCandidate({
      entry_reference: "6".repeat(64),
      candidate_token: "tok-val-date",
      transaction_date: null,
      booking_date: "2026-11-16",
      value_date: "2026-11-14",
      date_distance: 0,
      match_strength: "nip",
    });
    const candSame = receiptCandidate({
      entry_reference: "8".repeat(64),
      candidate_token: "tok-date-same",
      transaction_date: "2026-11-14",
      booking_date: "2026-11-14",
      date_distance: 0,
      match_strength: "nip",
    });
    const candNullTx = receiptCandidate({
      entry_reference: "9".repeat(64),
      candidate_token: "tok-date-null",
      transaction_date: null,
      booking_date: "2026-11-14",
      date_distance: 0,
      match_strength: "nip",
    });
    const rows = [
      receiptSummary({ receipt_id: "rec-diff", receipt_date: "2026-11-12", status: "imported" }),
      receiptSummary({ receipt_id: "rec-same", status: "imported" }),
      receiptSummary({ receipt_id: "rec-null", status: "imported" }),
      receiptSummary({ receipt_id: "rec-val", receipt_date: "2026-11-14", status: "imported" }),
    ];
    const clients = fakeClients(rows);
    vi.mocked(clients.rApi.receiptDetail)
      .mockImplementationOnce(() => ok({ receipt: receiptDetail({ receipt_id: "rec-diff", receipt_date: "2026-11-12", status: "imported", linked: false }), candidates: [candDiff] }))
      .mockImplementationOnce(() => ok({ receipt: receiptDetail({ receipt_id: "rec-val", receipt_date: "2026-11-14", status: "imported", linked: false }), candidates: [candValueDate] }))
      .mockImplementationOnce(() => ok({ receipt: receiptDetail({ receipt_id: "rec-diff", receipt_date: "2026-11-12", status: "imported", linked: false }), candidates: [candDiff] }))
      .mockImplementationOnce(() => ok({ receipt: receiptDetail({ receipt_id: "rec-same", status: "imported", linked: false }), candidates: [candSame] }))
      .mockImplementationOnce(() => ok({ receipt: receiptDetail({ receipt_id: "rec-null", status: "imported", linked: false }), candidates: [candNullTx] }))
      .mockImplementationOnce(() => ok({ receipt: receiptDetail({ receipt_id: "rec-val", receipt_date: "2026-11-14", status: "imported", linked: false }), candidates: [candValueDate] }));

    await renderReceipts(clients, { locale: "pl" });
    await click(openDetailButton(0, "Szczegóły"));
    const bannerPlDiff = dialog().querySelector<HTMLElement>(".budget-receipt-suggested");
    expect(bannerPlDiff?.textContent).toContain("2026-11-12 (księgowanie 14.11)");
    await click(button("Zamknij", dialog()));

    await click(openDetailButton(3, "Szczegóły"));
    const bannerPlVal = dialog().querySelector<HTMLElement>(".budget-receipt-suggested");
    expect(bannerPlVal?.textContent).toContain("2026-11-14 (księgowanie 16.11)");
    expect(bannerPlVal?.textContent).toContain("Ten sam dzień");
    await click(button("Zamknij", dialog()));

    await renderReceipts(clients, { locale: "en" });
    await click(openDetailButton(0));
    const bannerEnDiff = dialog().querySelector<HTMLElement>(".budget-receipt-suggested");
    expect(bannerEnDiff?.textContent).toContain("2026-11-12 (booked 14.11)");
    await click(button("Close", dialog()));

    await click(openDetailButton(1));
    const bannerSame = dialog().querySelector<HTMLElement>(".budget-receipt-suggested");
    expect(bannerSame?.textContent).toContain("2026-11-14");
    expect(bannerSame?.textContent).not.toContain("(booked");
    await click(button("Close", dialog()));

    await click(openDetailButton(2));
    const bannerNullTx = dialog().querySelector<HTMLElement>(".budget-receipt-suggested");
    expect(bannerNullTx?.textContent).toContain("2026-11-14");
    expect(bannerNullTx?.textContent).not.toContain("(booked");
    await click(button("Close", dialog()));

    await click(openDetailButton(3));
    const bannerEnVal = dialog().querySelector<HTMLElement>(".budget-receipt-suggested");
    expect(bannerEnVal?.textContent).toContain("2026-11-14 (booked 16.11)");
    expect(bannerEnVal?.textContent).toContain("Same day");
  });

  it("synchronously clears preselection before rendering swapped candidates and blocks stale Confirm click with Lista dopasowań się zmieniła", async () => {
    const candStrong = receiptCandidate({
      entry_reference: "1".repeat(64),
      candidate_token: "tok-strong",
      amount: "42.50",
      match_strength: "nip",
    });
    const candWeak = receiptCandidate({
      entry_reference: "2".repeat(64),
      candidate_token: "tok-weak",
      amount: "99.00",
      match_strength: "generic",
    });
    const detail = receiptDetail({ receipt_id: "rec-race", status: "imported", linked: false });
    const refreshDeferred = deferred<ReceiptDetailResult>();
    const clients = fakeClients([receiptSummary({ receipt_id: "rec-race", status: "imported" })]);
    let calls = 0;
    vi.mocked(clients.rApi.receiptDetail).mockImplementation(() => {
      calls += 1;
      if (calls === 1) return ok({ receipt: detail, candidates: [candStrong] });
      return refreshDeferred.promise;
    });

    await renderReceipts(clients, { locale: "pl", revision: 1 });
    await click(openDetailButton(0, "Szczegóły"));
    const confirmBtn = button("Zatwierdź dokument", dialog());
    expect(linkRadio("candidate:0", dialog()).checked).toBe(true);
    expect(confirmBtn.disabled).toBe(false);

    // Start refresh; verify Confirm never sees enabled state alongside replacement candWeak DOM,
    // and clicking Confirm in the microtask gap after detail resolves fails closed with the Polish message.
    const observedWeakWithEnabledConfirm: boolean[] = [];
    const observer = new MutationObserver(() => {
      if (dialog().textContent.includes("99,00")) {
        const btn = dialog().querySelector<HTMLButtonElement>("form.budget-receipt-confirm button.budget-primary");
        observedWeakWithEnabledConfirm.push(btn !== null && !btn.disabled);
      }
    });
    observer.observe(dialog(), { subtree: true, childList: true, attributes: true, characterData: true });

    await renderReceipts(clients, { locale: "pl", revision: 2 });
    await act(async () => {
      refreshDeferred.resolve({ ok: true, data: { receipt: detail, candidates: [candWeak] } });
      await Promise.resolve();
      // Click Confirm right after receiptDetail settled in memory before React renders candWeak.
      confirmBtn.click();
    });
    observer.disconnect();

    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
    expect(observedWeakWithEnabledConfirm.every((enabled) => !enabled)).toBe(true);
    expect(dialog().querySelector('[role="alert"]')?.textContent).toContain("Lista dopasowań się zmieniła");
    expect(linkRadio("candidate:0", dialog()).checked).toBe(false);
    expect(button("Zatwierdź dokument", dialog()).disabled).toBe(true);
    expect(dialog().querySelector(".budget-receipt-suggested")).toBeNull();
  });

  it("preserves preselection across reopen when only randomized candidate_token rotates and submits the fresh token", async () => {
    const entryRef = "a".repeat(64);
    const candFirst = receiptCandidate({
      entry_reference: entryRef,
      candidate_token: "tok-rand-1",
      match_strength: "nip",
    });
    const candReopen = receiptCandidate({
      entry_reference: entryRef,
      candidate_token: "tok-rand-2",
      match_strength: "nip",
    });
    const detail = receiptDetail({ receipt_id: "rec-reopen", status: "imported", linked: false });
    const clients = fakeClients([receiptSummary({ receipt_id: "rec-reopen", status: "imported" })]);
    vi.mocked(clients.rApi.receiptDetail)
      .mockImplementationOnce(() => ok({ receipt: detail, candidates: [candFirst] }))
      .mockImplementationOnce(() => ok({ receipt: detail, candidates: [candReopen] }));

    await renderReceipts(clients, { locale: "en", revision: 1 });
    await click(openDetailButton(0));
    expect(dialog().querySelector(".budget-receipt-suggested")).not.toBeNull();
    expect(linkRadio("candidate:0", dialog()).checked).toBe(true);
    await click(button("Close", dialog()));

    // Reopening the unchanged receipt returns a newly randomized candidate_token ("tok-rand-2"),
    // yet preselection stays intact and Confirm submits the fresh token from CURRENT candidates.
    await click(openDetailButton(0));
    expect(dialog().querySelector(".budget-receipt-suggested")).not.toBeNull();
    expect(linkRadio("candidate:0", dialog()).checked).toBe(true);
    const confirmBtn = button("Confirm receipt", dialog());
    expect(confirmBtn.disabled).toBe(false);
    await click(confirmBtn);
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledWith(expect.objectContaining({
      receipt_id: "rec-reopen",
      link: { account_id: candReopen.account_id, entry_reference: entryRef, candidate_token: "tok-rand-2" },
    }));
  });

  it("submits reviewed_token for Keep on needs_review and fails closed with Dane z banku się zmieniły when bank evidence changes", async () => {
    const entryRef = "b".repeat(64);
    const candReviewed = receiptCandidate({
      entry_reference: entryRef,
      candidate_token: "tok-t1",
      amount: "42.50",
      match_strength: "nip",
    });
    const candRotatedOnly = receiptCandidate({
      entry_reference: entryRef,
      candidate_token: "tok-t2",
      amount: "42.50",
      match_strength: "nip",
    });
    const candEvidenceDrifted = receiptCandidate({
      entry_reference: entryRef,
      candidate_token: "tok-drifted",
      amount: "42.51",
      match_strength: "nip",
    });
    const detailSame = receiptDetail({
      receipt_id: "rec-keep-same",
      status: "needs_review",
      linked: true,
      linked_account_id: candReviewed.account_id,
      linked_entry_ref: entryRef,
      version: 2,
    });
    const detailDrifted = receiptDetail({
      receipt_id: "rec-keep-drift",
      status: "needs_review",
      linked: true,
      linked_account_id: candReviewed.account_id,
      linked_entry_ref: entryRef,
      version: 2,
    });

    const driftRefresh = deferred<ReceiptDetailResult>();
    const clients = fakeClients([
      receiptSummary({ receipt_id: "rec-keep-same", status: "needs_review", linked: true }),
      receiptSummary({ receipt_id: "rec-keep-drift", status: "needs_review", linked: true }),
    ]);
    let sameCalls = 0;
    let driftCalls = 0;
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => {
      if (id === "rec-keep-same") {
        sameCalls += 1;
        return ok({ receipt: detailSame, candidates: [sameCalls === 1 ? candReviewed : candRotatedOnly] });
      }
      driftCalls += 1;
      if (driftCalls === 1) return ok({ receipt: detailDrifted, candidates: [candReviewed] });
      return driftRefresh.promise;
    });

    await renderReceipts(clients, { locale: "pl", revision: 1 });

    // Part 1: Keep survives nonce-only refresh and submits the originally reviewed tok-t1 (never swaps in tok-t2).
    await click(openDetailButton(0, "Szczegóły"));
    await click(inputByName("auto_advance_on_confirm", dialog()));
    const keepRadioSame = linkRadio("keep", dialog());
    await click(keepRadioSame);
    expect(keepRadioSame.checked).toBe(true);
    await renderReceipts(clients, { locale: "pl", revision: 2 });
    await click(button("Zatwierdź dokument", dialog()));
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(1);
    expect(clients.rApi.confirmReceipt).toHaveBeenLastCalledWith(expect.objectContaining({
      receipt_id: "rec-keep-same",
      link: { account_id: candReviewed.account_id, entry_reference: entryRef, candidate_token: "tok-t1" },
    }));
    await click(button("Zamknij", dialog()));

    // Part 2: When bank evidence drifts (amount changes 42.50 -> 42.51), Confirm fails closed even in microtask gap.
    vi.mocked(clients.rApi.confirmReceipt).mockClear();
    await click(openDetailButton(1, "Szczegóły"));
    const keepRadioDrift = linkRadio("keep", dialog());
    await click(keepRadioDrift);
    const confirmDriftBtn = button("Zatwierdź dokument", dialog());
    expect(confirmDriftBtn.disabled).toBe(false);

    await renderReceipts(clients, { locale: "pl", revision: 3 });
    await act(async () => {
      driftRefresh.resolve({ ok: true, data: { receipt: detailDrifted, candidates: [candEvidenceDrifted] } });
      await Promise.resolve();
      confirmDriftBtn.click();
    });

    expect(clients.rApi.confirmReceipt).not.toHaveBeenCalled();
    expect(dialog().querySelector('[role="alert"]')?.textContent).toContain("Dane z banku się zmieniły — wybierz ponownie");
    expect(linkRadio("keep", dialog()).checked).toBe(false);
    expect(button("Zatwierdź dokument", dialog()).disabled).toBe(true);
  });

  it("shows ID preselection and the no-bank-data period note in receipt details", async () => {
    const p24Id = "id-p24-1";
    const nipId = "id-nip-1";
    const gapId = "id-gap-1";
    const idCand = receiptCandidate({
      account_id: "local-a",
      entry_reference: "e".repeat(64),
      match_strength: "id",
      merchant_token_hit: false,
      candidate_token: "tok-p24-unique",
    });
    const nipCand = receiptCandidate({
      account_id: "local-a",
      entry_reference: "f".repeat(64),
      match_strength: "nip",
      merchant_token_hit: true,
      candidate_token: "tok-nip-strong",
    });

    const rows: ReceiptSummary[] = [
      receiptSummary({
        receipt_id: p24Id,
        status: "imported",
        source_kind: "email",
        document_kind: "payment_confirmation",
        gateway: "Przelewy24",
        gateway_status: "paid",
        has_document: false,
        raw_shop_name: "Sklep P24",
        payment_method: "card",
      }),
      receiptSummary({
        receipt_id: nipId,
        status: "imported",
        source_kind: "email",
        document_kind: "invoice",
        raw_shop_name: "Sklep NIP",
        raw_nip: "7791011327",
        payment_method: null,
      }),
      receiptSummary({
        receipt_id: gapId,
        status: "imported",
        source_kind: "email",
        document_kind: "payment_confirmation",
        raw_shop_name: "Apple PreSep",
        receipt_date: "2026-08-01",
        payment_method: "card",
        card_last4: "2177",
      }),
    ];
    const clients = fakeClients(rows);
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((receiptId) => {
      if (receiptId === p24Id) {
        return ok({
          receipt: receiptDetail({ ...rows[0], card_last4: null, payment_evidence: [] }),
          candidates: [idCand],
          no_bank_data: false,
        });
      }
      if (receiptId === nipId) {
        return ok({
          receipt: receiptDetail({ ...rows[1], card_last4: null, lines: [], payment_evidence: [] }),
          candidates: [nipCand],
          no_bank_data: false,
        });
      }
      return ok({
        receipt: receiptDetail({ ...rows[2], payment_evidence: [] }),
        candidates: [],
        no_bank_data: true,
      });
    });

    await renderReceipts(clients, { locale: "pl" });

    // 1) Gateway P24 receipt with unique "id" candidate preselects it with ID badge.
    await click(openDetailButton(0, "Szczegóły"));
    const d0 = dialog();
    expect(d0.querySelector('[data-match-strength="id"]')?.textContent).toBe("Identyfikator");
    expect(linkRadio("candidate:0", d0).checked).toBe(true);
    expect(d0.textContent).not.toContain("Brak danych z banku za ten okres");
    await click(button("Zamknij", d0));

    // 2) Pre-Sep receipt with no_bank_data: true shows "Brak danych z banku za ten okres." instead of empty list.
    await click(openDetailButton(2, "Szczegóły"));
    const d2 = dialog();
    expect(d2.textContent).toContain("Brak danych z banku za ten okres.");
    await click(button("Zamknij", d2));
  });

  it("supports M:1 grouping from drawer button, neutral proposal Review group, 1:1 precedence, and bulk bar", async () => {
    const shop1 = receiptSummary({
      receipt_id: "g-1", status: "confirmed", source_kind: "local_ocr", raw_shop_name: "Grouped Shop A", total_amount: "20.00", version: 2,
    });
    const shop2 = receiptSummary({
      receipt_id: "g-2", status: "imported", source_kind: "email", document_kind: "invoice",
      raw_shop_name: "Grouped Shop B", total_amount: "30.00", version: 1,
    });
    const usdRow = receiptSummary({
      receipt_id: "g-usd", status: "confirmed", raw_shop_name: "Foreign Shop", total_amount: "10.00", currency: "USD", version: 1,
    });
    const groupTx = {
      account_id: "local-a",
      entry_reference: "b".repeat(64),
      amount: "50.00",
      currency: "PLN",
      credit_debit_indicator: "DBIT" as const,
      booking_date: "2026-11-15",
      value_date: "2026-11-15",
      transaction_date: "2026-11-14",
      merchant_token_hit: false,
      match_strength: "none" as const,
      date_distance: 0,
      evidence_fingerprint: "fp-internal-1",
      candidate_token: "tok-internal-1",
    };
    const proposal: ReceiptGroupCandidate = {
      ...groupTx,
      fee_amount: null,
      evidence_receipt_id: null,
      members_sum: "50.00",
      member_receipt_ids: ["g-1", "g-2"],
      member_receipts: [shop1, shop2],
      evidence: null,
    };

    const clients = fakeClients([shop1, shop2, usdRow]);
    let shop2State: ReceiptSummary = shop2;
    const baseConfirm = clients.rApi.confirmReceipt;
    clients.rApi.confirmReceipt = vi.fn<ReceiptsApi["confirmReceipt"]>((req) => {
      if (req.receipt_id === "g-2") {
        shop2State = { ...shop2, status: "confirmed", version: 2 };
      }
      return baseConfirm(req);
    });
    clients.rApi.receiptGroupCandidates = vi.fn<NonNullable<ReceiptsApi["receiptGroupCandidates"]>>(() => ok<ReceiptGroupCandidatesResult>({
      anchor_receipt_id: "g-1",
      transactions: [groupTx],
      proposals: [proposal],
      eligible_receipts: [shop1, shop2State],
      eligible_evidence: [],
      no_bank_data: false,
    }));
    clients.rApi.linkReceiptGroup = vi.fn<NonNullable<ReceiptsApi["linkReceiptGroup"]>>(() => ok<ReceiptGroupLinkResult>({
      ok: true,
      group: { group_id: "grp-new", group_version: 1, group_status: "confirmed", member_count: 2, evidence_receipt_id: null, fee_amount: null },
      members: [shop1, { ...shop2, status: "confirmed", version: 2 }],
      evidence: null,
      linked_account_id: "local-a",
      linked_entry_ref: "b".repeat(64),
    }));
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => {
      if (id === "g-2") {
        return ok<ReceiptDetailResult>({
          receipt: receiptDetail({ ...shop2, lines: [] }),
          candidates: [receiptCandidate({ match_strength: "id", amount: "30.00", candidate_token: "tok-strong-1to1" })],
          group_candidates: [proposal],
          no_bank_data: false,
        });
      }
      if (id === "g-1") {
        return ok<ReceiptDetailResult>({
          receipt: receiptDetail({ ...shop1 }),
          candidates: [],
          group_candidates: [proposal],
          no_bank_data: false,
        });
      }
      return ok<ReceiptDetailResult>({ receipt: receiptDetail({ ...usdRow }), candidates: [] });
    });

    await renderReceipts(clients);

    // 1) Strong 1:1 ID candidate takes precedence over neutral M:1 proposal banner, while manual Group button stays available.
    await click(openDetailButton(1));
    const dStrong = dialog();
    expect(dStrong.textContent).toContain("Suggested match");
    expect(dStrong.textContent).not.toContain("Combined charge match");
    expect(button("Group with other receipts", dStrong).disabled).toBe(false);
    await click(button("Close", dStrong));

    // 2) Receipt without strong 1:1 match surfaces neutral Combined charge match banner & Review group + Group with other receipts.
    await click(openDetailButton(0));
    const dGroup = dialog();
    expect(dGroup.textContent).toContain("Combined charge match: 2 receipts =");
    expect(dGroup.innerHTML).not.toContain("tok-internal-1");
    expect(dGroup.innerHTML).not.toContain("fp-internal-1");
    await click(button("Review group", dGroup));
    const modal = [...host.querySelectorAll<HTMLElement>('[role="dialog"]')].at(-1);
    if (modal === undefined) throw new Error("Expected group controller modal");
    expect(modal.textContent).toContain("Build receipt group");
    expect([...modal.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')].every((el) => !el.checked)).toBe(true);
    await click(button("Close", modal));
    await click(button("Close", dialog()));

    // 3) Bulk bar allows 2..8 same currency/kind including mixed confirmed + imported, and rejects mismatched currency.
    const chkUsd = inputByName("select_receipt_g-usd");
    const chk1 = inputByName("select_receipt_g-1");
    const chk2 = inputByName("select_receipt_g-2");
    expect(chk1.disabled).toBe(false);
    await click(chk1);
    await click(chkUsd);
    expect(button("Link selected to one transaction").disabled).toBe(true);
    await click(chkUsd);
    await click(chk2);
    expect(button("Link selected to one transaction").disabled).toBe(false);
    await click(button("Link selected to one transaction"));

    const bulkModal = dialog();
    const txOpt = bulkModal.querySelector<HTMLInputElement>('input[name="group_tx_choice"][value="0"]');
    if (txOpt === null) throw new Error("Expected transaction radio in bulk group modal");
    expect(txOpt.checked).toBe(false);
    await click(txOpt);
    const boxes = [...bulkModal.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')];
    for (const box of boxes) await click(box);
    await click(button("Confirm group link", bulkModal));

    expect(clients.rApi.confirmReceipt).toHaveBeenCalledWith(expect.objectContaining({
      receipt_id: "g-2",
      expected_version: 1,
      link: null,
    }));
    expect(clients.rApi.linkReceiptGroup).toHaveBeenCalledWith({
      link: { account_id: "local-a", entry_reference: "b".repeat(64), candidate_token: "tok-internal-1" },
      members: [
        { receipt_id: "g-1", expected_version: 2 },
        { receipt_id: "g-2", expected_version: 2 },
      ],
    });
    expect(host.textContent).toContain("Receipt group linked.");
  });

  it("handles CAS unlink for needs_review group recovery, dissolve_group delete, stale version conflict, and revoked access", async () => {
    const groupDetail = receiptGroupDetail();
    const groupedRow = groupDetail.members[0];
    if (groupedRow === undefined) throw new Error("Expected grouped member row");
    const recoveredRow: ReceiptDetail = receiptDetail({
      ...groupedRow,
      link_group: null,
      linked: false,
      linked_account_id: null,
      linked_entry_ref: null,
      status: "confirmed",
      version: groupedRow.version + 1,
    });

    const clients = fakeClients([groupedRow]);
    clients.rApi.fetchReceiptLinkGroupDetail = vi.fn<NonNullable<ReceiptsApi["fetchReceiptLinkGroupDetail"]>>(() => ok(groupDetail));
    clients.rApi.unlinkReceiptGroup = vi.fn<NonNullable<ReceiptsApi["unlinkReceiptGroup"]>>()
      .mockResolvedValueOnce({ ok: false, status: 409, error: "budget_receipt_conflict" })
      .mockResolvedValueOnce({
        ok: true,
        data: { ok: true, unlinked: true, group_id: groupDetail.group.group_id, members: [recoveredRow], evidence: null },
      });
    clients.rApi.receiptGroupCandidates = vi.fn<NonNullable<ReceiptsApi["receiptGroupCandidates"]>>(() => ok({
      anchor_receipt_id: groupedRow.receipt_id,
      transactions: [],
      proposals: [],
      eligible_receipts: [recoveredRow],
      eligible_evidence: [],
      no_bank_data: true,
    }));
    clients.rApi.linkReceiptGroup = vi.fn<NonNullable<ReceiptsApi["linkReceiptGroup"]>>();

    let currentReceipt = receiptDetail({ ...groupedRow, link_group: groupDetail.group, linked: true });
    vi.mocked(clients.rApi.receiptDetail).mockImplementation(() => ok({
      receipt: currentReceipt,
      candidates: [],
      group_candidates: [],
    }));

    const onAccessLoss = vi.fn((res: { ok: boolean; status?: number }) => !res.ok && res.status === 401);
    await renderReceipts(clients, { onAccessLoss });
    await click(openDetailButton(0));

    const d1 = dialog();
    expect(d1.textContent).toContain("Bank transaction details changed for this group.");
    // 409 conflict keeps error notice visible and refreshes detail cleanly.
    await click(button("Unlink group", d1));
    expect(clients.rApi.unlinkReceiptGroup).toHaveBeenCalledWith({
      group_id: groupDetail.group.group_id,
      expected_version: groupDetail.group.group_version,
    });
    expect(dialog().textContent).toContain("This document was modified elsewhere.");

    // Second unlink succeeds and transitions member back to confirmed unlinked recovery with "Group with other receipts".
    currentReceipt = recoveredRow;
    await click(button("Unlink group", dialog()));
    expect(host.textContent).toContain("Receipt group unlinked.");
    expect(button("Group with other receipts", dialog()).disabled).toBe(false);
    await click(button("Close", dialog()));

    // Dissolve group & delete sends dissolve_group: true + expected_group_version.
    currentReceipt = receiptDetail({ ...groupedRow, link_group: groupDetail.group, linked: true });
    await click(openDetailButton(0));
    await click(button("Unlink group & delete", dialog()));
    const confirmDlg = alertBox();
    await click(button("Unlink & delete", confirmDlg));
    expect(clients.rApi.deleteReceipt).toHaveBeenCalledWith({
      receipt_id: groupedRow.receipt_id,
      expected_version: groupedRow.version,
      dissolve_group: true,
      expected_group_version: groupDetail.group.group_version,
    });
    expect(host.textContent).toContain("Group unlinked and document deleted.");

    // Revoked access on unlink clears view via onAccessLoss barrier.
    vi.mocked(clients.rApi.unlinkReceiptGroup).mockResolvedValueOnce({
      ok: false, status: 401, error: "budget_unauthorized",
    });
    await click(openDetailButton(0));
    await click(button("Unlink group", dialog()));
    expect(onAccessLoss).toHaveBeenCalled();
    expect(host.querySelector('[role="dialog"]')).toBeNull();
  });

  it("auto-applies filter changes without a button, debounces search, applies on Enter, and ignores stale responses", async () => {
    const slowStatusResp = deferred<ReceiptListResult>();
    const fastStatusResp = deferred<ReceiptListResult>();
    const clients = fakeClients([receiptSummary({ receipt_id: "init-1", raw_shop_name: "Initial Store" })]);
    vi.mocked(clients.rApi.receiptsList).mockImplementation((req) => {
      if (req?.status === "imported") return slowStatusResp.promise;
      if (req?.status === "confirmed") return fastStatusResp.promise;
      return ok<ReceiptListResult>({
        receipts: [receiptSummary({ receipt_id: "init-1", raw_shop_name: "Initial Store" })],
        next_cursor: null,
      });
    });

    await renderReceipts(clients);
    expect([...host.querySelectorAll("button")].some((b) => b.textContent === "Apply filters")).toBe(false);
    expect(clients.rApi.receiptsList).toHaveBeenCalledTimes(1);

    // Immediate filter change triggers fetch without clicking any button, and stale response is ignored.
    await choose(selectByName("status"), "imported");
    expect(clients.rApi.receiptsList).toHaveBeenLastCalledWith({ limit: 50, status: "imported" });

    await choose(selectByName("status"), "confirmed");
    expect(clients.rApi.receiptsList).toHaveBeenLastCalledWith({ limit: 50, status: "confirmed" });
    expect(host.textContent).not.toContain("Confirmed receipts are hidden");

    await act(async () => {
      fastStatusResp.resolve({
        ok: true,
        data: {
          receipts: [receiptSummary({ receipt_id: "fast-1", status: "confirmed", raw_shop_name: "Latest Confirmed Store" })],
          next_cursor: null,
        },
      });
      await Promise.resolve();
    });
    await settle();
    expect(host.textContent).toContain("Latest Confirmed Store");

    await act(async () => {
      slowStatusResp.resolve({
        ok: true,
        data: {
          receipts: [receiptSummary({ receipt_id: "stale-1", status: "imported", raw_shop_name: "Stale Imported Store" })],
          next_cursor: null,
        },
      });
      await Promise.resolve();
    });
    await settle();
    expect(host.textContent).toContain("Latest Confirmed Store");
    expect(host.textContent).not.toContain("Stale Imported Store");

    // Search is debounced (~300 ms), and Enter applies immediately without a duplicate fetch.
    vi.useFakeTimers();
    try {
      const searchClients = fakeClients([receiptSummary({ receipt_id: "s0", raw_shop_name: "Base Store" })]);
      vi.mocked(searchClients.rApi.receiptsSearch).mockImplementation((req) => ok<ReceiptListResult>({
        receipts: [receiptSummary({ receipt_id: `res-${req.query}`, raw_shop_name: `Found ${req.query}`, status: "confirmed" })],
        next_cursor: null,
      }));
      const onAccessLoss = vi.fn(() => false);
      await act(async () => {
        root.render(
          <ReceiptsView
            receiptsApi={searchClients.rApi}
            actorKey="owner-debounce"
            accounts={accounts}
            connections={[connection]}
            locale="en"
            revision={0}
            onAccessLoss={onAccessLoss}
          />,
        );
        await Promise.resolve();
      });
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });

      await typeInto(inputByName("query"), "Bie");
      await act(async () => { await vi.advanceTimersByTimeAsync(150); });
      await typeInto(inputByName("query"), "Biedronka");
      await act(async () => { await vi.advanceTimersByTimeAsync(299); });
      expect(searchClients.rApi.receiptsSearch).not.toHaveBeenCalled();

      await act(async () => { await vi.advanceTimersByTimeAsync(1); });
      await act(async () => { await Promise.resolve(); });
      expect(searchClients.rApi.receiptsSearch).toHaveBeenCalledTimes(1);
      expect(searchClients.rApi.receiptsSearch).toHaveBeenLastCalledWith({ query: "Biedronka", limit: 50 });
      expect(host.textContent).toContain("Found Biedronka");

      await typeInto(inputByName("query"), "Lidl");
      expect(searchClients.rApi.receiptsSearch).toHaveBeenCalledTimes(1);
      await act(async () => {
        inputByName("query").dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
        await Promise.resolve();
      });
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      await act(async () => { await Promise.resolve(); });
      expect(searchClients.rApi.receiptsSearch).toHaveBeenCalledTimes(2);
      expect(searchClients.rApi.receiptsSearch).toHaveBeenLastCalledWith({ query: "Lidl", limit: 50 });
      expect(host.textContent).toContain("Found Lidl");

      await act(async () => { await vi.advanceTimersByTimeAsync(500); });
      expect(searchClients.rApi.receiptsSearch).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("quietly refreshes the loaded range after edit or delete, keeping loaded pages and scroll without full loading state", async () => {
    localStorage.setItem(STATUS_FILTER_KEY, "");
    const singleLine = receiptDetail().lines.slice(0, 1);
    let page1Rows: ReceiptSummary[] = [
      receiptSummary({ receipt_id: "p1-a", status: "needs_review", raw_shop_name: "Page One Shop A", total_amount: "12.50", version: 1 }),
      receiptSummary({ receipt_id: "p1-b", status: "confirmed", raw_shop_name: "Page One Shop B", total_amount: "12.50", version: 1 }),
    ];
    let page2Rows: ReceiptSummary[] = [
      receiptSummary({ receipt_id: "p2-a", status: "needs_review", raw_shop_name: "Page Two Shop A", total_amount: "12.50", version: 2 }),
      receiptSummary({ receipt_id: "p2-b", status: "needs_review", raw_shop_name: "Page Two Shop B", total_amount: "12.50", version: 1 }),
    ];

    const pendingRefreshPage1 = deferred<ReceiptListResult>();
    let holdNextPage1 = false;
    const clients = fakeClients(page1Rows);
    vi.mocked(clients.rApi.receiptsList).mockImplementation((req) => {
      if (req?.cursor === "cursor-2") {
        return ok<ReceiptListResult>({ receipts: page2Rows, next_cursor: "cursor-3" });
      }
      if (req?.cursor === "cursor-3") {
        return ok<ReceiptListResult>({ receipts: [], next_cursor: null });
      }
      if (holdNextPage1) {
        holdNextPage1 = false;
        return pendingRefreshPage1.promise;
      }
      return ok<ReceiptListResult>({ receipts: page1Rows, next_cursor: "cursor-2" });
    });
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => {
      const match = [...page1Rows, ...page2Rows].find((row) => row.receipt_id === id)
        ?? receiptSummary({ receipt_id: id, total_amount: "12.50" });
      return ok<ReceiptDetailResult>({ receipt: receiptDetail({ ...match, lines: singleLine }), candidates: [] });
    });
    vi.mocked(clients.rApi.confirmReceipt).mockImplementation((req) => {
      const target = [...page1Rows, ...page2Rows].find((row) => row.receipt_id === req.receipt_id);
      const updated = receiptDetail({
        ...(target ?? receiptSummary({ receipt_id: req.receipt_id })),
        status: "confirmed",
        ...(req.raw_shop_name === undefined ? {} : { raw_shop_name: req.raw_shop_name }),
        total_amount: req.total_amount,
        version: req.expected_version + 1,
        lines: singleLine,
      });
      page1Rows = page1Rows.map((row) => (row.receipt_id === updated.receipt_id ? updated : row));
      page2Rows = page2Rows.map((row) => (row.receipt_id === updated.receipt_id ? updated : row));
      return ok({ ok: true, receipt: updated });
    });
    vi.mocked(clients.rApi.deleteReceipt).mockImplementation((req) => {
      page1Rows = page1Rows.filter((row) => row.receipt_id !== req.receipt_id);
      page2Rows = page2Rows.filter((row) => row.receipt_id !== req.receipt_id);
      return ok({ ok: true, deleted: true });
    });

    let simulatedScrollY = 400;
    let p2aDocTop = 580;
    const origScrollY = Object.getOwnPropertyDescriptor(window, "scrollY");
    Object.defineProperty(window, "scrollY", {
      configurable: true,
      get: () => simulatedScrollY,
    });
    const scrollToSpy = vi.spyOn(window, "scrollTo").mockImplementation((...args: unknown[]) => {
      if (typeof args[1] === "number") simulatedScrollY = args[1];
    });

    try {
      await renderReceipts(clients);
      await click(button("Load more"));
      expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(4);
      const listElementBefore = host.querySelector("ul.budget-entry-list");
      const p2aEl = host.querySelector<HTMLElement>('li[data-receipt-id="p2-a"]');
      if (p2aEl === null) throw new Error("expected p2-a row");
      vi.spyOn(p2aEl, "getBoundingClientRect").mockImplementation(() => {
        const top = p2aDocTop - simulatedScrollY;
        return {
          top,
          bottom: top + 40,
          left: 0,
          right: 200,
          width: 200,
          height: 40,
          x: 0,
          y: top,
          toJSON: () => ({}),
        };
      });

      // Edit & confirm a page-2 receipt -> quiet refresh keeps list mounted, shows subtle Refreshing…,
      // refetches all loaded pages sequentially, and uses anchor-based scroll restore (keeping p2-a's
      // viewport top constant at 180 without overcorrecting when both docTop and window.scrollY shift).
      await click(openDetailById("p2-a"));
      const drawer = dialog();
      await click(inputByName("auto_advance_on_confirm", drawer));
      await typeInto(inputByName("raw_shop_name", drawer), "Page Two Shop A Edited");
      holdNextPage1 = true;

      await act(async () => {
        button("Confirm receipt", drawer).click();
        await Promise.resolve();
      });
      await settle();

      expect(host.querySelector("ul.budget-entry-list")).toBe(listElementBefore);
      expect(host.textContent).toContain("Refreshing…");
      expect(host.textContent).not.toContain("Loading documents…");

      // Simulate row above shrinking by 60px (docTop 580 -> 520) AND scroll drifting to 100.
      // Live top is 420 (delta = +240 from saved anchorTop 180); target scrollY must be 100 + 240 = 340 (not 400 + 240 = 640).
      p2aDocTop = 520;
      simulatedScrollY = 100;
      await act(async () => {
        pendingRefreshPage1.resolve({ ok: true, data: { receipts: page1Rows, next_cursor: "cursor-2" } });
        await Promise.resolve();
      });
      await settle();

      expect(host.querySelector("ul.budget-entry-list")).toBe(listElementBefore);
      expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(4);
      expect(host.textContent).toContain("Page One Shop A");
      expect(host.textContent).toContain("Page Two Shop A Edited");
      expect(host.textContent).toContain("Page Two Shop B");
      expect(button("Load more").disabled).toBe(false);
      expect(scrollToSpy).toHaveBeenCalledWith(0, 340);
      expect(simulatedScrollY).toBe(340);
      expect(p2aEl.getBoundingClientRect().top).toBe(180);

      // Delete another page-2 receipt -> anchor row p2-b disappears, so fallback restores absolute scrollY (340).
      await click(button("Close", dialog()));
      await click(openDetailById("p2-b"));
      const pendingDeleteRefresh = deferred<ReceiptListResult>();
      vi.mocked(clients.rApi.receiptsList).mockImplementationOnce(() => pendingDeleteRefresh.promise);
      await click(button("Delete document", dialog()));
      await act(async () => {
        button("Confirm deletion", dialog()).click();
        await Promise.resolve();
      });
      await settle();
      simulatedScrollY = 0;
      await act(async () => {
        pendingDeleteRefresh.resolve({ ok: true, data: { receipts: page1Rows, next_cursor: "cursor-2" } });
        await Promise.resolve();
      });
      await settle();

      expect(host.querySelector("ul.budget-entry-list")).toBe(listElementBefore);
      expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(3);
      expect(host.textContent).toContain("Page One Shop A");
      expect(host.textContent).toContain("Page Two Shop A Edited");
      expect(host.textContent).not.toContain("Page Two Shop B");
      expect(simulatedScrollY).toBe(340);
    } finally {
      if (origScrollY !== undefined) {
        Object.defineProperty(window, "scrollY", origScrollY);
      } else {
        Object.defineProperty(window, "scrollY", { configurable: true, value: 0 });
      }
    }
  });

  it("ignores stale list/search/refresh generations and coalesces concurrent refreshes via dirty flag", async () => {
    localStorage.setItem(STATUS_FILTER_KEY, "");
    const singleLine = receiptDetail().lines.slice(0, 1);
    const d1 = receiptSummary({ receipt_id: "d1", status: "needs_review", raw_shop_name: "Lidl First", total_amount: "12.50", version: 1 });
    const d2 = receiptSummary({ receipt_id: "d2", status: "needs_review", raw_shop_name: "Lidl Second", total_amount: "12.50", version: 1 });
    const d2Edited = { ...d2, status: "confirmed" as const, raw_shop_name: "Lidl Fresh", version: 2 };

    const staleSearchResp = deferred<ReceiptListResult>();
    const staleRefreshResp = deferred<ReceiptListResult>();
    let searchCalls = 0;
    const clients = fakeClients([d1, d2]);
    vi.mocked(clients.rApi.receiptsSearch).mockImplementation(() => {
      searchCalls += 1;
      if (searchCalls === 1) return staleSearchResp.promise;
      if (searchCalls === 2) return staleRefreshResp.promise;
      return ok<ReceiptListResult>({ receipts: [d2Edited], next_cursor: null });
    });
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => {
      const match = id === "d1" ? d1 : d2;
      return ok<ReceiptDetailResult>({ receipt: receiptDetail({ ...match, lines: singleLine }), candidates: [] });
    });
    vi.mocked(clients.rApi.confirmReceipt).mockImplementation(() => ok({
      ok: true,
      receipt: receiptDetail({ ...d2Edited, lines: singleLine }),
    }));

    await renderReceipts(clients);

    await typeInto(inputByName("query"), "Lidl");
    await submit(host.querySelector(".budget-range"));
    expect(searchCalls).toBe(1);

    await act(async () => {
      staleSearchResp.resolve({ ok: true, data: { receipts: [d1, d2], next_cursor: null } });
      await Promise.resolve();
    });
    await settle();
    expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(2);

    // Delete d1 -> starts quiet refetch #1 (staleRefreshResp, pending).
    await click(openDetailById("d1"));
    await click(button("Delete document", dialog()));
    await click(button("Confirm deletion", dialog()));
    expect(searchCalls).toBe(2);

    // While quiet refetch #1 is pending, edit & confirm d2 -> marks dirty instead of firing an overlapping request.
    await click(openDetailById("d2"));
    await click(inputByName("auto_advance_on_confirm", dialog()));
    await typeInto(inputByName("raw_shop_name", dialog()), "Lidl Fresh");
    await act(async () => {
      button("Confirm receipt", dialog()).click();
      await Promise.resolve();
    });
    await settle();
    expect(searchCalls).toBe(2);

    // Older refresh resolves with stale [d1, d2] -> discarded because dirty; runs exactly one follow-up refresh returning [d2Edited].
    await act(async () => {
      staleRefreshResp.resolve({ ok: true, data: { receipts: [d1, d2], next_cursor: null } });
      await Promise.resolve();
    });
    await settle();
    expect(searchCalls).toBe(3);
    expect(host.querySelector('[data-receipt-id="d1"]')).toBeNull();
    expect(host.textContent).toContain("Lidl Fresh");
    expect(host.textContent).not.toContain("Lidl Second");
  });

  it("navigates Previous and Next by ID, auto-loads the next page at the end, and advances to same index or closes when current ID disappears", async () => {
    const r1 = receiptSummary({ receipt_id: "nav-1", status: "imported", raw_shop_name: "First Receipt", version: 1 });
    const r2 = receiptSummary({ receipt_id: "nav-2", status: "imported", raw_shop_name: "Second Receipt", version: 1 });
    const r3 = receiptSummary({ receipt_id: "nav-3", status: "imported", raw_shop_name: "Third Page-2 Receipt", version: 1 });

    let page1 = [r1, r2];
    let page2 = [r3];
    const clients = fakeClients(page1);
    vi.mocked(clients.rApi.receiptsList).mockImplementation((req) => {
      const filterImported = req?.status === "imported";
      const p1 = filterImported ? page1.filter((row) => row.status === "imported") : page1;
      const p2 = filterImported ? page2.filter((row) => row.status === "imported") : page2;
      if (req?.cursor === "nav-cursor-2") {
        return ok<ReceiptListResult>({ receipts: p2, next_cursor: null });
      }
      return ok<ReceiptListResult>({ receipts: p1, next_cursor: p2.length > 0 ? "nav-cursor-2" : null });
    });
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => {
      const match = [...page1, ...page2].find((row) => row.receipt_id === id) ?? r1;
      return ok<ReceiptDetailResult>({ receipt: receiptDetail(match), candidates: [] });
    });
    vi.mocked(clients.rApi.confirmReceipt).mockImplementation((req) => {
      const all = [...page1, ...page2];
      const match = all.find((row) => row.receipt_id === req.receipt_id) ?? r1;
      const updated = receiptDetail({ ...match, status: "confirmed", version: req.expected_version + 1 });
      page1 = page1.map((row) => (row.receipt_id === req.receipt_id ? updated : row));
      page2 = page2.map((row) => (row.receipt_id === req.receipt_id ? updated : row));
      return ok({ ok: true, receipt: updated });
    });

    await renderReceipts(clients);
    await click(openDetailById("nav-1"));
    expect(dialog().textContent).toContain("First Receipt");
    expect(button("Previous", dialog()).disabled).toBe(true);
    expect(button("Next", dialog()).disabled).toBe(false);

    await click(button("Next", dialog()));
    expect(dialog().textContent).toContain("Second Receipt");
    expect(button("Previous", dialog()).disabled).toBe(false);
    expect(button("Next", dialog()).disabled).toBe(false);

    await click(button("Previous", dialog()));
    expect(dialog().textContent).toContain("First Receipt");

    await click(button("Next", dialog()));
    expect(dialog().textContent).toContain("Second Receipt");

    // Reaching the end of page 1 with next_cursor present auto-loads page 2 and navigates to r3.
    await click(button("Next", dialog()));
    expect(clients.rApi.receiptsList).toHaveBeenLastCalledWith({
      limit: 50,
      statuses: NEEDS_ACTION_STATUSES,
      cursor: "nav-cursor-2",
    });
    expect(dialog().textContent).toContain("Third Page-2 Receipt");
    expect(button("Next", dialog()).disabled).toBe(true);
    expect(button("Previous", dialog()).disabled).toBe(false);
    expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(3);
    await click(button("Close", dialog()));

    // Under "Imported" filter with auto-advance OFF, confirming the middle row removes it on refresh
    // and selects the row now at the same index (nav-3); confirming the tail falls back to nav-1; confirming the last closes.
    await choose(selectByName("status"), "imported");
    await settle();
    await click(button("Load more"));
    expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(3);

    await click(openDetailById("nav-2"));
    await click(inputByName("auto_advance_on_confirm", dialog()));
    await click(button("Confirm receipt", dialog()));
    expect(host.querySelector('[data-receipt-id="nav-2"]')).toBeNull();
    expect(dialog().textContent).toContain("Third Page-2 Receipt");
    expect(button("Previous", dialog()).disabled).toBe(false);
    expect(button("Next", dialog()).disabled).toBe(true);

    await click(button("Confirm receipt", dialog()));
    expect(dialog().textContent).toContain("First Receipt");
    expect(button("Previous", dialog()).disabled).toBe(true);
    expect(button("Next", dialog()).disabled).toBe(true);

    await click(button("Confirm receipt", dialog()));
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(0);
  });

  it("quietly removes a confirmed row under Needs action, advances the drawer, and preserves the scroll anchor", async () => {
    const earlier = receiptSummary({ receipt_id: "action-earlier", status: "draft", raw_shop_name: "Synthetic Earlier" });
    const current = receiptSummary({ receipt_id: "action-current", status: "imported", raw_shop_name: "Synthetic Current" });
    const next = receiptSummary({ receipt_id: "action-next", status: "needs_review", raw_shop_name: "Synthetic Next" });
    const rows = [earlier, current, next];
    const clients = fakeClients(rows);
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => ok({
      receipt: receiptDetail(rows.find((row) => row.receipt_id === id)),
      candidates: [],
    }));
    vi.mocked(clients.rApi.confirmReceipt).mockImplementation(() => ok({
      ok: true,
      receipt: receiptDetail({ ...current, status: "confirmed", version: current.version + 1 }),
    }));
    const refresh = deferred<ReceiptListResult>();
    let simulatedScrollY = 400;
    let nextDocTop = 580;
    const originalScrollY = Object.getOwnPropertyDescriptor(window, "scrollY");
    Object.defineProperty(window, "scrollY", { configurable: true, get: () => simulatedScrollY });
    const scrollTo = vi.spyOn(window, "scrollTo").mockImplementation((...args: unknown[]) => {
      if (typeof args[1] === "number") simulatedScrollY = args[1];
    });

    try {
      await renderReceipts(clients, { locale: "pl" });
      const list = host.querySelector("ul.budget-entry-list");
      const rowPositions = [
        [earlier.receipt_id, () => 300],
        [current.receipt_id, () => 520],
        [next.receipt_id, () => nextDocTop],
      ] as const;
      for (const [id, docTop] of rowPositions) {
        const row = openDetailById(id, "Szczegóły").closest("li");
        if (row === null) throw new Error(`expected receipt row ${id}`);
        vi.spyOn(row, "getBoundingClientRect").mockImplementation(
          () => new DOMRect(0, docTop() - simulatedScrollY, 200, 40),
        );
      }
      const nextRow = openDetailById(next.receipt_id, "Szczegóły").closest("li");
      await click(openDetailById(current.receipt_id, "Szczegóły"));
      expect(inputByName("auto_advance_on_confirm", dialog()).checked).toBe(true);

      vi.mocked(clients.rApi.receiptsList).mockImplementationOnce(() => refresh.promise);
      await click(button("Zatwierdź dokument", dialog()));
      expect(clients.rApi.confirmReceipt).toHaveBeenCalledWith(expect.objectContaining({ receipt_id: current.receipt_id }));
      expect(clients.rApi.receiptsList).toHaveBeenNthCalledWith(2, { limit: 50, statuses: NEEDS_ACTION_STATUSES });
      expect(host.querySelector("ul.budget-entry-list")).toBe(list);
      expect(host.querySelector('[data-receipt-id="action-current"]')).not.toBeNull();
      expect(dialog().textContent).toContain("Synthetic Current");

      nextDocTop = 520;
      simulatedScrollY = 100;
      await act(async () => {
        refresh.resolve({ ok: true, data: { receipts: [earlier, next], next_cursor: null } });
        await refresh.promise;
      });
      await settle();

      expect(host.querySelector("ul.budget-entry-list")).toBe(list);
      expect(host.querySelector('[data-receipt-id="action-current"]')).toBeNull();
      expect(dialog().textContent).toContain("Synthetic Next");
      expect(clients.rApi.receiptDetail).toHaveBeenLastCalledWith(next.receipt_id);
      expect(clients.rApi.receiptsList).toHaveBeenCalledTimes(2);
      expect(scrollTo.mock.calls).toEqual([[0, 340]]);
      expect(nextRow?.getBoundingClientRect().top).toBe(180);
    } finally {
      Object.defineProperty(window, "scrollY", originalScrollY ?? { configurable: true, value: 0 });
    }
  });

  it("auto-advances after refresh, persists the toggle, closes with All confirmed when none remain, and never loops on unchanged statuses", async () => {
    const storeMap = new Map<string, string>([[STATUS_FILTER_KEY, ""]]);
    vi.stubGlobal("localStorage", {
      getItem: (key: string) => storeMap.get(key) ?? null,
      setItem: (key: string, value: string) => { storeMap.set(key, value); },
      removeItem: (key: string) => { storeMap.delete(key); },
    });

    const r1 = receiptSummary({ receipt_id: "adv-1", status: "imported", raw_shop_name: "First Imported", version: 1 });
    let rowsState: ReceiptSummary[] = [
      r1,
      receiptSummary({ receipt_id: "adv-2", status: "confirmed", raw_shop_name: "Already Confirmed", version: 2 }),
      receiptSummary({ receipt_id: "adv-3", status: "draft", raw_shop_name: "Third Draft", version: 1 }),
      receiptSummary({ receipt_id: "adv-4", status: "needs_review", raw_shop_name: "Fourth Page-2 Review", version: 1 }),
    ];

    const clients = fakeClients(rowsState.slice(0, 3));
    vi.mocked(clients.rApi.receiptsList).mockImplementation((req) => {
      if (req?.cursor === "adv-page-2") {
        return ok<ReceiptListResult>({ receipts: rowsState.slice(3), next_cursor: null });
      }
      return ok<ReceiptListResult>({ receipts: rowsState.slice(0, 3), next_cursor: "adv-page-2" });
    });
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => {
      const match = rowsState.find((row) => row.receipt_id === id) ?? r1;
      return ok<ReceiptDetailResult>({ receipt: receiptDetail(match), candidates: [] });
    });
    vi.mocked(clients.rApi.confirmReceipt).mockImplementation((req) => {
      const match = rowsState.find((row) => row.receipt_id === req.receipt_id) ?? r1;
      const updated = receiptDetail({ ...match, status: "confirmed", version: req.expected_version + 1 });
      rowsState = rowsState.map((row) => (row.receipt_id === req.receipt_id ? updated : row));
      return ok({ ok: true, receipt: updated });
    });

    await renderReceipts(clients, { locale: "pl" });
    await click(openDetailById("adv-1", "Szczegóły"));
    const checkbox = inputByName("auto_advance_on_confirm", dialog());
    expect(checkbox.checked).toBe(true);
    expect(dialog().textContent).toContain("Przejdź do następnego po zatwierdzeniu");

    // Confirm adv-1 -> waits for refresh, skips confirmed adv-2, opens draft adv-3.
    await click(button("Zatwierdź dokument", dialog()));
    expect(dialog().textContent).toContain("Third Draft");

    // Confirm adv-3 -> auto-loads page 2 and opens needs_review adv-4.
    await click(button("Zatwierdź dokument", dialog()));
    expect(clients.rApi.receiptsList).toHaveBeenLastCalledWith({ limit: 50, cursor: "adv-page-2" });
    expect(dialog().textContent).toContain("Fourth Page-2 Review");

    // Confirm adv-4 -> none left -> closes dialog with "Wszystko zatwierdzone." while keeping all 4 rows loaded.
    await click(button("Zatwierdź dokument", dialog()));
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    expect(host.textContent).toContain("Wszystko zatwierdzone.");
    expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(4);

    // Toggling checkbox OFF persists in localStorage and survives remount.
    await click(openDetailById("adv-1", "Szczegóły"));
    await click(inputByName("auto_advance_on_confirm", dialog()));
    expect(storeMap.get("hestia.receipts.autoAdvance")).toBe("0");
    await click(button("Zamknij", dialog()));

    await act(async () => {
      root.unmount();
      root = createRoot(host);
      await Promise.resolve();
    });
    await renderReceipts(clients, { locale: "en" });
    await click(openDetailById("adv-1"));
    expect(inputByName("auto_advance_on_confirm", dialog()).checked).toBe(false);
    await click(button("Confirm receipt", dialog()));
    expect(dialog().textContent).toContain("First Imported");

    // Throwing localStorage falls back cleanly to ON without error.
    vi.stubGlobal("localStorage", {
      getItem: () => { throw new Error("blocked"); },
      setItem: () => { throw new Error("blocked"); },
      removeItem: () => { throw new Error("blocked"); },
    });
    await act(async () => {
      root.unmount();
      root = createRoot(host);
      await Promise.resolve();
    });
    await renderReceipts(clients, { locale: "en" });
    await click(button("Show all"));
    await click(openDetailById("adv-1"));
    expect(inputByName("auto_advance_on_confirm", dialog()).checked).toBe(true);
    await click(button("Close", dialog()));

    // No-loop guard: two linked needs_review receipts whose status stays unchanged stop after one full pass.
    const u1 = receiptSummary({
      receipt_id: "u1",
      status: "needs_review",
      linked: true,
      linked_account_id: "local-a",
      linked_entry_ref: "a".repeat(64),
      raw_shop_name: "Linked Review One",
      version: 1,
    });
    const u2 = receiptSummary({
      receipt_id: "u2",
      status: "needs_review",
      linked: true,
      linked_account_id: "local-a",
      linked_entry_ref: "b".repeat(64),
      raw_shop_name: "Linked Review Two",
      version: 1,
    });
    const noLoopClients = fakeClients([u1, u2]);
    vi.mocked(noLoopClients.rApi.receiptDetail).mockImplementation((id) => {
      const match = id === "u1" ? u1 : u2;
      return ok<ReceiptDetailResult>({ receipt: receiptDetail(match), candidates: [] });
    });
    vi.mocked(noLoopClients.rApi.confirmReceipt).mockImplementation((req) => {
      const match = req.receipt_id === "u1" ? u1 : u2;
      return ok({
        ok: true,
        receipt: receiptDetail({ ...match, status: "needs_review", linked: true, version: req.expected_version + 1 }),
      });
    });

    await renderReceipts(noLoopClients, { revision: 1 });
    await click(openDetailById("u1"));
    expect(dialog().textContent).toContain("Linked Review One");

    await click(linkRadio("unlink", dialog()));
    await click(button("Confirm receipt", dialog()));
    expect(dialog().textContent).toContain("Linked Review Two");

    await click(linkRadio("unlink", dialog()));
    await click(button("Confirm receipt", dialog()));
    expect(dialog().textContent).toContain("Linked Review Two");
    expect(dialog().textContent).not.toContain("Linked Review One");
    expect(host.textContent).not.toContain("All confirmed.");

    await click(linkRadio("unlink", dialog()));
    await click(button("Confirm receipt", dialog()));
    expect(dialog().textContent).toContain("Linked Review Two");
    expect(dialog().textContent).not.toContain("Linked Review One");
    expect(host.textContent).not.toContain("All confirmed.");
  });

  it("mounts ReceiptsView without throwing and renders the loaded receipts list", async () => {
    const clients = fakeClients([
      receiptSummary({ receipt_id: "mount-1", raw_shop_name: "Clean Mount Store", version: 1 }),
    ]);
    const onAccessLoss = vi.fn(() => false);
    await act(async () => {
      expect(() => {
        root.render(
          <ReceiptsView
            receiptsApi={clients.rApi}
            actorKey="owner-mount"
            accounts={accounts}
            connections={[connection]}
            locale="en"
            revision={0}
            onAccessLoss={onAccessLoss}
          />,
        );
      }).not.toThrow();
      await Promise.resolve();
    });
    await settle();
    expect(host.querySelector('[data-receipt-id="mount-1"]')?.textContent).toContain("Clean Mount Store");
  });

  it("closes group controller before refresh so grouping under Unlinked filter falls back cleanly to same-index survivor", async () => {
    const g1 = receiptSummary({ receipt_id: "ug-1", status: "confirmed", linked: false, raw_shop_name: "First Unlinked", total_amount: "20.00", version: 2 });
    const g2 = receiptSummary({ receipt_id: "ug-2", status: "confirmed", linked: false, raw_shop_name: "Second Unlinked", total_amount: "30.00", version: 2 });
    const g3 = receiptSummary({ receipt_id: "ug-3", status: "confirmed", linked: false, raw_shop_name: "Third Surviving Unlinked", total_amount: "15.00", version: 1 });
    const groupTx = {
      account_id: "local-a",
      entry_reference: "c".repeat(64),
      amount: "50.00",
      currency: "PLN",
      credit_debit_indicator: "DBIT" as const,
      transaction_date: "2026-11-14",
      booking_date: "2026-11-14",
      value_date: "2026-11-14",
      merchant_token_hit: false,
      match_strength: "none" as const,
      date_distance: 0,
      evidence_fingerprint: "fp-ug-1",
      candidate_token: "tok-ug-1",
    };

    let unlinkedRows: ReceiptSummary[] = [g1, g2, g3];
    const clients = fakeClients(unlinkedRows);
    vi.mocked(clients.rApi.receiptsList).mockImplementation((req) => ok<ReceiptListResult>({
      receipts: req?.linked === false ? unlinkedRows : [g1, g2, g3],
      next_cursor: null,
    }));
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => {
      const match = [g1, g2, g3].find((row) => row.receipt_id === id) ?? g1;
      return ok<ReceiptDetailResult>({ receipt: receiptDetail(match), candidates: [], group_candidates: [] });
    });
    clients.rApi.receiptGroupCandidates = vi.fn<NonNullable<ReceiptsApi["receiptGroupCandidates"]>>(() => ok<ReceiptGroupCandidatesResult>({
      anchor_receipt_id: "ug-1",
      transactions: [groupTx],
      proposals: [],
      eligible_receipts: [g1, g2],
      eligible_evidence: [],
      no_bank_data: false,
    }));
    clients.rApi.linkReceiptGroup = vi.fn<NonNullable<ReceiptsApi["linkReceiptGroup"]>>(() => {
      unlinkedRows = [g3];
      return ok<ReceiptGroupLinkResult>({
        ok: true,
        group: { group_id: "grp-ug", group_version: 1, group_status: "confirmed", member_count: 2, evidence_receipt_id: null, fee_amount: null },
        members: [{ ...g1, linked: true, version: 3 }, { ...g2, linked: true, version: 3 }],
        evidence: null,
        linked_account_id: "local-a",
        linked_entry_ref: "c".repeat(64),
      });
    });

    await renderReceipts(clients);
    await choose(selectByName("linked"), "unlinked");
    await settle();
    expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(3);

    await click(openDetailById("ug-1"));
    await click(button("Group with other receipts", dialog()));
    const groupModal = [...host.querySelectorAll<HTMLElement>('[role="dialog"]')].at(-1);
    if (groupModal === undefined) throw new Error("Expected group controller modal");
    const txRadio = groupModal.querySelector<HTMLInputElement>('input[name="group_tx_choice"][value="0"]');
    if (txRadio === null) throw new Error("Expected tx choice");
    await click(txRadio);
    for (const box of groupModal.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')) {
      if (!box.checked) await click(box);
    }
    await click(button("Confirm group link", groupModal));

    // Group controller closed before refresh, ug-1 disappeared under Unlinked filter -> drawer switches to ug-3.
    expect(host.querySelectorAll('[role="dialog"]')).toHaveLength(1);
    expect(dialog().textContent).toContain("Third Surviving Unlinked");
    expect(dialog().textContent).not.toContain("First Unlinked");
    expect(host.textContent).toContain("Receipt group linked.");
    expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(1);
  });

  it("applies the shared post-refresh fallback when confirming while a debounced search is loading or when search omits the open receipt", async () => {
    const singleLine = receiptDetail().lines.slice(0, 1);
    const r1 = receiptSummary({ receipt_id: "srch-1", status: "needs_review", raw_shop_name: "Lidl One", total_amount: "12.50", version: 1 });
    const r2 = receiptSummary({ receipt_id: "srch-2", status: "needs_review", raw_shop_name: "Lidl Two", total_amount: "12.50", version: 1 });
    const r3 = receiptSummary({ receipt_id: "srch-3", status: "needs_review", raw_shop_name: "Biedronka Three", total_amount: "12.50", version: 1 });

    const pendingFirstSearch = deferred<ReceiptListResult>();
    let searchCallCount = 0;
    const clients = fakeClients([r1, r2, r3]);
    vi.mocked(clients.rApi.receiptsSearch).mockImplementation((req) => {
      searchCallCount += 1;
      if (req.query === "EmptyQuery") {
        return ok<ReceiptListResult>({ receipts: [], next_cursor: null });
      }
      if (searchCallCount === 1) return pendingFirstSearch.promise;
      return ok<ReceiptListResult>({ receipts: [r3], next_cursor: null });
    });
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => {
      const match = [r1, r2, r3].find((row) => row.receipt_id === id) ?? r1;
      return ok<ReceiptDetailResult>({ receipt: receiptDetail({ ...match, lines: singleLine }), candidates: [] });
    });
    vi.mocked(clients.rApi.confirmReceipt).mockImplementation((req) => ok({
      ok: true,
      receipt: receiptDetail({ ...r2, status: "confirmed", version: req.expected_version + 1, lines: singleLine }),
    }));

    await renderReceipts(clients);
    await click(openDetailById("srch-2"));
    await click(inputByName("auto_advance_on_confirm", dialog()));

    // Start a search that stays in loading state while confirming srch-2.
    await typeInto(inputByName("query"), "Biedronka");
    await submit(host.querySelector(".budget-range"));
    expect(searchCallCount).toBe(1);

    // Confirming while search is loading supersedes it with a post-confirm search returning [r3],
    // and the shared post-refresh handler switches the drawer from omitted srch-2 to r3.
    await click(button("Confirm receipt", dialog()));
    expect(searchCallCount).toBe(2);
    expect(dialog().textContent).toContain("Biedronka Three");
    expect(dialog().textContent).not.toContain("Lidl Two");

    // Late resolution of the superseded search is ignored.
    await act(async () => {
      pendingFirstSearch.resolve({ ok: true, data: { receipts: [r1, r2], next_cursor: null } });
      await Promise.resolve();
    });
    await settle();
    expect(dialog().textContent).toContain("Biedronka Three");

    // A subsequent search returning empty results closes the drawer via the same shared fallback.
    await typeInto(inputByName("query"), "EmptyQuery");
    await submit(host.querySelector(".budget-range"));
    expect(host.querySelector('[role="dialog"]')).toBeNull();
  });

  it("coalesces multi-participant settlement refetches into one in-flight plus at most one dirty follow-up and cancels on unmount", async () => {
    const store = createPendingReceiptStore();
    const m1 = receiptSummary({ receipt_id: "coal-1", raw_shop_name: "Group Member 1", version: 1 });
    const m2 = receiptSummary({ receipt_id: "coal-2", raw_shop_name: "Group Member 2", version: 1 });
    const ev1 = receiptSummary({ receipt_id: "coal-ev", raw_shop_name: "Group Evidence", version: 1 });
    const freshRow = receiptSummary({ receipt_id: "coal-1", raw_shop_name: "Group Member 1 Unlinked", version: 2 });

    const t1 = store.tryAcquire("coal-1", "group_unlink");
    const t2 = store.tryAcquire("coal-2", "group_unlink");
    const t3 = store.tryAcquire("coal-ev", "group_unlink");
    if (t1 === null || t2 === null || t3 === null) throw new Error("expected locks");

    const refresh1 = deferred<ReceiptListResult>();
    let listCallCount = 0;
    const clients = fakeClients([m1, m2, ev1]);
    vi.mocked(clients.rApi.receiptsList).mockImplementation(() => {
      listCallCount += 1;
      if (listCallCount === 1) return ok<ReceiptListResult>({ receipts: [m1, m2, ev1], next_cursor: null });
      if (listCallCount === 2) return refresh1.promise;
      return ok<ReceiptListResult>({ receipts: [freshRow], next_cursor: null });
    });

    const onAccessLoss = vi.fn(() => false);
    await act(async () => {
      root.render(
        <ReceiptsView
          receiptsApi={clients.rApi}
          pendingStore={store}
          actorKey="owner-coalesce"
          accounts={accounts}
          connections={[connection]}
          locale="en"
          revision={0}
          onAccessLoss={onAccessLoss}
        />,
      );
      await Promise.resolve();
    });
    await settle();
    expect(listCallCount).toBe(1);

    // Release all 3 participant locks synchronously -> only 1 refresh starts while the others mark dirty.
    await act(async () => {
      store.release("coal-1", t1, "group_unlinked");
      store.release("coal-2", t2, "group_unlinked");
      store.release("coal-ev", t3, "group_unlinked");
      await Promise.resolve();
    });
    await settle();
    expect(listCallCount).toBe(2);

    // Completing refresh #1 triggers exactly 1 dirty follow-up pass (#3) and renders the fresh row.
    await act(async () => {
      refresh1.resolve({ ok: true, data: { receipts: [m1, m2, ev1], next_cursor: null } });
      await Promise.resolve();
    });
    await settle();
    expect(listCallCount).toBe(3);
    expect(host.textContent).toContain("Group Member 1 Unlinked");

    // Unmounting while a dirty refresh is in flight cancels the follow-up pass completely.
    const refreshBeforeUnmount = deferred<ReceiptListResult>();
    await act(async () => {
      const u1 = store.tryAcquire("coal-1", "group_unlink");
      const u2 = store.tryAcquire("coal-2", "group_unlink");
      if (u1 === null || u2 === null) throw new Error("expected locks");
      vi.mocked(clients.rApi.receiptsList).mockImplementationOnce(() => refreshBeforeUnmount.promise);
      store.release("coal-1", u1, "group_unlinked");
      store.release("coal-2", u2, "group_unlinked");
      await Promise.resolve();
    });
    expect(listCallCount).toBe(3); // mockImplementationOnce intercepted call #4
    const callsBeforeUnmount = vi.mocked(clients.rApi.receiptsList).mock.calls.length;

    await act(async () => {
      root.unmount();
      root = createRoot(host);
      refreshBeforeUnmount.resolve({ ok: true, data: { receipts: [freshRow], next_cursor: null } });
      await Promise.resolve();
    });
    await settle();
    expect(vi.mocked(clients.rApi.receiptsList).mock.calls.length).toBe(callsBeforeUnmount);
  });

  it("keeps the drawer open when search omits a receipt with a dirty draft and applies deferred reconciliation on discard or save", async () => {
    const singleLine = receiptDetail().lines.slice(0, 1);
    const r1 = receiptSummary({ receipt_id: "dirty-s1", status: "needs_review", raw_shop_name: "Lidl Draft One", total_amount: "12.50", version: 1 });
    const r2 = receiptSummary({ receipt_id: "dirty-s2", status: "needs_review", raw_shop_name: "Biedronka Survivor", total_amount: "12.50", version: 1 });
    const r3 = receiptSummary({ receipt_id: "dirty-s3", status: "needs_review", raw_shop_name: "Carrefour Last", total_amount: "12.50", version: 1 });

    let searchResults: ReceiptSummary[] = [r2];
    const clients = fakeClients([r1, r2, r3]);
    vi.mocked(clients.rApi.receiptsSearch).mockImplementation(() => ok<ReceiptListResult>({
      receipts: searchResults,
      next_cursor: null,
    }));
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => {
      const match = [r1, r2, r3].find((row) => row.receipt_id === id) ?? r1;
      return ok<ReceiptDetailResult>({ receipt: receiptDetail({ ...match, lines: singleLine }), candidates: [] });
    });
    vi.mocked(clients.rApi.confirmReceipt).mockImplementation((req) => {
      const match = [r1, r2, r3].find((row) => row.receipt_id === req.receipt_id) ?? r1;
      return ok({
        ok: true,
        receipt: receiptDetail({
          ...match,
          status: "confirmed",
          raw_shop_name: req.raw_shop_name ?? match.raw_shop_name,
          version: req.expected_version + 1,
          lines: singleLine,
        }),
      });
    });

    await renderReceipts(clients);
    await click(openDetailById("dirty-s1"));
    await click(inputByName("auto_advance_on_confirm", dialog()));

    // Edit r1 so its draft is dirty, then search for something that omits r1.
    await typeInto(inputByName("raw_shop_name", dialog()), "Unsaved Merchant Edit");
    await typeInto(inputByName("query"), "Biedronka");
    await submit(host.querySelector(".budget-range"));

    // List updated to [r2], but drawer MUST stay on r1 with unsaved edits preserved and Prev/Next disabled.
    expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(1);
    expect(host.querySelector('[data-receipt-id="dirty-s2"]')).not.toBeNull();
    expect(dialog().textContent).toContain("Lidl Draft One");
    expect(inputByName("raw_shop_name", dialog()).value).toBe("Unsaved Merchant Edit");
    expect(button("Previous", dialog()).disabled).toBe(true);
    expect(button("Next", dialog()).disabled).toBe(true);

    // Reverting the edit (discard) makes the draft clean -> deferred reconciliation switches cleanly to r2.
    await typeInto(inputByName("raw_shop_name", dialog()), "Lidl Draft One");
    await settle();
    expect(dialog().textContent).toContain("Biedronka Survivor");
    expect(dialog().textContent).not.toContain("Lidl Draft One");

    // Also verify saving a dirty omitted receipt reconciles cleanly after save (closes when search returns empty).
    await typeInto(inputByName("raw_shop_name", dialog()), "Biedronka Edited");
    searchResults = [];
    await typeInto(inputByName("query"), "NoMatchAtAll");
    await submit(host.querySelector(".budget-range"));
    expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(0);
    expect(dialog().textContent).toContain("Biedronka Survivor");
    expect(inputByName("raw_shop_name", dialog()).value).toBe("Biedronka Edited");

    await click(button("Confirm receipt", dialog()));
    expect(clients.rApi.confirmReceipt).toHaveBeenLastCalledWith(expect.objectContaining({
      receipt_id: "dirty-s2",
      raw_shop_name: "Biedronka Edited",
    }));
    expect(host.querySelector('[role="dialog"]')).toBeNull();
  });

  it("skips post-save detail reload when the user starts a newer dirty draft during the refetch and preserves the draft", async () => {
    const singleLine = receiptDetail().lines.slice(0, 1);
    const v1 = receiptSummary({ receipt_id: "draft-v", status: "needs_review", raw_shop_name: "Initial Shop", total_amount: "12.50", version: 1 });
    const v2 = { ...v1, status: "confirmed" as const, raw_shop_name: "Saved V2 Shop", version: 2 };
    const v3Server = { ...v2, raw_shop_name: "Server Concurrent V3", version: 3 };

    const pendingPostSaveRefresh = deferred<ReceiptListResult>();
    let listCalls = 0;
    let detailCalls = 0;
    const clients = fakeClients([v1]);
    vi.mocked(clients.rApi.receiptsList).mockImplementation(() => {
      listCalls += 1;
      if (listCalls === 1) return ok<ReceiptListResult>({ receipts: [v1], next_cursor: null });
      if (listCalls === 2) return pendingPostSaveRefresh.promise;
      return ok<ReceiptListResult>({ receipts: [v3Server], next_cursor: null });
    });
    vi.mocked(clients.rApi.receiptDetail).mockImplementation(() => {
      detailCalls += 1;
      if (detailCalls === 1) return ok<ReceiptDetailResult>({ receipt: receiptDetail({ ...v1, lines: singleLine }), candidates: [] });
      return ok<ReceiptDetailResult>({ receipt: receiptDetail({ ...v3Server, lines: singleLine }), candidates: [] });
    });
    vi.mocked(clients.rApi.confirmReceipt)
      .mockImplementationOnce(() => ok({ ok: true, receipt: receiptDetail({ ...v2, lines: singleLine }) }))
      .mockImplementationOnce(() => fail(409, "budget_receipt_conflict"));

    await renderReceipts(clients);
    await click(openDetailById("draft-v"));
    await click(inputByName("auto_advance_on_confirm", dialog()));

    // Save v1 -> v2 while post-save list refetch stays pending.
    await typeInto(inputByName("raw_shop_name", dialog()), "Saved V2 Shop");
    await act(async () => {
      button("Confirm receipt", dialog()).click();
      await Promise.resolve();
    });
    await settle();
    expect(dialog().textContent).toContain("Version 2");
    expect(detailCalls).toBe(1);

    // Start editing a newer v3 draft BEFORE the post-save refetch settles.
    await typeInto(inputByName("raw_shop_name", dialog()), "Newer Unsaved V3 Draft");

    // Post-save refetch finishes -> MUST skip detail reload and keep "Newer Unsaved V3 Draft" intact.
    await act(async () => {
      pendingPostSaveRefresh.resolve({ ok: true, data: { receipts: [v2], next_cursor: null } });
      await Promise.resolve();
    });
    await settle();
    expect(detailCalls).toBe(1);
    expect(inputByName("raw_shop_name", dialog()).value).toBe("Newer Unsaved V3 Draft");

    // Submitting the newer draft uses version 2; on 409 conflict, draft MUST stay intact with an inline
    // conflict message and explicit reload button, discarding the draft ONLY on clicking Load latest version.
    await click(button("Confirm receipt", dialog()));
    expect(clients.rApi.confirmReceipt).toHaveBeenLastCalledWith(expect.objectContaining({
      receipt_id: "draft-v",
      expected_version: 2,
      raw_shop_name: "Newer Unsaved V3 Draft",
    }));
    expect(detailCalls).toBe(1);
    expect(dialog().querySelector('[role="alert"]')?.textContent).toContain("This document changed in the meantime.");
    expect(inputByName("raw_shop_name", dialog()).value).toBe("Newer Unsaved V3 Draft");

    await click(button("Load latest version", dialog()));
    expect(detailCalls).toBe(2);
    expect(dialog().textContent).toContain("Version 3");
    expect(inputByName("raw_shop_name", dialog()).value).toBe("Server Concurrent V3");
  });

  it("tracks refresh reconciliation per drawer ID so confirming A, closing A, and grouping B still reconciles B", async () => {
    const singleLine = receiptDetail().lines.slice(0, 1);
    const a = receiptSummary({ receipt_id: "per-id-a", status: "needs_review", linked: false, raw_shop_name: "Receipt Alpha", total_amount: "12.50", version: 1 });
    const b = receiptSummary({ receipt_id: "per-id-b", status: "confirmed", linked: false, raw_shop_name: "Receipt Beta", total_amount: "20.00", version: 2 });
    const b2 = receiptSummary({ receipt_id: "per-id-b2", status: "confirmed", linked: false, raw_shop_name: "Receipt Beta Partner", total_amount: "30.00", version: 2 });
    const c = receiptSummary({ receipt_id: "per-id-c", status: "confirmed", linked: false, raw_shop_name: "Receipt Gamma Survivor", total_amount: "15.00", version: 1 });
    const groupTx = {
      account_id: "local-a",
      entry_reference: "d".repeat(64),
      amount: "50.00",
      currency: "PLN",
      credit_debit_indicator: "DBIT" as const,
      transaction_date: "2026-11-14",
      booking_date: "2026-11-14",
      value_date: "2026-11-14",
      merchant_token_hit: false,
      match_strength: "none" as const,
      date_distance: 0,
      evidence_fingerprint: "fp-per-id",
      candidate_token: "tok-per-id",
    };

    const pendingConfirmARefresh = deferred<ReceiptListResult>();
    let unlinkedListCalls = 0;
    const clients = fakeClients([a, b, b2, c]);
    vi.mocked(clients.rApi.receiptsList).mockImplementation((req) => {
      if (req?.linked !== false) {
        return ok<ReceiptListResult>({ receipts: [a, b, b2, c], next_cursor: null });
      }
      unlinkedListCalls += 1;
      if (unlinkedListCalls === 1) {
        return ok<ReceiptListResult>({ receipts: [a, b, b2, c], next_cursor: null });
      }
      if (unlinkedListCalls === 2) {
        return pendingConfirmARefresh.promise;
      }
      return ok<ReceiptListResult>({ receipts: [{ ...a, status: "confirmed", version: 2 }, c], next_cursor: null });
    });
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => {
      const match = [a, b, b2, c].find((row) => row.receipt_id === id) ?? a;
      return ok<ReceiptDetailResult>({ receipt: receiptDetail({ ...match, lines: singleLine }), candidates: [], group_candidates: [] });
    });
    vi.mocked(clients.rApi.confirmReceipt).mockImplementation((req) => ok({
      ok: true,
      receipt: receiptDetail({ ...a, status: "confirmed", version: req.expected_version + 1, lines: singleLine }),
    }));
    clients.rApi.receiptGroupCandidates = vi.fn<NonNullable<ReceiptsApi["receiptGroupCandidates"]>>(() => ok<ReceiptGroupCandidatesResult>({
      anchor_receipt_id: "per-id-b",
      transactions: [groupTx],
      proposals: [],
      eligible_receipts: [b, b2],
      eligible_evidence: [],
      no_bank_data: false,
    }));
    clients.rApi.linkReceiptGroup = vi.fn<NonNullable<ReceiptsApi["linkReceiptGroup"]>>(() => ok<ReceiptGroupLinkResult>({
      ok: true,
      group: { group_id: "grp-beta", group_version: 1, group_status: "confirmed", member_count: 2, evidence_receipt_id: null, fee_amount: null },
      members: [{ ...b, linked: true, version: 3 }, { ...b2, linked: true, version: 3 }],
      evidence: null,
      linked_account_id: "local-a",
      linked_entry_ref: "d".repeat(64),
    }));

    await renderReceipts(clients);
    await choose(selectByName("linked"), "unlinked");
    await settle();
    expect(unlinkedListCalls).toBe(1);

    // 1. Confirm A -> starts quiet refetch #1 (deferred only for A, stays pending).
    await click(openDetailById("per-id-a"));
    await click(inputByName("auto_advance_on_confirm", dialog()));
    await act(async () => {
      button("Confirm receipt", dialog()).click();
      await Promise.resolve();
    });
    await settle();
    expect(unlinkedListCalls).toBe(2);

    // 2. Close A while refresh #1 is still in flight, then open B and group B + B2.
    await click(button("Close", dialog()));
    await click(openDetailById("per-id-b"));
    await click(button("Group with other receipts", dialog()));
    const groupModal = [...host.querySelectorAll<HTMLElement>('[role="dialog"]')].at(-1);
    if (groupModal === undefined) throw new Error("Expected group controller modal");
    const txRadio = groupModal.querySelector<HTMLInputElement>('input[name="group_tx_choice"][value="0"]');
    if (txRadio === null) throw new Error("Expected tx choice");
    await click(txRadio);
    for (const box of groupModal.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')) {
      if (!box.checked) await click(box);
    }
    await click(button("Confirm group link", groupModal));
    // Coalesced onto A's in-flight refresh (#2), so no overlapping request fired yet.
    expect(unlinkedListCalls).toBe(2);

    // 3. Resolve A's refresh -> dirty follow-up pass (#3) runs and MUST reconcile B (switching to C).
    await act(async () => {
      pendingConfirmARefresh.resolve({ ok: true, data: { receipts: [{ ...a, status: "confirmed", version: 2 }, b, b2, c], next_cursor: null } });
      await Promise.resolve();
    });
    await settle();
    await settle();

    expect(unlinkedListCalls).toBe(3);
    expect(host.querySelectorAll('[role="dialog"]')).toHaveLength(1);
    expect(dialog().textContent).toContain("Receipt Gamma Survivor");
    expect(dialog().textContent).not.toContain("Receipt Beta");
    expect(host.textContent).toContain("Receipt group linked.");
  });

  it("cancels async page-boundary Next navigation if the draft becomes dirty while the next page loads", async () => {
    const r1 = receiptSummary({ receipt_id: "nav-dirty-1", status: "needs_review", raw_shop_name: "Boundary Receipt One", total_amount: "12.50", version: 1 });
    const r2 = receiptSummary({ receipt_id: "nav-dirty-2", status: "needs_review", raw_shop_name: "Page Two Receipt", total_amount: "12.50", version: 1 });
    const pendingPage2 = deferred<ReceiptListResult>();

    const clients = fakeClients([r1]);
    vi.mocked(clients.rApi.receiptsList).mockImplementation((req) => {
      if (req?.cursor === "boundary-cursor-2") return pendingPage2.promise;
      return ok<ReceiptListResult>({ receipts: [r1], next_cursor: "boundary-cursor-2" });
    });
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => {
      const match = id === "nav-dirty-2" ? r2 : r1;
      return ok<ReceiptDetailResult>({ receipt: receiptDetail(match), candidates: [] });
    });

    await renderReceipts(clients);
    await click(openDetailById("nav-dirty-1"));
    expect(dialog().textContent).toContain("Boundary Receipt One");
    expect(button("Next", dialog()).disabled).toBe(false);

    // Click Next at the page boundary -> starts async page 2 load.
    await act(async () => {
      button("Next", dialog()).click();
      await Promise.resolve();
    });

    // While page 2 is still in flight, edit the current receipt so its draft becomes dirty.
    await typeInto(inputByName("raw_shop_name", dialog()), "Edited During Page Load");

    // Resolve page 2 -> list loads r2, but navigation MUST cancel at commit time and keep r1's dirty draft.
    await act(async () => {
      pendingPage2.resolve({ ok: true, data: { receipts: [r2], next_cursor: null } });
      await Promise.resolve();
    });
    await settle();

    expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(2);
    expect(dialog().textContent).toContain("Boundary Receipt One");
    expect(dialog().textContent).not.toContain("Page Two Receipt");
    expect(inputByName("raw_shop_name", dialog()).value).toBe("Edited During Page Load");
  });

  it("keeps the dirty draft on 409 save conflict with Polish conflict message and reloads only when Wczytaj aktualną wersję is clicked", async () => {
    const singleLine = receiptDetail().lines.slice(0, 1);
    const v1 = receiptSummary({ receipt_id: "pl-409", status: "needs_review", raw_shop_name: "Sklep Pierwotny", total_amount: "12.50", version: 1 });
    const v2Server = { ...v1, raw_shop_name: "Sklep Z Serwera V2", version: 2 };

    let detailCalls = 0;
    const clients = fakeClients([v1]);
    vi.mocked(clients.rApi.receiptDetail).mockImplementation(() => {
      detailCalls += 1;
      if (detailCalls === 1) return ok<ReceiptDetailResult>({ receipt: receiptDetail({ ...v1, lines: singleLine }), candidates: [] });
      return ok<ReceiptDetailResult>({ receipt: receiptDetail({ ...v2Server, lines: singleLine }), candidates: [] });
    });
    vi.mocked(clients.rApi.confirmReceipt).mockImplementationOnce(() => fail(409, "budget_receipt_conflict"));

    await renderReceipts(clients, { locale: "pl" });
    await click(openDetailById("pl-409", "Szczegóły"));
    await typeInto(inputByName("raw_shop_name", dialog()), "Moja Edycja Szkicu");

    await click(button("Zatwierdź dokument", dialog()));

    // 409 MUST keep user's draft untouched and never auto-reload detail.
    expect(detailCalls).toBe(1);
    expect(inputByName("raw_shop_name", dialog()).value).toBe("Moja Edycja Szkicu");
    expect(dialog().querySelector('[role="alert"]')?.textContent).toContain("Dokument zmienił się w międzyczasie");
    const reloadBtn = button("Wczytaj aktualną wersję", dialog());
    expect(reloadBtn.disabled).toBe(false);

    // Explicit click discards draft and loads the latest server version.
    await click(reloadBtn);
    expect(detailCalls).toBe(2);
    expect(dialog().textContent).toContain("Wersja 2");
    expect(inputByName("raw_shop_name", dialog()).value).toBe("Sklep Z Serwera V2");
    expect(dialog().querySelector('[role="alert"]')).toBeNull();
  });

  it("processes a dirty request that joins after pass publish and before coalescer clears in-flight state", async () => {
    const store = createPendingReceiptStore();
    const initialRow = receiptSummary({ receipt_id: "interleave-1", raw_shop_name: "Initial Row", version: 1 });
    const pass1Row = receiptSummary({ receipt_id: "interleave-1", raw_shop_name: "Pass One Stale Row", version: 2 });
    const pass2Row = receiptSummary({ receipt_id: "interleave-1", raw_shop_name: "Pass Two Fresh Row", version: 3 });

    const t1 = store.tryAcquire("interleave-1", "confirm");
    const t2 = store.tryAcquire("interleave-2", "confirm");
    if (t1 === null || t2 === null) throw new Error("expected locks");

    const pass1Deferred = deferred<ReceiptListResult>();
    let listCalls = 0;
    const clients = fakeClients([initialRow]);
    vi.mocked(clients.rApi.receiptsList).mockImplementation(() => {
      listCalls += 1;
      if (listCalls === 1) return ok<ReceiptListResult>({ receipts: [initialRow], next_cursor: null });
      if (listCalls === 2) return pass1Deferred.promise;
      return ok<ReceiptListResult>({ receipts: [pass2Row], next_cursor: null });
    });

    const onAccessLoss = vi.fn(() => false);
    await act(async () => {
      root.render(
        <ReceiptsView
          receiptsApi={clients.rApi}
          pendingStore={store}
          actorKey="owner-interleave"
          accounts={accounts}
          connections={[connection]}
          locale="en"
          revision={0}
          onAccessLoss={onAccessLoss}
        />,
      );
      await Promise.resolve();
    });
    await settle();
    expect(listCalls).toBe(1);

    // Release lock 1 -> starts refresh pass #1 (listCalls becomes 2, awaiting pass1Deferred).
    await act(async () => {
      store.release("interleave-1", t1, "confirmed");
      await Promise.resolve();
    });
    expect(listCalls).toBe(2);

    // Interleave: resolve pass #1 (microtask 1 runs runPass publish & return, queueing microtask 3 for outer loop),
    // while microtask 2 releases lock 2 right AFTER pass #1 published and BEFORE outer loop resumes to clear activeRefreshRef.
    await act(async () => {
      pass1Deferred.resolve({ ok: true, data: { receipts: [pass1Row], next_cursor: null } });
      void Promise.resolve().then(() => {
        store.release("interleave-2", t2, "confirmed");
      });
      await Promise.resolve();
    });
    await settle();

    // Outer loop MUST observe dirty === true synchronously before clearing inFlight and run pass #2.
    expect(listCalls).toBe(3);
    expect(host.textContent).toContain("Pass Two Fresh Row");
    expect(host.textContent).not.toContain("Pass One Stale Row");

    // Once pass #2 finishes and clears inFlight in the same synchronous tick, a subsequent settlement starts a brand-new run.
    await act(async () => {
      const t3 = store.tryAcquire("interleave-3", "confirm");
      if (t3 === null) throw new Error("expected lock 3");
      store.release("interleave-3", t3, "confirmed");
      await Promise.resolve();
    });
    await settle();
    expect(listCalls).toBe(4);
  });

  it("guards sync Prev/Next, list selection, and Close with an inline Save/Discard prompt and navigates only after Save succeeds or Discard is clicked", async () => {
    const singleLine = receiptDetail().lines.slice(0, 1);
    const g1 = receiptSummary({ receipt_id: "g-1", status: "needs_review", raw_shop_name: "Sklep Pierwszy", total_amount: "12.50", version: 1 });
    const g2 = receiptSummary({ receipt_id: "g-2", status: "needs_review", raw_shop_name: "Sklep Drugi", total_amount: "12.50", version: 1 });
    const g3 = receiptSummary({ receipt_id: "g-3", status: "needs_review", raw_shop_name: "Sklep Trzeci", total_amount: "12.50", version: 1 });
    let rows: ReceiptSummary[] = [g1, g2, g3];

    const clients = fakeClients(rows);
    vi.mocked(clients.rApi.receiptsList).mockImplementation(() => ok<ReceiptListResult>({ receipts: rows, next_cursor: null }));
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => {
      const match = rows.find((row) => row.receipt_id === id) ?? g1;
      return ok<ReceiptDetailResult>({ receipt: receiptDetail({ ...match, lines: singleLine }), candidates: [] });
    });
    vi.mocked(clients.rApi.confirmReceipt).mockImplementation((req) => {
      const match = rows.find((row) => row.receipt_id === req.receipt_id) ?? g1;
      const updated = receiptDetail({
        ...match,
        status: "confirmed",
        raw_shop_name: req.raw_shop_name ?? match.raw_shop_name,
        version: req.expected_version + 1,
        lines: singleLine,
      });
      rows = rows.map((row) => (row.receipt_id === updated.receipt_id ? updated : row));
      return ok({ ok: true, receipt: updated });
    });

    await renderReceipts(clients, { locale: "pl" });
    await click(openDetailById("g-1", "Szczegóły"));
    await click(inputByName("auto_advance_on_confirm", dialog()));

    // 1. Sync Next with dirty draft -> stays on g-1, shows inline Polish prompt, navigates only after Discard.
    await typeInto(inputByName("raw_shop_name", dialog()), "Szkic Pierwszy");
    await click(button("Następny", dialog()));
    expect(dialog().textContent).toContain("Sklep Pierwszy");
    expect(dialog().textContent).not.toContain("Sklep Drugi");
    expect(inputByName("raw_shop_name", dialog()).value).toBe("Szkic Pierwszy");
    expect(dialog().textContent).toContain("Masz niezapisane zmiany");
    expect(button("Zapisz", dialog()).disabled).toBe(false);
    expect(button("Odrzuć", dialog()).disabled).toBe(false);

    await click(button("Odrzuć", dialog()));
    expect(dialog().textContent).toContain("Sklep Drugi");
    expect(dialog().textContent).not.toContain("Masz niezapisane zmiany");

    // 2. Sync Previous with dirty draft -> Save saves g-2 and then navigates to g-1.
    await typeInto(inputByName("raw_shop_name", dialog()), "Zapisany Drugi");
    await click(button("Poprzedni", dialog()));
    expect(dialog().textContent).toContain("Sklep Drugi");
    expect(dialog().textContent).toContain("Masz niezapisane zmiany");

    await click(button("Zapisz", dialog()));
    expect(clients.rApi.confirmReceipt).toHaveBeenLastCalledWith(expect.objectContaining({
      receipt_id: "g-2",
      raw_shop_name: "Zapisany Drugi",
    }));
    expect(dialog().textContent).toContain("Sklep Pierwszy");
    expect(host.textContent).toContain("Zapisany Drugi");

    // 3. Selecting another row in the list with dirty draft -> stays on g-1 until Discard.
    await typeInto(inputByName("raw_shop_name", dialog()), "Szkic Przy Liście");
    await click(openDetailById("g-3", "Szczegóły"));
    expect(dialog().textContent).toContain("Sklep Pierwszy");
    expect(inputByName("raw_shop_name", dialog()).value).toBe("Szkic Przy Liście");
    expect(dialog().textContent).toContain("Masz niezapisane zmiany");
    await click(button("Odrzuć", dialog()));
    expect(dialog().textContent).toContain("Sklep Trzeci");

    // 4. Close with dirty draft -> Save failure (409) keeps drawer open with draft; Discard closes drawer.
    await typeInto(inputByName("raw_shop_name", dialog()), "Szkic Trzeci");
    await click(button("Zamknij", dialog()));
    expect(dialog().textContent).toContain("Sklep Trzeci");
    expect(dialog().textContent).toContain("Masz niezapisane zmiany");

    vi.mocked(clients.rApi.confirmReceipt).mockImplementationOnce(() => fail(409, "budget_receipt_conflict"));
    await click(button("Zapisz", dialog()));
    expect(dialog().textContent).toContain("Sklep Trzeci");
    expect(inputByName("raw_shop_name", dialog()).value).toBe("Szkic Trzeci");
    expect(dialog().textContent).toContain("Dokument zmienił się w międzyczasie");

    await click(button("Odrzuć", dialog()));
    expect(host.querySelector('[role="dialog"]')).toBeNull();
  });

  it("closes the drawer with Dokument został usunięty when post-refresh probe or detail reload returns 404 after a lost-response delete", async () => {
    const r1 = receiptSummary({ receipt_id: "del-lost-1", status: "confirmed", raw_shop_name: "Usunięty Paragon", total_amount: "12.50", version: 2 });
    const r2 = receiptSummary({ receipt_id: "del-lost-2", status: "confirmed", raw_shop_name: "Drugi Paragon", total_amount: "12.50", version: 2 });

    let serverRows: ReceiptSummary[] = [r1, r2];
    const deletedIds = new Set<string>();
    const clients = fakeClients(serverRows);
    vi.mocked(clients.rApi.receiptsList).mockImplementation(() => ok<ReceiptListResult>({ receipts: serverRows, next_cursor: null }));
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => {
      if (deletedIds.has(id)) return fail(404, "budget_receipt_not_found");
      const match = serverRows.find((row) => row.receipt_id === id) ?? r2;
      return ok<ReceiptDetailResult>({ receipt: receiptDetail(match), candidates: [] });
    });
    vi.mocked(clients.rApi.deleteReceipt).mockImplementationOnce((req) => {
      // Server commits the delete, then the HTTP response is lost due to a network error.
      deletedIds.add(req.receipt_id);
      serverRows = serverRows.filter((row) => row.receipt_id !== req.receipt_id);
      return fail(0, "budget_network_error");
    });

    await renderReceipts(clients, { locale: "pl", revision: 1 });
    await click(openDetailById("del-lost-1", "Szczegóły"));
    expect(dialog().textContent).toContain("Usunięty Paragon");

    await click(button("Usuń dokument", dialog()));
    await click(button("Tak, usuń", dialog()));

    // Refreshed list drops del-lost-1 and the 404 detail probe closes the drawer with "Dokument został usunięty".
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    expect(host.textContent).toContain("Dokument został usunięty");
    expect(host.querySelector('[data-receipt-id="del-lost-1"]')).toBeNull();

    // Also verify the drawer's own detail reload returning 404 (even with a dirty draft) closes with the same notice.
    await click(openDetailById("del-lost-2", "Szczegóły"));
    await typeInto(inputByName("raw_shop_name", dialog()), "Brudny Szkic Usuniętego");
    deletedIds.add("del-lost-2");
    serverRows = [];

    await renderReceipts(clients, { locale: "pl", revision: 2 });
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    expect(host.textContent).toContain("Dokument został usunięty");
  });

  it("INV-A: resets draft and link choice synchronously on Discard even when subsequent navigation finds no target", async () => {
    const candNip = receiptCandidate({
      entry_reference: "9".repeat(64),
      candidate_token: "tok-inv-a",
      match_strength: "nip",
    });
    const r1 = receiptSummary({
      receipt_id: "inv-a-1",
      status: "imported",
      linked: false,
      raw_shop_name: "Sklep Serwerowy",
      total_amount: "12.50",
      version: 1,
    });
    const singleLine = receiptDetail().lines.slice(0, 1);
    const pendingEmptyPage2 = deferred<ReceiptListResult>();

    const clients = fakeClients([r1]);
    vi.mocked(clients.rApi.receiptsList).mockImplementation((req) => {
      if (req?.cursor === "inv-a-empty-page-2") return pendingEmptyPage2.promise;
      return ok<ReceiptListResult>({ receipts: [r1], next_cursor: "inv-a-empty-page-2" });
    });
    vi.mocked(clients.rApi.receiptDetail).mockImplementation(() => ok<ReceiptDetailResult>({
      receipt: receiptDetail({ ...r1, lines: singleLine }),
      candidates: [candNip],
    }));

    await renderReceipts(clients, { locale: "pl" });
    await click(openDetailById("inv-a-1", "Szczegóły"));
    expect(linkRadio("candidate:0", dialog()).checked).toBe(true);
    expect(dialog().querySelector(".budget-receipt-suggested")).not.toBeNull();

    // Edit merchant AND change link choice to unlink, then click Next at page boundary.
    await click(button("Odłącz / bez powiązania", dialog()));
    expect(linkRadio("unlink", dialog()).checked).toBe(true);
    await typeInto(inputByName("raw_shop_name", dialog()), "Szkic Do Odrzucenia");
    await click(button("Następny", dialog()));
    expect(dialog().textContent).toContain("Masz niezapisane zmiany");

    // Click Discard -> draft AND link choice reset SYNCHRONOUSLY BEFORE page 2 even resolves!
    await act(async () => {
      button("Odrzuć", dialog()).click();
      await Promise.resolve();
    });
    expect(inputByName("raw_shop_name", dialog()).value).toBe("Sklep Serwerowy");
    expect(linkRadio("candidate:0", dialog()).checked).toBe(true);
    expect(linkRadio("unlink", dialog()).checked).toBe(false);
    expect(dialog().querySelector(".budget-receipt-suggested")).not.toBeNull();
    expect(dialog().textContent).not.toContain("Masz niezapisane zmiany");

    // Page 2 resolves empty (no target found) -> drawer stays on r1 with a clean draft equal to server state.
    await act(async () => {
      pendingEmptyPage2.resolve({ ok: true, data: { receipts: [], next_cursor: null } });
      await Promise.resolve();
    });
    await settle();
    expect(dialog().textContent).toContain("Sklep Serwerowy");
    expect(inputByName("raw_shop_name", dialog()).value).toBe("Sklep Serwerowy");
    expect(linkRadio("candidate:0", dialog()).checked).toBe(true);

    // Closing now succeeds immediately without an unsaved-changes prompt because draft is genuinely clean.
    await click(button("Zamknij", dialog()));
    expect(host.querySelector('[role="dialog"]')).toBeNull();
  });

  it("INV-B: builds a completely fresh draft on reopen with no link choice, candidate selection, or line edits carried over", async () => {
    const candKeep = receiptCandidate({
      entry_reference: "a".repeat(64),
      candidate_token: "tok-keep-b",
      match_strength: "nip",
    });
    const firstLine = receiptDetail().lines[0];
    if (firstLine === undefined) throw new Error("expected receipt line");
    const singleLine = [firstLine];
    let serverDetail = receiptDetail({
      receipt_id: "inv-b-1",
      status: "needs_review",
      linked: true,
      linked_account_id: "local-a",
      linked_entry_ref: "a".repeat(64),
      raw_shop_name: "Original Shop B",
      total_amount: "12.50",
      version: 2,
      lines: singleLine,
    });

    const clients = fakeClients([serverDetail]);
    vi.mocked(clients.rApi.receiptDetail).mockImplementation(() => ok<ReceiptDetailResult>({
      receipt: serverDetail,
      candidates: [candKeep],
    }));

    await renderReceipts(clients);
    await click(openDetailById("inv-b-1"));

    // Select Keep, edit merchant and line description, then close via Discard.
    await click(linkRadio("keep", dialog()));
    expect(linkRadio("keep", dialog()).checked).toBe(true);
    await typeInto(inputByName("line_name", dialog()), "Edited Line Text");
    await typeInto(inputByName("raw_shop_name", dialog()), "Edited Shop B");
    await click(button("Close", dialog()));
    await click(button("Discard", dialog()));
    expect(host.querySelector('[role="dialog"]')).toBeNull();

    // Update server detail before reopening -> reopen MUST build a brand-new draft from freshly fetched detail.
    serverDetail = {
      ...serverDetail,
      raw_shop_name: "Fresh Server Shop B",
      version: 3,
      lines: [{ ...firstLine, raw_name: "Fresh Server Line" }],
    };

    await click(openDetailById("inv-b-1"));
    expect(dialog().textContent).toContain("Version 3");
    expect(inputByName("raw_shop_name", dialog()).value).toBe("Fresh Server Shop B");
    expect(inputByName("line_name", dialog()).value).toBe("Fresh Server Line");
    expect(linkRadio("keep", dialog()).checked).toBe(false);
    expect(linkRadio("unlink", dialog()).checked).toBe(false);
    expect(button("Confirm receipt", dialog()).disabled).toBe(true);
  });

  it("INV-C: reloads a clean open drawer after any list refresh so lost-response confirm updates content and 404 closes with Dokument został usunięty", async () => {
    const store = createPendingReceiptStore();
    const singleLine = receiptDetail().lines.slice(0, 1);
    const v1 = receiptSummary({
      receipt_id: "inv-c-1",
      status: "needs_review",
      linked: false,
      raw_shop_name: "Przed Zapisem",
      total_amount: "12.50",
      version: 1,
    });
    const v2Committed = {
      ...v1,
      status: "confirmed" as const,
      raw_shop_name: "Zapisane Po Stracie Odpowiedzi",
      version: 2,
    };
    const v3Server = {
      ...v2Committed,
      raw_shop_name: "Zmienione W Innej Karcie",
      version: 3,
    };

    let currentRow: ReceiptSummary | null = v1;
    const clients = fakeClients([v1]);
    vi.mocked(clients.rApi.receiptsList).mockImplementation(() => ok<ReceiptListResult>({
      receipts: currentRow === null ? [] : [currentRow],
      next_cursor: null,
    }));
    vi.mocked(clients.rApi.receiptDetail).mockImplementation(() => {
      if (currentRow === null) return fail(404, "budget_receipt_not_found");
      return ok<ReceiptDetailResult>({
        receipt: receiptDetail({ ...currentRow, lines: singleLine }),
        candidates: [],
      });
    });
    vi.mocked(clients.rApi.confirmReceipt).mockImplementationOnce(() => {
      // Server commits confirm (v1 -> v2, confirmed), then the HTTP response is lost.
      currentRow = v2Committed;
      return fail(0, "budget_network_error");
    });

    await loadLocale("pl");
    const onAccessLoss = vi.fn(() => false);
    await act(async () => {
      root.render(
        <ReceiptsView
          receiptsApi={clients.rApi}
          pendingStore={store}
          actorKey="owner-inv-c"
          accounts={accounts}
          connections={[connection]}
          locale="pl"
          revision={0}
          onAccessLoss={onAccessLoss}
        />,
      );
      await Promise.resolve();
    });
    await settle();

    await click(openDetailById("inv-c-1", "Szczegóły"));
    expect(dialog().textContent).toContain("Wersja 1");
    expect(dialog().textContent).toContain("Przed Zapisem");

    // 1. Clean confirm whose HTTP response is lost -> post-error list refresh triggers INV-C detail reload,
    // replacing drawer content with committed Version 2 / Confirmed and clearing the stale error alert.
    await click(button("Zatwierdź dokument", dialog()));
    expect(dialog().textContent).toContain("Wersja 2");
    expect(dialog().textContent).toContain("Zapisane Po Stracie Odpowiedzi");
    expect(dialog().querySelector('[role="alert"]')).toBeNull();

    // 2. Subsequent background list refresh with newer server version -> clean drawer reloads to Version 3.
    currentRow = v3Server;
    await act(async () => {
      const lock1 = store.tryAcquire("other-rec", "confirm");
      if (lock1 === null) throw new Error("expected lock");
      store.release("other-rec", lock1, "confirmed");
      await Promise.resolve();
    });
    await settle();
    expect(dialog().textContent).toContain("Wersja 3");
    expect(dialog().textContent).toContain("Zmienione W Innej Karcie");

    // 3. Subsequent list refresh when receipt returns 404 -> closes drawer with "Dokument został usunięty".
    currentRow = null;
    await act(async () => {
      const lock2 = store.tryAcquire("other-rec-2", "delete");
      if (lock2 === null) throw new Error("expected lock 2");
      store.release("other-rec-2", lock2, "deleted");
      await Promise.resolve();
    });
    await settle();
    expect(host.querySelector('[role="dialog"]')).toBeNull();
    expect(host.textContent).toContain("Dokument został usunięty");
  });

  it("prompts Save/Discard when Unlink, Keep, or candidate choice is the only edit and clears dirty when reverted", async () => {
    const candNip = receiptCandidate({
      entry_reference: "a".repeat(64),
      candidate_token: "tok-link-only-1",
      amount: "12.50",
      match_strength: "nip",
    });
    const candAlt = receiptCandidate({
      entry_reference: "b".repeat(64),
      candidate_token: "tok-link-only-2",
      amount: "12.50",
      match_strength: "none",
    });
    const singleLine = receiptDetail().lines.slice(0, 1);
    const r1 = receiptSummary({
      receipt_id: "link-dirty-1",
      status: "imported",
      linked: false,
      raw_shop_name: "Sklep Z Dopasowaniem",
      total_amount: "12.50",
      version: 1,
    });
    const r2 = receiptSummary({
      receipt_id: "link-dirty-2",
      status: "needs_review",
      linked: true,
      raw_shop_name: "Sklep Do Przeglądu",
      total_amount: "12.50",
      version: 2,
    });
    const clients = fakeClients([r1, r2]);
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => {
      if (id === "link-dirty-1") {
        return ok<ReceiptDetailResult>({
          receipt: receiptDetail({ ...r1, lines: singleLine }),
          candidates: [candNip],
        });
      }
      return ok<ReceiptDetailResult>({
        receipt: receiptDetail({
          ...r2,
          linked: true,
          linked_account_id: candNip.account_id,
          linked_entry_ref: candNip.entry_reference,
          lines: singleLine,
        }),
        candidates: [candNip, candAlt],
      });
    });
    vi.mocked(clients.rApi.confirmReceipt).mockImplementation((req) => ok({
      ok: true,
      receipt: receiptDetail({
        ...(req.receipt_id === "link-dirty-1" ? r1 : r2),
        status: "confirmed",
        linked: req.link !== null,
        version: req.expected_version + 1,
        lines: singleLine,
      }),
    }));

    await renderReceipts(clients, { locale: "pl" });
    await click(openDetailById("link-dirty-1", "Szczegóły"));
    expect(linkRadio("candidate:0", dialog()).checked).toBe(true);

    // 1. Choosing Unlink as the ONLY edit triggers Save/Discard on Next AND Close without dropping the edit.
    await click(button("Odłącz / bez powiązania", dialog()));
    expect(linkRadio("unlink", dialog()).checked).toBe(true);
    await click(button("Następny", dialog()));
    expect(dialog().textContent).toContain("Sklep Z Dopasowaniem");
    expect(dialog().textContent).toContain("Masz niezapisane zmiany");
    expect(linkRadio("unlink", dialog()).checked).toBe(true);

    await click(button("Zamknij", dialog()));
    expect(dialog().textContent).toContain("Sklep Z Dopasowaniem");
    expect(dialog().textContent).toContain("Masz niezapisane zmiany");
    expect(linkRadio("unlink", dialog()).checked).toBe(true);

    // Reverting link choice back to the server baseline clears dirty and allows immediate Next navigation.
    await click(linkRadio("candidate:0", dialog()));
    expect(dialog().textContent).not.toContain("Masz niezapisane zmiany");
    await click(button("Następny", dialog()));
    expect(dialog().textContent).toContain("Sklep Do Przeglądu");

    // 2. Choosing Keep as the ONLY edit prompts Save/Discard on Close; Discard closes cleanly.
    await click(linkRadio("keep", dialog()));
    expect(linkRadio("keep", dialog()).checked).toBe(true);
    await click(button("Zamknij", dialog()));
    expect(dialog().textContent).toContain("Masz niezapisane zmiany");
    await click(button("Odrzuć", dialog()));
    expect(host.querySelector('[role="dialog"]')).toBeNull();

    // 3. Choosing a candidate radio as the ONLY edit prompts Save/Discard on Previous; Save commits and navigates.
    await click(openDetailById("link-dirty-2", "Szczegóły"));
    await click(linkRadio("candidate:1", dialog()));
    await click(button("Poprzedni", dialog()));
    expect(dialog().textContent).toContain("Masz niezapisane zmiany");
    await click(button("Zapisz", dialog()));
    expect(clients.rApi.confirmReceipt).toHaveBeenLastCalledWith(expect.objectContaining({
      receipt_id: "link-dirty-2",
      link: {
        account_id: candAlt.account_id,
        entry_reference: candAlt.entry_reference,
        candidate_token: "tok-link-only-2",
      },
    }));
    expect(dialog().textContent).toContain("Sklep Z Dopasowaniem");
  });

  it("reloads clean open drawer via INV-C when group dialog closes after partial pre-confirm and rejected linking under Imported filter", async () => {
    const firstLine = receiptDetail().lines[0];
    if (firstLine === undefined) throw new Error("expected receipt line");
    const lineFor = (amount: string) => [{
      ...firstLine,
      unit_price_raw: amount,
      gross_line_total: amount,
      net_line_total: amount,
    }];
    const g1Imported = receiptSummary({
      receipt_id: "grp-part-1",
      status: "imported",
      linked: false,
      raw_shop_name: "Imported Group Anchor",
      total_amount: "20.00",
      version: 1,
    });
    const g2Imported = receiptSummary({
      receipt_id: "grp-part-2",
      status: "imported",
      linked: false,
      raw_shop_name: "Imported Group Partner",
      total_amount: "30.00",
      version: 1,
    });
    const groupTx = {
      account_id: "local-a",
      entry_reference: "e".repeat(64),
      amount: "50.00",
      currency: "PLN",
      credit_debit_indicator: "DBIT" as const,
      transaction_date: "2026-11-14",
      booking_date: "2026-11-14",
      value_date: "2026-11-14",
      merchant_token_hit: false,
      match_strength: "none" as const,
      date_distance: 0,
      evidence_fingerprint: "fp-grp-part",
      candidate_token: "tok-grp-part",
    };

    const serverState = new Map<string, ReceiptSummary>([
      [g1Imported.receipt_id, g1Imported],
      [g2Imported.receipt_id, g2Imported],
    ]);
    const clients = fakeClients([g1Imported, g2Imported]);
    vi.mocked(clients.rApi.receiptsList).mockImplementation((req) => {
      const all = [...serverState.values()];
      const filtered = req?.status === undefined ? all : all.filter((row) => row.status === req.status);
      return ok<ReceiptListResult>({ receipts: filtered, next_cursor: null });
    });
    vi.mocked(clients.rApi.receiptDetail).mockImplementation((id) => {
      const current = serverState.get(id) ?? g1Imported;
      return ok<ReceiptDetailResult>({
        receipt: receiptDetail({ ...current, lines: lineFor(current.total_amount ?? "20.00") }),
        candidates: [],
        group_candidates: [],
      });
    });
    vi.mocked(clients.rApi.confirmReceipt).mockImplementation((req) => {
      const current = serverState.get(req.receipt_id);
      if (current === undefined) return fail(404, "budget_receipt_not_found");
      const confirmed: ReceiptSummary = {
        ...current,
        status: "confirmed",
        version: current.version + 1,
      };
      serverState.set(req.receipt_id, confirmed);
      return ok({
        ok: true,
        receipt: receiptDetail({ ...confirmed, lines: lineFor(confirmed.total_amount ?? "20.00") }),
      });
    });
    clients.rApi.receiptGroupCandidates = vi.fn<NonNullable<ReceiptsApi["receiptGroupCandidates"]>>(() => ok<ReceiptGroupCandidatesResult>({
      anchor_receipt_id: g1Imported.receipt_id,
      transactions: [groupTx],
      proposals: [],
      eligible_receipts: [...serverState.values()],
      eligible_evidence: [],
      no_bank_data: false,
    }));
    clients.rApi.linkReceiptGroup = vi.fn<NonNullable<ReceiptsApi["linkReceiptGroup"]>>(
      () => fail(409, "budget_receipt_group_sum_mismatch"),
    );

    await renderReceipts(clients);
    await choose(selectByName("status"), "imported");
    await settle();
    expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(2);

    await click(openDetailById("grp-part-1"));
    expect(dialog().querySelector(".budget-receipt-status")?.getAttribute("data-status")).toBe("imported");
    expect(dialog().textContent).toContain("Version 1");

    // Open group dialog and submit: pre-confirm succeeds (imported v1 -> confirmed v2), final linking is rejected.
    await click(button("Group with other receipts", dialog()));
    const groupModal = [...host.querySelectorAll<HTMLElement>('[role="dialog"]')].at(-1);
    if (groupModal === undefined) throw new Error("Expected group controller modal");
    const txRadio = groupModal.querySelector<HTMLInputElement>('input[name="group_tx_choice"][value="0"]');
    if (txRadio === null) throw new Error("Expected tx choice");
    await click(txRadio);
    for (const box of groupModal.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')) {
      if (!box.checked) await click(box);
    }
    await click(button("Confirm group link", groupModal));
    await settle();

    // Pre-confirm committed both receipts, linkReceiptGroup was rejected, and Imported list is now empty.
    expect(clients.rApi.confirmReceipt).toHaveBeenCalledTimes(2);
    expect(clients.rApi.linkReceiptGroup).toHaveBeenCalledTimes(1);
    expect(host.querySelectorAll('[role="dialog"]')).toHaveLength(2);
    expect(groupModal.querySelector('[role="alert"]')).not.toBeNull();
    expect(host.querySelectorAll(".budget-receipt-row")).toHaveLength(0);

    // Closing the group dialog MUST trigger INV-C so the clean drawer shows Confirmed / Version 2, not stale Imported / Version 1.
    await click(button("Close", groupModal));
    await settle();
    expect(host.querySelectorAll('[role="dialog"]')).toHaveLength(1);
    expect(dialog().querySelector(".budget-receipt-status")?.getAttribute("data-status")).toBe("confirmed");
    expect(dialog().textContent).toContain("Version 2");
    expect(dialog().textContent).not.toContain("Version 1");
  });

  it("lays out receipt line-item editor rows as a CSS grid with labels above inputs, full-width description on desktop, and single-column stacking at <=480px", async () => {
    const detail = receiptDetail({
      receipt_id: "rec-line-layout",
      status: "needs_review",
      total_amount: "25.00",
      linked: false,
      lines: [
        {
          line_no: 1,
          line_kind: "item",
          raw_name: "Kawa ziarnista",
          raw_name_key: "kawa ziarnista",
          ptu_code: "A",
          quantity: "1",
          raw_unit: "szt",
          unit_price_raw: "15.00",
          gross_line_total: "15.00",
          discount_amount: "2.00",
          net_line_total: "13.00",
        },
        {
          line_no: 2,
          line_kind: "other",
          raw_name: "Dostawa",
          raw_name_key: "dostawa",
          ptu_code: "A",
          quantity: "1",
          raw_unit: null,
          unit_price_raw: "12.00",
          gross_line_total: "12.00",
          discount_amount: "0",
          net_line_total: "12.00",
        },
      ],
    });
    const clients = fakeClients([detail], detail);
    await renderReceipts(clients, { locale: "pl" });
    await click(openDetailButton(0, "Szczegóły"));
    const drawer = dialog();

    const rows = [...drawer.querySelectorAll<HTMLElement>(".budget-receipt-line-edit")];
    expect(rows).toHaveLength(2);
    const itemRow = rows[0];
    const otherRow = rows[1];
    if (itemRow === undefined || otherRow === undefined) throw new Error("expected two line editor rows");

    expect(itemRow.getAttribute("data-has-discount")).toBe("true");
    expect(otherRow.getAttribute("data-has-discount")).toBe("false");

    const itemNameInput = inputByName("line_name", itemRow);
    const itemGrossInput = inputByName("line_gross", itemRow);
    const itemDiscountInput = inputByName("line_discount", itemRow);
    const itemNetInput = inputByName("line_net", itemRow);
    expect(itemNameInput.closest("label")?.classList.contains("budget-receipt-line-field-name")).toBe(true);

    for (const [input, expectedLabel] of [
      [itemNameInput, "Opis pozycji"],
      [itemGrossInput, "Kwota brutto"],
      [itemDiscountInput, "Rabat"],
      [itemNetInput, "Kwota netto"],
    ] as const) {
      const label = input.closest("label");
      expect(label).not.toBeNull();
      expect(label?.control).toBe(input);
      expect(label?.firstElementChild?.classList.contains("budget-receipt-line-label")).toBe(true);
      expect(label?.firstElementChild?.textContent).toBe(expectedLabel);
      expect(label?.lastElementChild).toBe(input);
    }

    const otherNameInput = inputByName("line_name", otherRow);
    const otherGrossInput = inputByName("line_gross", otherRow);
    const otherNetInput = inputByName("line_net", otherRow);
    expect(otherRow.querySelector('input[name="line_discount"]')).toBeNull();
    expect(otherNameInput.closest("label")?.classList.contains("budget-receipt-line-field-name")).toBe(true);
    expect(otherNameInput.closest("label")?.control).toBe(otherNameInput);
    expect(otherGrossInput.closest("label")?.control).toBe(otherGrossInput);
    expect(otherNetInput.closest("label")?.control).toBe(otherNetInput);

    const fsModule = "node:fs";
    const { readFileSync } = (await import(/* @vite-ignore */ fsModule)) as {
      readFileSync: (path: string, encoding: "utf8") => string;
    };
    const css = readFileSync("src/budget/budget.css", "utf8");
    expect(css).not.toMatch(/\.budget-receipt-edit-line\b/);
    expect(css).toMatch(/\.budget-receipt-line-edit\s+\.budget-receipt-line-field-name\s*\{[^}]*grid-column:\s*1\s*\/\s*-1;/);
    expect(css).toMatch(/\.budget-receipt-line-edit\s*\{[^}]*align-items:\s*end;/);
    expect(css).toMatch(/\.budget-receipt-line-edit\s+\.budget-receipt-line-label\s*\{[^}]*white-space:\s*normal;[^}]*overflow-wrap:\s*anywhere;/);

    const lineEditStart = css.indexOf(".budget-receipt-line-edit");
    expect(lineEditStart).toBeGreaterThan(-1);
    const narrowStart = css.indexOf("@media (max-width: 480px)", lineEditStart);
    expect(narrowStart).toBeGreaterThan(lineEditStart);
    const reducedStart = css.indexOf("@media (prefers-reduced-motion", narrowStart);
    expect(reducedStart).toBeGreaterThan(narrowStart);
    const narrowBlock = css.slice(narrowStart, reducedStart);
    expect(narrowBlock).toMatch(
      /\.budget-receipt-line-edit,\s*\.budget-receipt-line-edit\[data-has-discount="false"\]\s*\{[^}]*grid-template-columns:\s*minmax\(0(?:px)?,\s*1fr\);/,
    );

    const styleEl = document.createElement("style");
    styleEl.textContent = css;
    document.head.append(styleEl);
    try {
      const normalizeZero = (value: string): string => value.replace(/\b0px\b/g, "0");

      const itemRowStyle = getComputedStyle(itemRow);
      expect(itemRowStyle.display).toBe("grid");
      expect(itemRowStyle.minWidth).toMatch(/^0(px)?$/);
      expect(itemRowStyle.maxWidth).toBe("100%");
      expect(normalizeZero(itemRowStyle.gridTemplateColumns)).toBe(
        "minmax(0, 1fr) minmax(0, 1fr) minmax(0, 1fr) auto",
      );

      const otherRowStyle = getComputedStyle(otherRow);
      expect(otherRowStyle.display).toBe("grid");
      expect(normalizeZero(otherRowStyle.gridTemplateColumns)).toBe(
        "minmax(0, 1fr) minmax(0, 1fr) auto",
      );

      for (const row of rows) {
        const labels = [...row.querySelectorAll<HTMLLabelElement>("label")];
        expect(labels.length).toBeGreaterThanOrEqual(3);
        for (const label of labels) {
          const labelStyle = getComputedStyle(label);
          expect(labelStyle.display).toBe("grid");
          expect(labelStyle.minWidth).toMatch(/^0(px)?$/);
          expect(normalizeZero(labelStyle.gridTemplateColumns)).toBe("minmax(0, 1fr)");
          const labelText = label.querySelector<HTMLElement>(".budget-receipt-line-label");
          expect(labelText).not.toBeNull();
          if (labelText !== null) {
            expect(getComputedStyle(labelText).whiteSpace).toBe("normal");
          }
        }
        for (const input of row.querySelectorAll<HTMLInputElement>("input")) {
          const inputStyle = getComputedStyle(input);
          expect(inputStyle.width).toBe("100%");
          expect(inputStyle.minWidth).toMatch(/^0(px)?$/);
          expect(inputStyle.maxWidth).toBe("100%");
        }
        const removeBtn = row.querySelector<HTMLButtonElement>(".budget-receipt-line-remove");
        expect(removeBtn).not.toBeNull();
        if (removeBtn !== null) {
          expect(getComputedStyle(removeBtn).whiteSpace).toBe("nowrap");
        }
      }
    } finally {
      styleEl.remove();
    }
  });

  it("shows Gmail retry parsing only when active and configured with failures or stubs, respects cooldown and sync_phase", async () => {
    const gmailStatus = (overrides: Partial<import("./receipts_model").ReceiptGmailStatus> = {}): import("./receipts_model").ReceiptGmailStatus => ({
      enabled: true,
      configured: true,
      grant_status: "active",
      grant_generation: 1,
      version: 1,
      sync_phase: "idle",
      attention: null,
      last_sync_at: 1_700_000_000,
      next_sync_at: 1_700_003_600,
      backoff_until: 0,
      failures: 0,
      last_http_status: null,
      last_error: null,
      pending_imported_count: 1,
      batch_processed_count: 0,
      parse_failed_reasons: {},
      google_revoke_url: "https://myaccount.google.com/linkedapps",
      google_revoke_affects_calendar_sync: true,
      ...overrides,
    });

    // Hidden when active with zero failures and zero unparsed manual-forward stubs.
    const cleanClients = fakeClients([receiptSummary()]);
    cleanClients.rApi.receiptsGmailStatus = vi.fn(() => ok(gmailStatus()));
    cleanClients.rApi.receiptsGmailSync = vi.fn(() => ok({ ok: true as const, sync_phase: "idle" as const, version: 2 }));
    await renderReceipts(cleanClients, { locale: "pl" });
    expect([...document.querySelectorAll("button")].some((b) => b.textContent === "Ponów parsowanie")).toBe(false);

    // Hidden when unconfigured or disabled.
    const unconfigured = fakeClients([receiptSummary()]);
    unconfigured.rApi.receiptsGmailStatus = vi.fn(() => ok(gmailStatus({ configured: false, parse_failed_reasons: { other: 2 } })));
    unconfigured.rApi.receiptsGmailSync = vi.fn(() => ok({ ok: true as const, sync_phase: "idle" as const, version: 2 }));
    await renderReceipts(unconfigured, { locale: "pl" });
    expect([...document.querySelectorAll("button")].some((b) => b.textContent === "Ponów parsowanie")).toBe(false);

    // Shown for unparsed manual-forward stub; clicking queues retry_parse_failed, keeps disabled while queued past 60s, and re-enables once completed.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.setSystemTime(new Date("2026-12-01T18:00:00Z"));
      const stub = receiptSummary({
        status: "needs_review",
        forwarded_manually: true,
        forwarded_sender_domain: "billing.example.test",
        raw_shop_name: "przekazane ręcznie",
        total_amount: null,
        receipt_date: null,
        currency: null,
      });
      const clients = fakeClients([stub]);
      clients.rApi.receiptsGmailStatus = vi.fn()
        .mockResolvedValueOnce({ ok: true as const, data: gmailStatus({ version: 1 }) })
        .mockResolvedValueOnce({ ok: true as const, data: gmailStatus({ version: 2 }) })
        .mockResolvedValueOnce({ ok: true as const, data: gmailStatus({ version: 2 }) })
        .mockResolvedValueOnce({ ok: true as const, data: gmailStatus({ version: 2 }) })
        .mockResolvedValueOnce({ ok: true as const, data: gmailStatus({ version: 2 }) })
        .mockResolvedValue({ ok: true as const, data: gmailStatus({ version: 3, last_sync_at: 1_700_000_500 }) });
      const syncMock = vi.fn(() => ok({ ok: true as const, sync_phase: "idle" as const, version: 2 }));
      clients.rApi.receiptsGmailSync = syncMock;
      await renderReceipts(clients, { locale: "pl" });
      const retryBtn = button("Ponów parsowanie");
      expect(retryBtn.disabled).toBe(false);
      await click(retryBtn);
      expect(syncMock).toHaveBeenCalledExactlyOnceWith({ retry_parse_failed: true });
      expect(document.body.textContent).toContain("Ponowne parsowanie zostało zlecone");
      expect(retryBtn.disabled).toBe(true);
      // Even after 60s cooldown, button stays disabled while queued retry is still pending.
      for (let i = 0; i < 4; i++) {
        await act(async () => { vi.advanceTimersByTime(15_000); await Promise.resolve(); });
      }
      expect(retryBtn.disabled).toBe(true);
      // Once the next poll observes completion (last_sync_at updated), button re-enables.
      await act(async () => { vi.advanceTimersByTime(15_000); await Promise.resolve(); });
      expect(retryBtn.disabled).toBe(false);
    } finally {
      vi.useRealTimers();
    }

    // Handles 403 budget_receipt_gmail_mailbox_mismatch without access loss and 429 cooldown.
    const errClients = fakeClients([receiptSummary()]);
    errClients.rApi.receiptsGmailStatus = vi.fn(() => ok(gmailStatus({ grant_generation: 2, parse_failed_reasons: { other: 1 } })));
    errClients.rApi.receiptsGmailSync = vi.fn()
      .mockResolvedValueOnce({ ok: false as const, status: 403, error: "budget_receipt_gmail_mailbox_mismatch" })
      .mockResolvedValueOnce({ ok: false as const, status: 429, error: "budget_receipt_gmail_cooldown" });
    const accessLoss = vi.fn(() => false);
    await renderReceipts(errClients, { locale: "en", onAccessLoss: accessLoss });
    accessLoss.mockClear();
    await click(button("Retry parsing"));
    expect(accessLoss).not.toHaveBeenCalled();
    expect(document.body.textContent).toContain("Could not queue Gmail re-parsing.");
    await click(button("Retry parsing"));
    expect(document.body.textContent).toContain("Please wait before retrying Gmail parsing again.");
    expect(button("Retry parsing").disabled).toBe(true);
  });

  it("tracks queued Gmail retry across transient poll failures and refreshes receipts on completion", async () => {
    const gmailStatus = (overrides: Partial<import("./receipts_model").ReceiptGmailStatus> = {}): import("./receipts_model").ReceiptGmailStatus => ({
      enabled: true, configured: true, grant_status: "active", grant_generation: 1, version: 1,
      sync_phase: "idle", attention: null, last_sync_at: 1_700_000_000, next_sync_at: 1_700_003_600,
      backoff_until: 0, failures: 0, last_http_status: null, last_error: null, pending_imported_count: 1,
      batch_processed_count: 0, parse_failed_reasons: { other: 1 },
      google_revoke_url: "https://myaccount.google.com/linkedapps",
      google_revoke_affects_calendar_sync: true,
      ...overrides,
    });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.setSystemTime(new Date("2026-12-01T18:00:00Z"));
      const queuedSync = fakeClients([receiptSummary()]);
      const statusMock = vi.fn()
        .mockResolvedValueOnce({ ok: true as const, data: gmailStatus({ sync_phase: "idle", version: 1 }) })
        .mockResolvedValueOnce({ ok: false as const, status: 503, error: "budget_http_503" })
        .mockResolvedValueOnce({ ok: true as const, data: gmailStatus({ sync_phase: "full_resync", version: 2 }) })
        .mockResolvedValueOnce({ ok: true as const, data: gmailStatus({ sync_phase: "idle", version: 3, last_sync_at: 1_700_000_500 }) });
      queuedSync.rApi.receiptsGmailStatus = statusMock;
      queuedSync.rApi.receiptsGmailSync = vi.fn(() => ok({ ok: true as const, sync_phase: "idle" as const, version: 2 }));
      await renderReceipts(queuedSync, { locale: "en" });
      await click(button("Retry parsing"));
      expect(document.body.textContent).toContain("Re-parsing queued.");
      const listCallsBefore = (queuedSync.rApi.receiptsList as ReturnType<typeof vi.fn>).mock.calls.length;
      // Poll 1: transient 503 does not stop polling or drop the queued notice.
      await act(async () => { vi.advanceTimersByTime(15_000); await Promise.resolve(); });
      expect(button("Retry parsing").disabled).toBe(true);
      expect(document.body.textContent).toContain("Re-parsing queued.");
      // Poll 2: worker enters full_resync.
      await act(async () => { vi.advanceTimersByTime(15_000); await Promise.resolve(); });
      expect(button("Re-parsing…").disabled).toBe(true);
      expect(document.body.textContent).toContain("Gmail sync is already in progress.");
      // Poll 3: worker finishes back to idle and refreshes list.
      await act(async () => { vi.advanceTimersByTime(15_000); await Promise.resolve(); });
      expect((queuedSync.rApi.receiptsList as ReturnType<typeof vi.fn>).mock.calls.length).toBeGreaterThan(listCallsBefore);
      expect(document.body.textContent).not.toContain("Re-parsing queued.");

      // Slow in-flight poll is not discarded by a second overlapping poll, and backoff on non-idle phase stops polling.
      const backoffClients = fakeClients([receiptSummary()]);
      let resolveSlow!: (value: import("./api").BudgetResult<import("./receipts_model").ReceiptGmailStatus>) => void;
      const slowPoll = new Promise<import("./api").BudgetResult<import("./receipts_model").ReceiptGmailStatus>>((resolve) => {
        resolveSlow = resolve;
      });
      const slowStatusMock = vi.fn()
        .mockResolvedValueOnce({ ok: true as const, data: gmailStatus({ grant_generation: 2, sync_phase: "full_resync", version: 1 }) })
        .mockImplementationOnce(() => slowPoll);
      backoffClients.rApi.receiptsGmailStatus = slowStatusMock;
      backoffClients.rApi.receiptsGmailSync = vi.fn(() => ok({ ok: true as const, sync_phase: "full_resync" as const, version: 1 }));
      await renderReceipts(backoffClients, { locale: "en" });
      await act(async () => { vi.advanceTimersByTime(15_000); await Promise.resolve(); });
      expect(slowStatusMock).toHaveBeenCalledTimes(2);
      // Advancing another 30s while poll 2 is still in-flight does not start a 3rd overlapping poll.
      await act(async () => { vi.advanceTimersByTime(30_000); await Promise.resolve(); });
      expect(slowStatusMock).toHaveBeenCalledTimes(2);
      // Resolving poll 2 with backoff on a non-idle phase applies cleanly and halts polling while backed off.
      const backoffUntilSec = Math.floor(Date.now() / 1000) + 120;
      await act(async () => {
        resolveSlow({ ok: true as const, data: gmailStatus({ grant_generation: 2, sync_phase: "full_resync", version: 2, backoff_until: backoffUntilSec }) });
        await Promise.resolve();
      });
      await act(async () => { vi.advanceTimersByTime(30_000); await Promise.resolve(); });
      expect(slowStatusMock).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  function deferredGmailStatus(due: number): import("./receipts_model").ReceiptGmailStatus {
    return {
      enabled: true, configured: true, grant_status: "active", grant_generation: 1, version: 1,
      sync_phase: "incremental", attention: null, last_sync_at: due - 300, next_sync_at: due + 3600,
      backoff_until: 0, failures: 0, last_http_status: null, last_error: null, pending_imported_count: 1,
      batch_processed_count: 0, parse_failed_reasons: { other: 1 },
      google_revoke_url: "https://myaccount.google.com/linkedapps",
      google_revoke_affects_calendar_sync: true,
    };
  }

  it("treats a deferred Gmail phase as scheduled work and stops polling after deferral", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const now = new Date("2026-12-01T18:00:00Z");
      vi.setSystemTime(now);
      const due = now.getTime() / 1000;
      const deferredStatus = deferredGmailStatus(due);
      const clients = fakeClients([receiptSummary()]);
      const status = vi.fn()
        .mockResolvedValueOnce({ ok: true as const, data: deferredStatus })
        .mockResolvedValueOnce({
          ok: true as const, data: { ...deferredStatus, version: 2, next_sync_at: due, sync_phase: "full_resync" },
        })
        .mockResolvedValue({ ok: true as const, data: { ...deferredStatus, version: 3, sync_phase: "full_resync" } });
      const sync = vi.fn()
        .mockResolvedValueOnce({ ok: true as const, data: { ok: true as const, sync_phase: "incremental" as const, version: 2 } })
        .mockResolvedValue({ ok: true as const, data: { ok: true as const, sync_phase: "incremental" as const, version: 4 } });
      clients.rApi.receiptsGmailStatus = status;
      clients.rApi.receiptsGmailSync = sync;

      await renderReceipts(clients, { locale: "en" });
      expect(button("Retry parsing").disabled).toBe(false);
      await act(async () => { await vi.advanceTimersByTimeAsync(45_000); });
      expect(status).toHaveBeenCalledTimes(1);

      await click(button("Retry parsing"));
      expect(sync).toHaveBeenCalledExactlyOnceWith({ retry_parse_failed: true });
      expect(document.body.textContent).toContain("Re-parsing queued.");
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(button("Re-parsing…").disabled).toBe(true);
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(document.body.textContent).not.toContain("Re-parsing queued.");
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
      expect(status).toHaveBeenCalledTimes(3);
      expect(button("Retry parsing").disabled).toBe(false);

      // A client clock behind the server or a previous run can make an active retry look deferred.
      status.mockResolvedValueOnce({
        ok: true as const, data: { ...deferredStatus, version: 4, next_sync_at: due + 190 },
      }).mockResolvedValueOnce({
        ok: true as const,
        data: { ...deferredStatus, version: 5, sync_phase: "full_resync", last_sync_at: due + 140 },
      }).mockResolvedValueOnce({
        ok: true as const,
        data: { ...deferredStatus, version: 6, sync_phase: "idle", last_sync_at: due + 160 },
      });
      await click(button("Retry parsing"));
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(document.body.textContent).toContain("Re-parsing queued.");
      expect(button("Retry parsing").disabled).toBe(true);
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(document.body.textContent).toContain("Re-parsing queued.");
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(status).toHaveBeenCalledTimes(6);
      expect(document.body.textContent).not.toContain("Re-parsing queued.");

      await act(async () => { root.unmount(); await Promise.resolve(); });
      root = createRoot(host);
      const resumeStatus = vi.fn()
        .mockResolvedValueOnce({
          ok: true as const, data: { ...deferredStatus, next_sync_at: Date.now() / 1000 + 120 },
        })
        .mockResolvedValueOnce({ ok: false as const, status: 503, error: "budget_http_503" })
        .mockResolvedValue({
          ok: true as const,
          data: { ...deferredStatus, sync_phase: "idle", version: 2, last_sync_at: due + 330 },
        });
      const scheduledClients = fakeClients([receiptSummary()]);
      scheduledClients.rApi.receiptsGmailStatus = resumeStatus;
      scheduledClients.rApi.receiptsGmailSync = sync;
      await renderReceipts(scheduledClients, { locale: "en" });
      const scheduledList = scheduledClients.rApi.receiptsList as ReturnType<typeof vi.fn>;
      const initialListCalls = scheduledList.mock.calls.length;
      await act(async () => { await vi.advanceTimersByTimeAsync(119_000); });
      expect(resumeStatus).toHaveBeenCalledTimes(1);
      await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
      expect(resumeStatus).toHaveBeenCalledTimes(2);
      expect(scheduledList).toHaveBeenCalledTimes(initialListCalls);
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(resumeStatus).toHaveBeenCalledTimes(3);
      expect(scheduledList).toHaveBeenCalledTimes(initialListCalls + 1);
      await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
      expect(resumeStatus).toHaveBeenCalledTimes(3);
    } finally {
      vi.useRealTimers();
    }
  });

  it("discards a stopped retry baseline before observing a later Gmail batch", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const now = new Date("2026-12-01T18:00:00Z");
      vi.setSystemTime(now);
      const due = now.getTime() / 1000;
      const deferredStatus = deferredGmailStatus(due);
      const clients = fakeClients([receiptSummary()]);
      const status = vi.fn()
        .mockResolvedValueOnce({ ok: true as const, data: { ...deferredStatus, sync_phase: "idle" } })
        .mockResolvedValueOnce({
          ok: true as const,
          data: { ...deferredStatus, version: 2, next_sync_at: due + 90, backoff_until: due + 90 },
        })
        .mockResolvedValueOnce({
          ok: true as const,
          data: { ...deferredStatus, version: 3, next_sync_at: due + 90, last_sync_at: due + 100 },
        })
        .mockResolvedValue({ ok: true as const, data: { ...deferredStatus, version: 4, last_sync_at: due + 100 } });
      clients.rApi.receiptsGmailStatus = status;
      clients.rApi.receiptsGmailSync = vi.fn(() => ok({ ok: true as const, sync_phase: "idle" as const, version: 2 }));

      await renderReceipts(clients, { locale: "en" });
      await click(button("Retry parsing"));
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(document.body.textContent).not.toContain("Re-parsing queued.");
      await act(async () => { await vi.advanceTimersByTimeAsync(90_000); });
      expect(status).toHaveBeenCalledTimes(2);

      await renderReceipts(clients, { locale: "en", revision: 1 });
      expect(button("Re-parsing…").disabled).toBe(true);
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(button("Retry parsing").disabled).toBe(false);
      await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
      expect(status).toHaveBeenCalledTimes(4);
    } finally {
      vi.useRealTimers();
    }
  });

  it("stops queued Gmail retry polling and clears the queued notice on terminal responses or deadline", async () => {
    const gmailStatus = (overrides: Partial<import("./receipts_model").ReceiptGmailStatus> = {}): import("./receipts_model").ReceiptGmailStatus => ({
      enabled: true, configured: true, grant_status: "active", grant_generation: 1, version: 1,
      sync_phase: "idle", attention: null, last_sync_at: 1_700_000_000, next_sync_at: 1_700_003_600,
      backoff_until: 0, failures: 0, last_http_status: null, last_error: null, pending_imported_count: 1,
      batch_processed_count: 0, parse_failed_reasons: { other: 1 },
      google_revoke_url: "https://myaccount.google.com/linkedapps",
      google_revoke_affects_calendar_sync: true,
      ...overrides,
    });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.setSystemTime(new Date("2026-12-01T18:00:00Z"));
      for (const terminal of [
        { res: { ok: false as const, status: 404, error: "budget_receipts_gmail_disabled" }, expectLoss: false },
        { res: { ok: false as const, status: 401, error: "budget_not_signed_in" }, expectLoss: true },
        { res: { ok: true as const, data: gmailStatus({ grant_status: "revoked", version: 2 }) }, expectLoss: false },
        { res: { ok: true as const, data: gmailStatus({ attention: "authorization", version: 2 }) }, expectLoss: false },
      ]) {
        await act(async () => { root.unmount(); await Promise.resolve(); });
        root = createRoot(host);
        const termClients = fakeClients([receiptSummary()]);
        const termStatusMock = vi.fn()
          .mockResolvedValueOnce({ ok: true as const, data: gmailStatus({ sync_phase: "idle", version: 1 }) })
          .mockResolvedValueOnce(terminal.res);
        termClients.rApi.receiptsGmailStatus = termStatusMock;
        termClients.rApi.receiptsGmailSync = vi.fn(() => ok({ ok: true as const, sync_phase: "idle" as const, version: 2 }));
        const accessLoss = vi.fn((result: { ok: boolean; status?: number; error?: string }) =>
          !result.ok && (result.status === 401 || result.status === 403 || result.error === "budget_disabled"));
        await renderReceipts(termClients, { locale: "en", onAccessLoss: accessLoss });
        accessLoss.mockClear();
        await click(button("Retry parsing"));
        expect(document.body.textContent).toContain("Re-parsing queued.");
        await act(async () => { vi.advanceTimersByTime(15_000); await Promise.resolve(); });
        expect(document.body.textContent).not.toContain("Re-parsing queued.");
        expect(document.body.textContent).toContain("Synthetic Grocery");
        if (terminal.expectLoss) {
          expect(accessLoss).toHaveBeenCalledWith(terminal.res);
          expect(accessLoss).toHaveReturnedWith(true);
        } else {
          expect(accessLoss).not.toHaveReturnedWith(true);
        }
        const callsAfterTerminal = termStatusMock.mock.calls.length;
        await act(async () => { vi.advanceTimersByTime(30_000); await Promise.resolve(); });
        expect(termStatusMock).toHaveBeenCalledTimes(callsAfterTerminal);
      }

      await act(async () => { root.unmount(); await Promise.resolve(); });
      root = createRoot(host);
      const deadlineClients = fakeClients([receiptSummary()]);
      const deadlineStatusMock = vi.fn()
        .mockResolvedValueOnce({ ok: true as const, data: gmailStatus({ sync_phase: "idle", version: 1 }) })
        .mockResolvedValue({ ok: false as const, status: 503, error: "budget_http_503" });
      deadlineClients.rApi.receiptsGmailStatus = deadlineStatusMock;
      deadlineClients.rApi.receiptsGmailSync = vi.fn(() => ok({ ok: true as const, sync_phase: "idle" as const, version: 2 }));
      await renderReceipts(deadlineClients, { locale: "en" });
      await click(button("Retry parsing"));
      for (let i = 0; i < 20; i++) {
        await act(async () => { vi.advanceTimersByTime(15_000); await Promise.resolve(); });
      }
      expect(document.body.textContent).not.toContain("Re-parsing queued.");
      expect(button("Retry parsing").disabled).toBe(false);
      const callsAtDeadline = deadlineStatusMock.mock.calls.length;
      await act(async () => { vi.advanceTimersByTime(30_000); await Promise.resolve(); });
      expect(deadlineStatusMock).toHaveBeenCalledTimes(callsAtDeadline);
    } finally {
      vi.useRealTimers();
    }
  });

  it("hides Gmail retry parsing silently on sync 404 without leaving an alert", async () => {
    const goneClients = fakeClients([receiptSummary()]);
    goneClients.rApi.receiptsGmailStatus = vi.fn(() => ok({
      enabled: true, configured: true, grant_status: "active" as const, grant_generation: 1, version: 1,
      sync_phase: "idle" as const, attention: null, last_sync_at: 1_700_000_000, next_sync_at: 1_700_003_600,
      backoff_until: 0, failures: 0, last_http_status: null, last_error: null, pending_imported_count: 1,
      batch_processed_count: 0, parse_failed_reasons: { other: 1 },
      google_revoke_url: "https://myaccount.google.com/linkedapps" as const,
      google_revoke_affects_calendar_sync: true as const,
    }));
    goneClients.rApi.receiptsGmailSync = vi.fn().mockResolvedValueOnce({
      ok: false as const, status: 404, error: "budget_receipts_gmail_disabled",
    });
    await renderReceipts(goneClients, { locale: "en" });
    await click(button("Retry parsing"));
    expect([...document.querySelectorAll("button")].some((b) => b.textContent === "Retry parsing")).toBe(false);
    expect(document.body.textContent).not.toContain("Could not queue Gmail re-parsing.");
  });
});
