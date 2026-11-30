# Gmail PDF documents beyond issuer templates (receipts v1f-pdf)

This design describes the configured-sender PDF import introduced in contract
0.56.0. For the current sender policy and setup, see [Gmail receipt import](DEPLOY.md#gmail-receipt-import).

## Why

The original PDF importer matched against fixed issuer templates in
`gmail_invoice.py`. The generic parser also covers invoices and receipts from
senders without a template.

| family | approx. count | shape |
|---|---|---|
| Polish VAT invoice (grocery delivery, ride-hailing, utilities, shops) | ~150 | `Faktura VAT nr X`, `Sprzedawca:`, `NIP:`, `Data wystawienia:`, `Termin płatności:`, `Suma:` / `Wartość brutto` / `Kwota brutto` / `Kwota do zapłaty`, `Zapłacono` |
| Stripe-style SaaS invoice/receipt (AI and dev-tool vendors) | ~85 | `Invoice number X`, `Receipt number X`, `Date of issue`, `Date due`, `Total €X`, `Amount due $X USD`, `Amount paid $X`, `Bill to` |
| cloud billing (hosting, office suite) | ~25 | `Invoice number: X` or `Billing Number X`, `Date of issue:` or `Document Date dd/mm/yyyy`, `Total due $X` or `Total Amount EUR X` |
| tickets and bookings | ~20 | out of scope for v1f-pdf (later) |
| bank statements, medical documents, newsletters | many | **must not import** |

The owner's rule from v1f still applies. A payment-gateway email is evidence, and the shop's own document is the purchase document. v1f-pdf supplies those documents, so gateway rows can attach to them.

## Scope

In scope:
- a generic labelled extractor for PDF invoices and receipts from **trusted document senders**;
- deduplication of invoice + receipt pairs;
- evidence attachment, re-using v1f.

Out of scope:
- tickets and bookings;
- FX conversion (store the original currency, as v1e does);
- OCR of image-only PDFs. Empty text stays as today: no import, reason `pdf_no_text`.

## Trust: which senders' PDFs are read

- A new optional Gmail config key `document_senders`: `[{"sender": "@vendor.example.test", "merchant": "Vendor"}]`. It uses the same grammar and validation as `payment_senders`, with at most 200 entries.
- A sender may appear in both `payment_senders` and `document_senders`. The email body goes through the payment path and the PDF parts through the document path. A sender listed in `sender_allowlist` (issuer templates) may also be a document sender. The issuer template is tried first, and the generic extractor runs only when no template matches.
- The configured-sender path matches these rules. The default sender policy
  also scans for purchase documents from other senders and requires bank
  corroboration before listing those documents as receipts.
- Forwards (spouse/owner) follow v1f.2: the inner sender must match a `document_senders` rule.

## Extraction (`gmail_document.py`, new)

`extract_document(text, *, merchant) -> ImportedDocument | None`. It works on the PDF text rendered by the existing sidecar.

### 1. Reject (return None)

- The text matches statement, medical or newsletter markers: `wyciąg`, `zestawienie operacji`, `statement of account`, `historia rachunku`, `skierowanie`, `recepta`, `e-zwolnienie`, `wynik badania`.
- The text has no document marker: `faktura`, `invoice`, `receipt`, `rachunek`, `paragon`.
- It is a correction or credit note (`korekta`, `credit note`, `faktura korygująca`). That is a later scope, the same as v1e.

### 2. Kind

- `document_kind="invoice"` unless the PDF is a receipt.
- A receipt has a `Receipt number` / `Paragon` label, or `Amount paid` / `Zapłacono` with no amount due, and becomes `document_kind="receipt"`.

### 3. Fields

All fields are labelled. Values appear on the same line or the next non-empty line, using v1e's `_following_values` semantics.

- **Number:**
  - `Faktura( VAT)? nr`, `Numer faktury:`, `Invoice number:?`, `Billing Number`, `Receipt number`;
  - when both an invoice number and a receipt number exist, keep the invoice number and set the `receipt_number` provenance;
  - at most 64 characters, stored as `invoice_number`.
- **Issue date:**
  - `Data wystawienia( faktury)?:?`, `Data faktury`, `Date of issue:?`, `Document Date`;
  - formats `YYYY-MM-DD`, `DD.MM.YYYY`, `DD/MM/YYYY` (Document Date is day-first), `Month D, YYYY`;
  - reuse v1e `_parse_date` and add `DD/MM/YYYY`.
- **Due date:** `Termin płatności:?`, `Date due`, `Payment due on:?`, stored as `due_date`.
- **Total (gross), first match wins, by priority:**
  1. `Kwota do zapłaty`, `Do zapłaty`, `Amount due`, `Total due`;
  2. `Suma:` (the line after a VAT table), `Wartość brutto`, `Kwota brutto`, `Total Amount`, `Total`;
  3. `Zapłacono`, `Amount paid`.
  - Reuse v1e's `_parse_amount` and its currency symbols: `zł`, `PLN`, `€`, `EUR`, `$`, `USD`, `GBP`.
  - Reject when the same priority level yields conflicting totals.
  - Never use `netto`/`net`/`Subtotal`/`excluding tax`/`Podatek`/`VAT` lines.
- **Seller:**
  - the `Sprzedawca:` value, `Faktura wystawiona przez`, or `From` / the first non-empty line for Stripe-style documents;
  - otherwise the configured `merchant`.
- **Seller NIP:**
  - `NIP:` directly under or after the seller block. It must pass `valid_nip`. A buyer NIP after `Nabywca:`/`NABYWCA:`/`Bill to` must not be taken.
  - EU VAT ids (`VAT ID`, `Nr VAT`, `IE…`, `CHE…`) are not NIPs and are ignored.
- **Paid flag:** `Zapłacono`, `Amount paid`, `Payment history`, or `Płatność kartą` present. Store it in provenance; it is used for matching later.

The receipt date is the issue date. The email date is only a cross-check: if the issue date is more than 400 days before or 7 days after the email date, reject.

## Storage

- `BudgetReceipt`:
  - `document_kind` invoice or receipt;
  - `status="imported"`, `source_kind="attachment"`;
  - `raw_shop_name` = seller and `raw_nip` = seller NIP;
  - `receipt_date`, `due_date`, `invoice_number`, `total_amount`, `currency`;
  - one `other` line carrying the total (as v1e does).
- **No new columns.** If the implementer finds one strictly necessary, ask the operator, who assigns the migration number. 0033 and 0034 may be taken by parallel PRs.
- **Dedupe:**
  - the RFC Message-ID first (existing);
  - then the same owner + seller key (`_payee_key`) + HMAC of the `invoice_number` (new AppMeta provenance, `budget_gmail_document_number:<receipt_id>`) = duplicate;
  - conservative rollout rule: a matching number HMAC for the same owner but a different seller is withheld with `multiple_documents`, rather than importing a second row. This can reject unrelated sellers' colliding local invoice numbers; it is an intentional release limitation;
  - a Stripe-style "Receipt" PDF for an invoice number already imported marks that row paid (provenance only) and is `skipped_duplicate`. The reverse order works too: the invoice arrives after the receipt and becomes skipped_duplicate, with the paid flag kept.
  - A single email with two PDFs for the same number (invoice + receipt) produces ONE receipt row.
- **Evidence:** a newly imported document runs v1f's reverse attachment (`_attach_gateway_for_document`), so an already-imported gateway row for the same purchase attaches to it. The v1f rules are unchanged: exactly one candidate, never re-point confirmed rows.
- **Cap:** strict sender authentication includes these documents in the
  200 pending-import cap. The default sender policy continues processing past
  that threshold. [Gmail sync quotas](BUDGET_RECEIPTS.md#134-quota-resumable-sync-hmac-dedupe-and-sandboxed-worker)

## Contract

`document_kind` includes `receipt` and `invoice`. On
`GET /api/budget/receipts/gmail-status`, contract 0.56.0 added
`pdf_no_text` and `multiple_documents` diagnostics. Contract 0.66.0 added
`worker_crash` and `discovery_pdf_too_large`. Older negotiated versions group
`worker_crash` under `worker_rejected` and the other unavailable diagnostics
under `other`. [OpenAPI 0.71.0](api/openapi.json)

## Tests (synthetic only: fake sellers, NIPs that pass the checksum but are fake, *.example.test)

Fixtures go in `tests/fixtures/gmail/documents/*.txt` as rendered PDF text. At minimum:
1. a Polish VAT invoice with a full VAT table, where `Suma:` is the gross total and `Zapłacono` is present, plus seller and buyer NIPs, of which only the seller's is taken;
2. a Polish ride receipt-invoice, `Kwota brutto X zł` / `Płatność kartą kredytową X zł`, with the issue date in `D.MM.YYYY, HH:MM`;
3. a utility settlement invoice, `Kwota do zapłaty X zł`, `Termin płatności`, with several `netto` lines that must be ignored;
4. a Stripe-style invoice in EUR, with `Subtotal`, `Total excluding tax`, a `VAT - Poland 23% on €X` line and `Total €Y` → total Y;
5. a Stripe-style receipt for the same invoice number in another email → one row, receipt flagged paid. Then the reverse order.
6. a Stripe-style invoice in USD, with `Amount due $X USD` and `Date due`;
7. a cloud invoice, `Invoice number: X`, `Date of issue: November 3, 2026`, `Total due $X`;
8. an office-suite invoice, `Billing Number`, `Document Date 03/11/2026` (day-first), `Total Amount EUR X`;
9. rejects: a bank statement, a medical document, a newsletter PDF with prices, a credit note, conflicting totals, and a sender not in `document_senders`;
10. a gateway email (v1f P24 paid, total = invoice + fee) imported before the PDF invoice → it attaches after the invoice import, in both orders;
11. config validation for `document_senders`: grammar, duplicates, the 200 limit, coexistence with `payment_senders`/`sender_allowlist`;
12. a forwarded document (v1f.2 path) from a document sender.

Coverage must be 100% line+branch.

## Operator validation (holzera, not CI)

The operator re-runs the PDF survey against the branch and reports aggregates only: per sender family, how many imported, rejected and deduplicated, and how many gateway rows attached. The operator then adds `document_senders` to the prod config.

## Implementation notes

A matching document sender's PDF takes precedence over its payment body, including for gateway senders; if no PDF yields a document the existing body path applies. PDFs with different document numbers fail closed with `multiple_documents`; empty rendered PDFs report `pdf_no_text`. These diagnostics extend the Gmail status contract in 0.56.0 and are folded into `other` for older clients. Document-number provenance contains keyed number and receipt-number digests, the seller key and paid flag, and follows Gmail provenance retention. Extraction fails closed when the issue date is absent or seller names conflict or exceed the existing 128-character receipt limit.

The labelled extractor recognizes `Do zapłaty razem` and `Razem do zapłaty` at the highest total priority, followed by due, gross and paid totals. Zero due marks the document paid and falls through to a positive gross or paid total; accepted totals are at most 1,000,000 in the document currency. Vertical VAT summaries use the gross column or final amount, and excluded net/tax values remain excluded when wrapped. `Date issued`, `Date paid`, settlement-number headings, labelled currencies and inline seller/NIP layouts are supported. Buyer markers close the seller block; receipt identifiers are retained as HMAC provenance, including receipt-only documents; they are not written as plaintext invoice numbers. Invoice-number values retain the existing privacy gate. Paid invoices remain invoices. Nested forwards require manual review; matching PDFs must agree on seller, amount and currency, and invoice fields take precedence. Empty PDFs are counted as a diagnostic even when the payment body is used as fallback. Confirmed owner-edited receipts are not overwritten when a later invoice arrives.

Bare labels followed by another field or known table header are ignored. A `Billing Number` is also a document marker; generic headings such as `Billing Summary` are not seller names. EU VAT identifiers are ignored when choosing the seller NIP. An unsafe or overlong implicit seller heading falls back to the configured merchant. A trusted issuer template without an issue date is reused by the existing invoice path after checking the other PDF parts; generic document extraction still requires an issue date.

`Date paid` is payment provenance, separate from the issue date. A later payment date does not conflict with `Date of issue` or `Date issued`, and marks the document paid. A receipt without an issue-date label may use its labelled payment date as its receipt date; an invoice still requires an issue date. Invalid or conflicting payment dates reject.

A validated `Receipt number` identifies a receipt even without a standalone receipt heading. Explicit `From: Seller` fields are accepted alongside bare `From` labels, with the buyer boundary retained. When an imported receipt is promoted by a matching invoice, the validated invoice number and issue date take precedence along with its due date and seller NIP; confirmed owner-edited rows keep their fields.

Promotion revalidates imported gateway evidence already attached to the imported document before reverse attachment, so an obsolete date-window match is removed; confirmed gateway rows retain their links. Within one email, matching PDFs of the same kind with conflicting known issue dates report `multiple_documents`. A known invoice date takes precedence over a missing invoice date, while a receipt payment date never fills an invoice issue date. An allowed undated issuer template retains its existing undated import behavior in either attachment order.

Known issue dates are tracked per document kind across every accepted PDF, including parts that are not chosen as the representative. A vetted mixed bundle of an allowed undated issuer template and its matching receipt retains merged number/paid provenance for cross-message deduplication, while the invoice issue date remains absent. A standalone undated template still uses the existing legacy route.
