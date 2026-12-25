import { useEffect, useMemo, useRef, useState } from "react";
import type { BudgetResult } from "../api";
import type { ReceiptsApi } from "../receipts_api";
import type { ReceiptSummary } from "../receipts_model";
import { transactionRowKey } from "./model";
import type { AnalyticsTransaction } from "./model";

/** Fits the size limit of a request also with long references. */
const ROW_KEYS_PER_REQUEST = 100;

type ReceiptsList = ReceiptsApi["receiptsList"];
type DocumentIndex = ReadonlyMap<string, readonly ReceiptSummary[]>;
type RowIdentity = [accountId: string, entryReference: string];

export interface TransactionDocuments {
  state: "loading" | "ready" | "unavailable";
  byRow: DocumentIndex;
}

const NO_DOCUMENTS: DocumentIndex = new Map();
const ENTRY_DIGEST = /^[0-9a-f]{64}$/;

/** Reads the receipts linked to these entries, or all linked ones without `rowKeys`. */
async function readLinkedReceipts(
  read: ReceiptsList, active: () => boolean, rowKeys?: string[],
): Promise<BudgetResult<ReceiptSummary[]> | null> {
  const receipts: ReceiptSummary[] = [];
  const seenReceipts = new Set<string>();
  const seenCursors = new Set<string>();
  let cursor: string | null = null;
  do {
    const result = await read({
      linked: true, limit: 200, ...(rowKeys === undefined ? {} : { row_keys: rowKeys }), ...(cursor === null ? {} : { cursor }),
    });
    if (!active()) return null;
    if (!result.ok) return result;

    for (const receipt of result.data.receipts) {
      // Missing identifiers can mean that match permission changed during this load.
      if (!receipt.linked || !receipt.linked_account_id || !receipt.linked_entry_ref
          || !ENTRY_DIGEST.test(receipt.linked_entry_ref) || seenReceipts.has(receipt.receipt_id)) return null;
      seenReceipts.add(receipt.receipt_id);
      receipts.push(receipt);
    }

    cursor = result.data.next_cursor;
    if (cursor !== null) {
      if (seenCursors.has(cursor)) return null;
      seenCursors.add(cursor);
    }
  } while (cursor !== null);
  return { ok: true, data: receipts };
}

/** Receipts by entry, for the entries asked for so far. */
class LinkedReceipts {
  private readonly asked = new Set<string>();
  private readonly found = new Map<string, ReceiptSummary>();
  private readonly read: ReceiptsList;
  private readonly parts: Promise<boolean>[] = [];
  private everything: Promise<boolean> | null = null;
  active = true;

  constructor(read: ReceiptsList) { this.read = read; }

  /** Asks for the entries that weren't asked for yet, and waits for all of them. False if something can't be read. */
  async load(rowKeys: string[]): Promise<boolean> {
    const missing = this.everything === null ? rowKeys.filter((key) => !this.asked.has(key)) : [];
    for (const key of missing) this.asked.add(key);
    for (let start = 0; start < missing.length; start += ROW_KEYS_PER_REQUEST) {
      this.parts.push(this.readPart(missing.slice(start, start + ROW_KEYS_PER_REQUEST)));
    }
    return (await Promise.all(this.parts)).every(Boolean);
  }

  index(): DocumentIndex {
    const records = new Map<string, ReceiptSummary[]>();
    for (const receipt of this.found.values()) {
      const key = `${receipt.linked_account_id ?? ""}/${receipt.linked_entry_ref ?? ""}`;
      const existing = records.get(key);
      if (existing === undefined) records.set(key, [receipt]);
      else existing.push(receipt);
    }
    return records;
  }

  private async readPart(rowKeys?: string[]): Promise<boolean> {
    const result = await readLinkedReceipts(this.read, () => this.active, rowKeys);
    if (result === null) return false;
    if (result.ok) {
      for (const receipt of result.data) this.found.set(receipt.receipt_id, receipt);
      return true;
    }
    if (rowKeys === undefined || (result.status !== 400 && result.status !== 413)) return false;
    // An older server can't filter by entry, and references can be too long together. So read all linked receipts once.
    this.everything ??= this.readPart();
    return this.everything;
  }
}

async function matchRows(
  index: DocumentIndex, rows: RowIdentity[], subtle: SubtleCrypto, hashes: Map<string, Promise<string>>,
): Promise<DocumentIndex> {
  const encoder = new TextEncoder();
  const matches = await Promise.all(rows.map(async ([account, reference]) => {
    // The receipts API exposes SHA-256 of the exact UTF-8 provider reference.
    let hash = hashes.get(reference);
    if (hash === undefined) {
      hash = subtle.digest("SHA-256", encoder.encode(reference)).then((bytes) =>
        Array.from(new Uint8Array(bytes), (byte) => byte.toString(16).padStart(2, "0")).join(""));
      hashes.set(reference, hash);
    }
    const digest = await hash;
    const documents = index.get(transactionRowKey({ account_id: account, entry_reference: digest }));
    const key = transactionRowKey({ account_id: account, entry_reference: reference });
    return [key, documents] as const;
  }));
  const byRow = new Map<string, readonly ReceiptSummary[]>();
  for (const [key, documents] of matches) {
    if (documents !== undefined) byRow.set(key, documents);
  }
  return byRow;
}

export function useTransactionDocuments(
  receiptsList: ReceiptsList | undefined, rows: readonly AnalyticsTransaction[], revision: number,
): TransactionDocuments {
  // SubtleCrypto is absent outside secure contexts.
  const browserCrypto = globalThis.crypto as Partial<Crypto> | undefined;
  const subtle = browserCrypto?.subtle;
  const enabled = receiptsList !== undefined && subtle !== undefined;
  const hasRows = rows.length > 0;
  // A row's annotation can change without changing the transaction's identity.
  const rowIdentities = JSON.stringify(rows.map(({ account_id, entry_reference }) => [account_id, entry_reference]));
  const linked = useMemo(() => enabled ? { receipts: new LinkedReceipts(receiptsList), revision } : null,
    [enabled, receiptsList, revision]);
  const [listing, setListing] = useState<{
    linked: typeof linked; rows: string; index: DocumentIndex | null;
  } | null>(null);

  useEffect(() => {
    if (linked === null) return undefined;
    linked.receipts.active = true;
    return () => { linked.receipts.active = false; };
  }, [linked]);

  useEffect(() => {
    if (linked === null || !hasRows) return undefined;
    let active = true;
    const finish = (index: DocumentIndex | null) => { if (active) setListing({ linked, rows: rowIdentities, index }); };
    const keys = (JSON.parse(rowIdentities) as RowIdentity[]).map(([account_id, entry_reference]) =>
      transactionRowKey({ account_id, entry_reference }));
    void linked.receipts.load(keys).then((complete) => { finish(complete ? linked.receipts.index() : null); },
      () => { finish(null); });
    return () => { active = false; };
  }, [hasRows, linked, rowIdentities]);

  const index = listing?.linked === linked && listing.rows === rowIdentities ? listing.index : undefined;
  const [matches, setMatches] = useState<{ index: DocumentIndex; rows: string; byRow: DocumentIndex | null } | null>(null);
  const digestCache = useRef<{ subtle: SubtleCrypto; hashes: Map<string, Promise<string>> } | null>(null);

  useEffect(() => {
    if (index === undefined || index === null || subtle === undefined) return undefined;
    if (digestCache.current?.subtle !== subtle) digestCache.current = { subtle, hashes: new Map() };
    let active = true;
    const finish = (byRow: DocumentIndex | null) => { if (active) setMatches({ index, rows: rowIdentities, byRow }); };
    void matchRows(index, JSON.parse(rowIdentities) as RowIdentity[], subtle, digestCache.current.hashes)
      .then(finish, () => { finish(null); });
    return () => { active = false; };
  }, [index, rowIdentities, subtle]);

  if (!enabled || index === null) return { state: "unavailable", byRow: NO_DOCUMENTS };
  if (!hasRows) return { state: "ready", byRow: NO_DOCUMENTS };
  if (matches?.index !== index || matches?.rows !== rowIdentities) {
    return { state: "loading", byRow: NO_DOCUMENTS };
  }
  return matches.byRow === null ? { state: "unavailable", byRow: NO_DOCUMENTS } : { state: "ready", byRow: matches.byRow };
}
