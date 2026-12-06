// Owner-private payslips view. Payslip values live only in component memory. Parsed values
// are an advisory draft: the owner checks every field in the confirm form, and nothing is stored as
// confirmed or linked to a bank credit without an explicit click.
import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import type { ChangeEvent, KeyboardEvent as ReactKeyboardEvent, ReactNode } from "react";
import { t } from "../i18n";
import { accountLabel, formatAmount, when } from "./model";
import type { BudgetAccount } from "./model";
import type { PayslipsApi } from "./payslips_api";
import {
  PAYSLIP_COMPONENT_CODES,
  PAYSLIP_COMPONENT_KEYS,
  PAYSLIP_FIELD_KEYS,
  PAYSLIP_PAGE_LIMIT,
  PAYSLIP_PDF_MAX_BYTES,
  PAYSLIP_PDF_MAX_MB,
  PAYSLIP_PDF_MAX_PAGES,
  PAYSLIP_STATUS_KEYS,
  PAYSLIP_TEXT_MAX_CHARS,
  buildConfirmRequest,
  createDraftReviewStore,
  editFormField,
  formFromDetail,
  formFromDraft,
  formatDay,
  formatPeriod,
  nextComponentCode,
  payslipErrorKey,
  readFileBase64,
} from "./payslips_model";
import type {
  DraftReviewStore,
  PayslipComponentCode,
  PayslipDetail,
  PayslipField,
  PayslipForm,
  PayslipLinkCandidate,
  PayslipLinkCandidatesResult,
  PayslipSummary,
} from "./payslips_model";
import "./payslips.css";

type Failure = { ok: false; status: number; error: string };
type AccessResult = { ok: boolean; status?: number; error?: string };
type Notice = { tone: "ok" | "error"; text: string } | null;
/** Turns a failed result into a localized message, or null when the parent took the access loss. */
type Fail = (result: Failure) => string | null;

const CURRENCY = "PLN";
const CONFLICT = "budget_payslip_conflict";
const STALE_LINK = "budget_payslip_stale_link";
const NOT_FOUND = "budget_payslip_not_found";

export interface PayslipsViewProps {
  api: PayslipsApi;
  accounts: readonly BudgetAccount[];
  locale: string;
  /** Parse warnings of this session's drafts, so a reopened draft shows them again. */
  draftReviews?: DraftReviewStore;
  /** Bumped by the parent's reload; the list is read again. */
  revision?: number;
  /** The parent's access barrier: true when the result ended this view's access. */
  onAccessLoss: (result: AccessResult) => boolean;
}

function useAlive() {
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, []);
  return alive;
}

function money(amount: string | null | undefined, locale: string): string {
  return amount === null || amount === undefined ? t("budget.monthBudget.noValue") : formatAmount(amount, CURRENCY, locale);
}

function periodTitle(period: string | null, locale: string): string {
  return formatPeriod(period, locale) ?? t("budget.payslips.noPeriod");
}

function accountName(accounts: readonly BudgetAccount[], accountId: string): string | null {
  const found = accounts.find((item) => item.id === accountId);
  if (found === undefined) return null;
  const siblings = accounts.filter((item) => item.connection === found.connection);
  return accountLabel(found, siblings.indexOf(found), t("budget.main.account"));
}

function NoticeLine({ notice }: { notice: Notice }) {
  if (notice === null) return null;
  return notice.tone === "error"
    ? <p className="budget-notice" role="alert">{notice.text}</p>
    : <p className="budget-status" role="status">{notice.text}</p>;
}

function Dialog({ label, busy, onClose, children }: { label: string; busy: boolean; onClose: () => void; children: ReactNode }) {
  const closeRef = useRef<HTMLButtonElement>(null);
  useEffect(() => { closeRef.current?.focus(); }, []);
  const onKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (event.key === "Escape" && !busy) {
      event.stopPropagation();
      onClose();
    }
  };
  return (
    <div className="modal-overlay budget-payslip-overlay" onKeyDown={onKeyDown}
      onClick={(event) => { if (event.target === event.currentTarget && !busy) onClose(); }}>
      <div className="modal-card budget-payslip-dialog" role="dialog" aria-modal="true" aria-label={label}>
        <header className="budget-payslip-dialog-head">
          <h3>{label}</h3>
          <button ref={closeRef} type="button" disabled={busy} onClick={onClose}>{t("budget.main.close")}</button>
        </header>
        {children}
      </div>
    </div>
  );
}

export function PayslipsView({ api, accounts, locale, draftReviews, revision = 0, onAccessLoss }: PayslipsViewProps) {
  const alive = useAlive();
  const [ownReviews] = useState(createDraftReviewStore);
  const reviews = draftReviews ?? ownReviews;
  const [rows, setRows] = useState<PayslipSummary[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [listState, setListState] = useState<"loading" | "ready" | "error">("loading");
  const [loadingMore, setLoadingMore] = useState(false);
  const [notice, setNotice] = useState<Notice>(null);
  const [adding, setAdding] = useState(false);
  const [form, setForm] = useState<PayslipForm | null>(null);
  const [openId, setOpenId] = useState<string | null>(null);
  const [detailRevision, setDetailRevision] = useState(0);
  const listToken = useRef(0);

  const fail = useCallback<Fail>((result) => {
    if (onAccessLoss(result)) return null;
    return t(payslipErrorKey(result.error), { max: String(PAYSLIP_PDF_MAX_PAGES) });
  }, [onAccessLoss]);

  const loadList = useCallback(async () => {
    const token = ++listToken.current;
    const result = await api.payslipsList({ limit: PAYSLIP_PAGE_LIMIT });
    if (!alive.current || token !== listToken.current) return;
    if (!result.ok) {
      const message = fail(result);
      if (message !== null) {
        setListState("error");
        setNotice({ tone: "error", text: message });
      }
      return;
    }
    setRows(result.data.payslips);
    setCursor(result.data.next_cursor);
    setListState("ready");
  }, [api, fail, alive]);

  useEffect(() => { void loadList(); }, [loadList, revision]);

  const loadMore = async () => {
    if (cursor === null) return;
    const token = listToken.current;
    setLoadingMore(true);
    const result = await api.payslipsList({ limit: PAYSLIP_PAGE_LIMIT, cursor });
    if (!alive.current) return;
    setLoadingMore(false);
    if (token !== listToken.current) return;
    if (!result.ok) {
      const message = fail(result);
      if (message !== null) setNotice({ tone: "error", text: message });
      return;
    }
    setRows((current) => [...current, ...result.data.payslips.filter((row) => !current.some((item) => item.id === row.id))]);
    setCursor(result.data.next_cursor);
  };

  const openDetail = (payslipId: string) => {
    setOpenId(payslipId);
    setDetailRevision((current) => current + 1);
  };

  return (
    <section className="budget-payslips" aria-labelledby="budget-payslips-title">
      <header className="budget-payslips-head">
        <div>
          <h3 id="budget-payslips-title">{t("budget.payslips.title")}</h3>
          <p className="budget-muted">{t("budget.payslips.intro")}</p>
        </div>
        <button type="button" className="budget-primary" aria-expanded={adding}
          onClick={() => { setAdding((current) => !current); setNotice(null); }}>
          {t("budget.payslips.add")}
        </button>
      </header>
      <NoticeLine notice={notice} />
      {adding ? (
        <AddPayslip api={api} fail={fail} onDraft={(next) => { reviews.remember(next); setAdding(false); setNotice(null); setForm(next); void loadList(); }} />
      ) : null}
      {listState === "loading" ? <p className="budget-status" role="status">{t("budget.payslips.loading")}</p> : null}
      {listState === "ready" && rows.length === 0 ? <p className="budget-status">{t("budget.payslips.empty")}</p> : null}
      {rows.length > 0 ? (
        <div className="budget-table-wrap">
          <table className="budget-payslips-table">
            <thead>
              <tr>
                <th scope="col">{t("budget.payslips.period")}</th>
                <th scope="col">{t("budget.payslips.net")}</th>
                <th scope="col">{t("budget.payslips.gross")}</th>
                <th scope="col">{t("budget.payslips.statusColumn")}</th>
                <th scope="col">{t("budget.payslips.linkColumn")}</th>
                <th scope="col"><span className="budget-payslip-sr">{t("budget.payslips.open")}</span></th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.id} data-payslip-id={row.id}>
                  <td>{periodTitle(row.pay_period, locale)}</td>
                  <td className="budget-payslip-amount">{money(row.net_amount, locale)}</td>
                  <td className="budget-payslip-amount">{money(row.gross_amount, locale)}</td>
                  <td>
                    <span className={row.status === "draft" ? "budget-warn" : undefined}>{t(PAYSLIP_STATUS_KEYS[row.status])}</span>
                  </td>
                  <td>
                    {row.linked
                      ? <span className="budget-payslip-badge">{t("budget.payslips.linkedBadge")}</span>
                      : <span className="budget-muted">{t("budget.payslips.notLinked")}</span>}
                  </td>
                  <td>
                    <button type="button" onClick={() => { openDetail(row.id); }}>{t("budget.payslips.open")}</button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
      {cursor !== null ? (
        <button type="button" disabled={loadingMore} onClick={() => { void loadMore(); }}>{t("budget.payslips.loadMore")}</button>
      ) : null}
      {form !== null ? (
        <ConfirmDialog key={`${form.payslipId}:${String(form.version)}`} initial={form} api={api} fail={fail} locale={locale}
          onClose={() => { setForm(null); }}
          onConfirmed={(payslip) => {
            reviews.forget(payslip.id);
            setForm(null);
            setNotice({ tone: "ok", text: t("budget.payslips.confirmedNotice") });
            openDetail(payslip.id);
            void loadList();
          }}
          onConflict={(payslipId) => {
            setForm(null);
            setNotice({ tone: "error", text: t("budget.payslips.errors.conflict") });
            openDetail(payslipId);
            void loadList();
          }} />
      ) : null}
      {openId !== null && form === null ? (
        <PayslipDetailDialog key={`${openId}:${String(detailRevision)}`} payslipId={openId} api={api} fail={fail}
          accounts={accounts} locale={locale}
          onClose={() => { setOpenId(null); }}
          onChanged={() => { void loadList(); }}
          onDeleted={() => {
            reviews.forget(openId);
            setOpenId(null);
            setNotice({ tone: "ok", text: t("budget.payslips.deletedNotice") });
            void loadList();
          }}
          onEdit={(detail) => { setForm(formFromDetail(detail, reviews.get(detail.id))); }} />
      ) : null}
    </section>
  );
}

interface AddPayslipProps {
  api: PayslipsApi;
  fail: Fail;
  onDraft: (form: PayslipForm) => void;
}

function AddPayslip({ api, fail, onDraft }: AddPayslipProps) {
  const alive = useAlive();
  const [text, setText] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  const tooLarge = () => t("budget.payslips.pdfTooLargeLocal", { max: String(PAYSLIP_PDF_MAX_MB) });

  const pickFile = (event: ChangeEvent<HTMLInputElement>) => {
    const picked = event.currentTarget.files?.[0] ?? null;
    setError(null);
    if (picked !== null && picked.size > PAYSLIP_PDF_MAX_BYTES) {
      // Refused before any read or upload.
      event.currentTarget.value = "";
      setFile(null);
      setError(tooLarge());
      return;
    }
    setFile(picked);
  };

  const finish = (result: Awaited<ReturnType<PayslipsApi["payslipParseText"]>>) => {
    if (!alive.current) return;
    setBusy(false);
    if (!result.ok) {
      const message = fail(result);
      if (message !== null) setError(message);
      return;
    }
    // The pasted text and the picked file are dropped as soon as the draft exists.
    setText("");
    setFile(null);
    if (fileRef.current !== null) fileRef.current.value = "";
    onDraft(formFromDraft(result.data.draft));
  };

  const parseText = async () => {
    if (text.trim() === "" || busy) return;
    setBusy(true);
    setError(null);
    finish(await api.payslipParseText(text));
  };

  const parsePdf = async () => {
    if (file === null || busy) return;
    if (file.size > PAYSLIP_PDF_MAX_BYTES) {
      setError(tooLarge());
      return;
    }
    setBusy(true);
    setError(null);
    let encoded: string;
    try {
      encoded = await readFileBase64(file);
    } catch {
      if (!alive.current) return;
      setBusy(false);
      setError(t("budget.payslips.pdfReadFailed"));
      return;
    }
    finish(await api.payslipParsePdf(encoded));
  };

  return (
    <section className="budget-payslip-add" aria-labelledby="budget-payslip-add-title" aria-busy={busy}>
      <h4 id="budget-payslip-add-title">{t("budget.payslips.addTitle")}</h4>
      <p className="budget-muted">{t("budget.payslips.privacy")}</p>
      <label className="budget-payslip-field">
        <span>{t("budget.payslips.pasteLabel")}</span>
        <textarea name="payslip_text" rows={8} maxLength={PAYSLIP_TEXT_MAX_CHARS} value={text} disabled={busy}
          autoComplete="off" spellCheck={false}
          onChange={(event) => { setText(event.currentTarget.value); }} />
      </label>
      <div className="budget-actions">
        <button type="button" className="budget-primary" disabled={busy || text.trim() === ""}
          onClick={() => { void parseText(); }}>
          {t("budget.payslips.parseText")}
        </button>
      </div>
      <label className="budget-payslip-field">
        <span>{t("budget.payslips.pdfLabel")}</span>
        <input ref={fileRef} type="file" name="payslip_pdf" accept="application/pdf,.pdf" disabled={busy} onChange={pickFile} />
      </label>
      <div className="budget-actions">
        <button type="button" disabled={busy || file === null} onClick={() => { void parsePdf(); }}>
          {t("budget.payslips.parsePdf")}
        </button>
      </div>
      {busy ? <p className="budget-status" role="status">{t("budget.payslips.parsing")}</p> : null}
      {error === null ? null : <p className="budget-notice" role="alert">{error}</p>}
    </section>
  );
}

interface ConfirmDialogProps {
  initial: PayslipForm;
  api: PayslipsApi;
  fail: Fail;
  locale: string;
  onClose: () => void;
  onConfirmed: (payslip: PayslipDetail) => void;
  onConflict: (payslipId: string) => void;
}

const FIELD_INPUTS: Readonly<Record<PayslipField, { type: string; inputMode?: "decimal" | "numeric" }>> = {
  employer_name: { type: "text" },
  employer_nip: { type: "text", inputMode: "numeric" },
  pay_period: { type: "month" },
  payment_date: { type: "date" },
  gross_amount: { type: "text", inputMode: "decimal" },
  net_amount: { type: "text", inputMode: "decimal" },
  pit_advance: { type: "text", inputMode: "decimal" },
  social_employee: { type: "text", inputMode: "decimal" },
  health: { type: "text", inputMode: "decimal" },
};
const FORM_ORDER: readonly PayslipField[] = [
  "pay_period", "payment_date", "gross_amount", "pit_advance", "social_employee", "health", "net_amount",
  "employer_name", "employer_nip",
];
const REQUIRED: ReadonlySet<PayslipField> = new Set(["pay_period", "gross_amount", "net_amount"]);

function ConfirmDialog({ initial, api, fail, locale, onClose, onConfirmed, onConflict }: ConfirmDialogProps) {
  const alive = useAlive();
  const [form, setForm] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [invalid, setInvalid] = useState<ReadonlySet<PayslipField>>(new Set());
  const [invalidParts, setInvalidParts] = useState<ReadonlySet<number>>(new Set());

  const setComponent = (index: number, change: { code?: PayslipComponentCode; amount?: string }) => {
    setForm((current) => ({
      ...current,
      components: current.components.map((row, at) => (at === index ? { ...row, ...change } : row)),
    }));
  };

  const submit = async () => {
    if (busy) return;
    const built = buildConfirmRequest(form);
    if (!built.ok) {
      if (built.error === "invalidFields") {
        setInvalid(new Set(built.fields));
        setInvalidParts(new Set(built.components));
        const names = [
          ...built.fields.map((name) => t(PAYSLIP_FIELD_KEYS[name])),
          ...(built.components.length > 0 ? [t("budget.payslips.componentAmount")] : []),
        ];
        setError(t("budget.payslips.errors.invalidFields", { fields: names.join(", ") }));
      } else {
        setInvalid(new Set());
        setInvalidParts(new Set());
        setError(t(built.error === "missingRequired" ? "budget.payslips.errors.missingRequired" : "budget.payslips.errors.duplicateComponent"));
      }
      return;
    }
    setInvalid(new Set());
    setInvalidParts(new Set());
    setBusy(true);
    setError(null);
    const result = await api.payslipConfirm(built.request);
    if (!alive.current) return;
    setBusy(false);
    if (result.ok) {
      onConfirmed(result.data.payslip);
      return;
    }
    if (result.status === 409 && result.error === CONFLICT) {
      onConflict(form.payslipId);
      return;
    }
    const message = fail(result);
    if (message !== null) setError(message);
  };

  const nextCode = nextComponentCode(form.components);
  const expires = form.status === "draft" ? when(form.draftExpiresAt, locale) : null;
  return (
    <Dialog label={t("budget.payslips.confirmTitle")} busy={busy} onClose={onClose}>
      <form className="budget-payslip-form" noValidate aria-busy={busy}
        onSubmit={(event) => { event.preventDefault(); void submit(); }}>
        {form.status === "draft" ? <p className="budget-warn" role="note">{t("budget.payslips.advisory")}</p> : null}
        {form.notes.length > 0 ? (
          <ul className="budget-payslip-notes">
            {form.notes.map((key) => <li key={key} className="budget-warn">{t(key)}</li>)}
          </ul>
        ) : null}
        {FORM_ORDER.map((name) => {
          const review = form.review.has(name);
          const spec = FIELD_INPUTS[name];
          return (
            <label key={name} className="budget-payslip-field" data-field={name}
              data-needs-review={review ? "true" : undefined}>
              <span>
                {t(PAYSLIP_FIELD_KEYS[name])}
                {REQUIRED.has(name) ? <small className="budget-muted"> ({t("budget.payslips.requiredHint")})</small> : null}
                {review ? <strong className="budget-payslip-review">{t("budget.payslips.needsReview")}</strong> : null}
              </span>
              <input name={name} type={spec.type} value={form.fields[name]} disabled={busy} autoComplete="off"
                {...(spec.inputMode === undefined ? {} : { inputMode: spec.inputMode })}
                aria-invalid={invalid.has(name) ? "true" : undefined}
                onChange={(event) => { const { value } = event.currentTarget; setForm((current) => editFormField(current, name, value)); }} />
            </label>
          );
        })}
        <fieldset className="budget-payslip-components">
          <legend>{t("budget.payslips.otherDeductions")}</legend>
          {form.components.length === 0 ? <p className="budget-muted">{t("budget.payslips.noComponents")}</p> : null}
          {form.components.map((row, index) => (
            <div key={row.code} className="budget-payslip-component-row">
              <label className="budget-payslip-field">
                <span>{t("budget.payslips.componentType")}</span>
                <select name={`component_code_${String(index)}`} value={row.code} disabled={busy}
                  onChange={(event) => { setComponent(index, { code: event.currentTarget.value as PayslipComponentCode }); }}>
                  {PAYSLIP_COMPONENT_CODES.map((code) => (
                    <option key={code} value={code}
                      disabled={code !== row.code && form.components.some((other) => other.code === code)}>
                      {t(PAYSLIP_COMPONENT_KEYS[code])}
                    </option>
                  ))}
                </select>
              </label>
              <label className="budget-payslip-field">
                <span>{t("budget.payslips.componentAmount")}</span>
                <input name={`component_amount_${String(index)}`} type="text" inputMode="decimal" value={row.amount}
                  disabled={busy} autoComplete="off" aria-invalid={invalidParts.has(index) ? "true" : undefined}
                  onChange={(event) => { setComponent(index, { amount: event.currentTarget.value }); }} />
              </label>
              <button type="button" disabled={busy}
                onClick={() => { setForm((current) => ({ ...current, components: current.components.filter((_, at) => at !== index) })); }}>
                {t("budget.payslips.removeComponent")}
              </button>
            </div>
          ))}
          {nextCode === null ? null : (
            <button type="button" disabled={busy}
              onClick={() => { setForm((current) => ({ ...current, components: [...current.components, { code: nextCode, amount: "" }] })); }}>
              {t("budget.payslips.addComponent")}
            </button>
          )}
        </fieldset>
        {expires === null ? null : <p className="budget-muted">{t("budget.payslips.draftExpires", { when: expires })}</p>}
        {error === null ? null : <p className="budget-notice" role="alert">{error}</p>}
        <div className="budget-actions">
          <button type="submit" className="budget-primary" disabled={busy}>
            {busy ? t("budget.payslips.confirming") : t("budget.payslips.confirmAction")}
          </button>
          <button type="button" disabled={busy} onClick={onClose}>{t("budget.payslips.cancelForm")}</button>
        </div>
      </form>
    </Dialog>
  );
}

interface DetailDialogProps {
  payslipId: string;
  api: PayslipsApi;
  fail: Fail;
  accounts: readonly BudgetAccount[];
  locale: string;
  onClose: () => void;
  onChanged: () => void;
  onDeleted: () => void;
  onEdit: (detail: PayslipDetail) => void;
}

type Busy = null | "delete" | "find" | "link" | "unlink";

function PayslipDetailDialog({ payslipId, api, fail, accounts, locale, onClose, onChanged, onDeleted, onEdit }: DetailDialogProps) {
  const alive = useAlive();
  const [detail, setDetail] = useState<PayslipDetail | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState<Busy>(null);
  const [notice, setNotice] = useState<Notice>(null);
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const [candidates, setCandidates] = useState<PayslipLinkCandidatesResult | null>(null);
  // The parent passes fresh callbacks on every render; reading them through a ref keeps the load stable.
  const changedRef = useRef(onChanged);
  useEffect(() => { changedRef.current = onChanged; }, [onChanged]);

  const load = useCallback(async () => {
    const result = await api.payslipDetail(payslipId);
    if (!alive.current) return;
    if (result.ok) {
      setDetail(result.data.payslip);
      setLoadError(null);
      return;
    }
    const message = fail(result);
    if (message === null) return;
    setDetail(null);
    setLoadError(message);
    if (result.error === NOT_FOUND) changedRef.current();
  }, [api, payslipId, fail, alive]);

  useEffect(() => { void load(); }, [load]);

  // A call (not a property read), so the check is repeated after every await rather than narrowed away.
  const gone = () => !alive.current;

  /** A 409 or a vanished payslip: reload the latest state and say why. */
  const refreshAfter = async (error: string) => {
    setNotice({ tone: "error", text: t(payslipErrorKey(error)) });
    setCandidates(null);
    setConfirmingDelete(false);
    await load();
    if (gone()) return;
    onChanged();
  };

  const findCandidates = async () => {
    setBusy("find");
    setNotice(null);
    const result = await api.payslipLinkCandidates(payslipId);
    if (!alive.current) return;
    setBusy(null);
    if (result.ok) {
      setCandidates(result.data);
      return;
    }
    if (result.status === 409 || result.error === NOT_FOUND) {
      await refreshAfter(result.error);
      return;
    }
    const message = fail(result);
    if (message !== null) setNotice({ tone: "error", text: message });
  };

  const link = async (pick: PayslipLinkCandidate, version: number) => {
    setBusy("link");
    setNotice(null);
    const result = await api.payslipLink({
      payslip_id: payslipId, expected_version: version, account_id: pick.account_id,
      entry_reference: pick.entry_reference, fingerprint: pick.fingerprint,
    });
    if (!alive.current) return;
    setBusy(null);
    if (result.ok) {
      setDetail(result.data.payslip);
      setCandidates(null);
      setNotice({ tone: "ok", text: t("budget.payslips.linkedNotice") });
      onChanged();
      return;
    }
    if (result.status === 409 && result.error === STALE_LINK) {
      // The credit changed or was taken: offer the current candidates instead.
      setNotice({ tone: "error", text: t(payslipErrorKey(STALE_LINK)) });
      const fresh = await api.payslipLinkCandidates(payslipId);
      if (gone()) return;
      setCandidates(fresh.ok ? fresh.data : null);
      await load();
      return;
    }
    if (result.status === 409 || result.error === NOT_FOUND) {
      await refreshAfter(result.error);
      return;
    }
    const message = fail(result);
    if (message !== null) setNotice({ tone: "error", text: message });
  };

  const unlink = async (current: PayslipDetail) => {
    setBusy("unlink");
    setNotice(null);
    const result = await api.payslipUnlink({ payslip_id: current.id, expected_version: current.version });
    if (!alive.current) return;
    setBusy(null);
    if (result.ok) {
      setDetail(result.data.payslip);
      setNotice({ tone: "ok", text: t("budget.payslips.unlinkedNotice") });
      onChanged();
      return;
    }
    if (result.status === 409 || result.error === NOT_FOUND) {
      await refreshAfter(result.error);
      return;
    }
    const message = fail(result);
    if (message !== null) setNotice({ tone: "error", text: message });
  };

  const remove = async (current: PayslipDetail) => {
    setBusy("delete");
    setNotice(null);
    const result = await api.payslipDelete({ payslip_id: current.id, expected_version: current.version });
    if (!alive.current) return;
    setBusy(null);
    if (result.ok) {
      onDeleted();
      return;
    }
    if (result.status === 409 || result.error === NOT_FOUND) {
      await refreshAfter(result.error);
      return;
    }
    setConfirmingDelete(false);
    const message = fail(result);
    if (message !== null) setNotice({ tone: "error", text: message });
  };

  const title = detail?.pay_period == null
    ? t("budget.payslips.detailTitleNoPeriod")
    : t("budget.payslips.detailTitle", { period: periodTitle(detail.pay_period, locale) });
  const linkedAccount = detail?.linked_transaction == null ? null
    : accountName(accounts, detail.linked_transaction.account_id) ?? t("budget.payslips.unknownAccount");

  return (
    <Dialog label={title} busy={busy !== null} onClose={onClose}>
      <NoticeLine notice={notice} />
      {detail === null ? (
        loadError === null
          ? <p className="budget-status" role="status">{t("budget.payslips.loading")}</p>
          : <p className="budget-notice" role="alert">{loadError}</p>
      ) : (
        <div className="budget-payslip-detail" aria-busy={busy !== null}>
          <p>
            <span className={detail.status === "draft" ? "budget-warn" : undefined}>{t(PAYSLIP_STATUS_KEYS[detail.status])}</span>
            {detail.linked ? <span className="budget-payslip-badge">{t("budget.payslips.linkedBadge")}</span> : null}
          </p>
          <dl className="budget-payslip-facts">
            <dt>{t("budget.payslips.paymentDate")}</dt>
            <dd>{formatDay(detail.payment_date, locale) ?? t("budget.monthBudget.noValue")}</dd>
            <dt>{t("budget.payslips.employerName")}</dt>
            <dd>{detail.employer_name ?? t("budget.monthBudget.noValue")}</dd>
            <dt>{t("budget.payslips.employerNip")}</dt>
            <dd>{detail.employer_nip ?? t("budget.monthBudget.noValue")}</dd>
          </dl>
          <h4>{t("budget.payslips.breakdown")}</h4>
          <dl className="budget-payslip-breakdown">
            <dt>{t("budget.payslips.gross")}</dt>
            <dd className="budget-payslip-amount">{money(detail.gross_amount, locale)}</dd>
            <dt>{t("budget.payslips.pitAdvance")}</dt>
            <dd className="budget-payslip-amount">{money(detail.pit_advance, locale)}</dd>
            <dt>{t("budget.payslips.social")}</dt>
            <dd className="budget-payslip-amount">{money(detail.social_employee, locale)}</dd>
            <dt>{t("budget.payslips.health")}</dt>
            <dd className="budget-payslip-amount">{money(detail.health, locale)}</dd>
            {detail.components.map((part) => (
              <Fragment key={part.code}>
                <dt>{t(PAYSLIP_COMPONENT_KEYS[part.code])}</dt>
                <dd className="budget-payslip-amount">{money(part.amount, locale)}</dd>
              </Fragment>
            ))}
            <dt><strong>{t("budget.payslips.net")}</strong></dt>
            <dd className="budget-payslip-amount"><strong>{money(detail.net_amount, locale)}</strong></dd>
          </dl>
          <div className="budget-actions">
            {detail.linked ? null : (
              <button type="button" disabled={busy !== null} onClick={() => { onEdit(detail); }}>
                {detail.status === "draft" ? t("budget.payslips.reviewDraft") : t("budget.payslips.editFigures")}
              </button>
            )}
            <button type="button" disabled={busy !== null} onClick={() => { setConfirmingDelete(true); }}>
              {t("budget.payslips.deleteAction")}
            </button>
          </div>
          {confirmingDelete ? (
            <div className="budget-notice budget-payslip-delete-dialog" role="alertdialog" aria-label={t("budget.payslips.deleteConfirmTitle")}>
              <p><strong>{t("budget.payslips.deleteConfirmTitle")}</strong></p>
              <p className="budget-muted">{t("budget.payslips.deleteConfirmBody")}</p>
              <div className="budget-actions">
                <button type="button" className="budget-primary" disabled={busy !== null} onClick={() => { void remove(detail); }}>
                  {busy === "delete" ? t("budget.payslips.deleting") : t("budget.payslips.deleteConfirmAction")}
                </button>
                <button type="button" disabled={busy !== null} onClick={() => { setConfirmingDelete(false); }}>
                  {t("budget.main.cancel")}
                </button>
              </div>
            </div>
          ) : null}
          <section className="budget-payslip-link" aria-labelledby="budget-payslip-link-title">
            <h4 id="budget-payslip-link-title">{t("budget.payslips.linkTitle")}</h4>
            {detail.status === "draft" ? <p className="budget-muted">{t("budget.payslips.confirmBeforeLink")}</p>
              : detail.linked ? (
                <>
                  <p>{t("budget.payslips.linkedTo", { account: linkedAccount ?? t("budget.payslips.unknownAccount") })}</p>
                  {detail.linked_transaction == null ? null : (
                    <p className="budget-muted">{t("budget.payslips.reference", { reference: detail.linked_transaction.entry_reference })}</p>
                  )}
                  <button type="button" disabled={busy !== null} onClick={() => { void unlink(detail); }}>
                    {busy === "unlink" ? t("budget.payslips.unlinking") : t("budget.payslips.unlinkAction")}
                  </button>
                </>
              ) : (
                <>
                  <button type="button" disabled={busy !== null} onClick={() => { void findCandidates(); }}>
                    {busy === "find" ? t("budget.payslips.searching") : t("budget.payslips.findCredit")}
                  </button>
                  {candidates === null ? null : candidates.candidates.length === 0
                    ? <p className="budget-muted">{t("budget.payslips.noCandidates")}</p>
                    : (
                      <>
                        <p className="budget-muted">{t("budget.payslips.candidatesIntro")}</p>
                        <div className="budget-table-wrap">
                          <table className="budget-payslips-table">
                            <thead>
                              <tr>
                                <th scope="col">{t("budget.payslips.candidateDate")}</th>
                                <th scope="col">{t("budget.payslips.candidateAmount")}</th>
                                <th scope="col">{t("budget.payslips.candidateAccount")}</th>
                                <th scope="col"><span className="budget-payslip-sr">{t("budget.payslips.linkAction")}</span></th>
                              </tr>
                            </thead>
                            <tbody>
                              {candidates.candidates.map((pick) => (
                                <tr key={`${pick.account_id}:${pick.entry_reference}`}>
                                  <td>{formatDay(pick.booking_date, locale)}</td>
                                  <td className="budget-payslip-amount">{formatAmount(pick.amount, pick.currency, locale)}</td>
                                  <td>{pick.account_label ?? accountName(accounts, pick.account_id) ?? t("budget.payslips.unknownAccount")}</td>
                                  <td>
                                    <button type="button" disabled={busy !== null}
                                      onClick={() => { void link(pick, candidates.version); }}>
                                      {busy === "link" ? t("budget.payslips.linking") : t("budget.payslips.linkAction")}
                                    </button>
                                  </td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      </>
                    )}
                </>
              )}
          </section>
        </div>
      )}
    </Dialog>
  );
}
