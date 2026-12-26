import { useCallback, useEffect, useRef, useState } from "react";
import { t } from "../i18n";
import type { BudgetApi, BudgetResult, ReceiptDevice, ReceiptPair } from "./api";
import { qrMatrix } from "./qr";
import { StatusLine } from "./status_line";

type DeviceApi = Pick<BudgetApi, "receiptDevices" | "pairReceiptDevice" | "cancelReceiptPairCode" | "revokeReceiptDevice">;
type AccessBarrier = (result: { ok: boolean; status?: number; error?: string }, listing?: boolean) => boolean;

function formatExpiry(expiresAt: number, now: number, locale: string): string {
  const expiry = new Date(expiresAt);
  const today = new Date(now);
  const sameDay = expiry.getFullYear() === today.getFullYear() && expiry.getMonth() === today.getMonth()
    && expiry.getDate() === today.getDate();
  const date = sameDay ? {} : { day: "numeric", month: "short", year: "numeric" } as const;
  return new Intl.DateTimeFormat(locale, { ...date, hour: "2-digit", minute: "2-digit" }).format(expiry);
}

function formatCountdown(expiresAt: number, now: number): string {
  const seconds = Math.max(0, Math.ceil((expiresAt - now) / 1000));
  return `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
}

function QrCode({ payload, label, unavailable }: { payload: string; label: string; unavailable: string }) {
  const matrix = qrMatrix(payload);
  if (matrix === null) return <p className="budget-muted">{unavailable}</p>;
  const size = matrix.length;
  const rects = matrix.flatMap((row, y) => row.flatMap((on, x) => (
    on ? <rect key={`${String(x)}-${String(y)}`} x={x} y={y} width={1} height={1} /> : []
  )));
  return (
    <svg className="budget-qr" role="img" aria-label={label} viewBox={`-4 -4 ${String(size + 8)} ${String(size + 8)}`}
      shapeRendering="crispEdges">
      <rect x={-4} y={-4} width={size + 8} height={size + 8} fill="#fff" />
      <g fill="#111">{rects}</g>
    </svg>
  );
}

export function LoginQr({ api, onAccessLoss }: {
  api: Pick<BudgetApi, "authFeatures" | "issueQrLoginCode">; onAccessLoss: AccessBarrier;
}) {
  const origin = window.location.origin;
  const [available, setAvailable] = useState(false);
  const [payload, setPayload] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const generation = useRef(0);

  useEffect(() => {
    const current = ++generation.current;
    void api.authFeatures().then((result) => {
      if (generation.current !== current) return;
      setAvailable(result.ok && result.data.auth_contract >= 2 && result.data.qr_origin === origin
        && Array.isArray(result.data.features) && result.data.features.includes("qr_login"));
      setPayload(null);
      setBusy(false);
      setFailed(false);
    });
    return () => { generation.current += 1; };
  }, [api, origin]);

  if (!available) return null;
  const show = async () => {
    const current = ++generation.current;
    setBusy(true);
    setFailed(false);
    const result = await api.issueQrLoginCode(origin);
    if (generation.current !== current || onAccessLoss(result)) return;
    setBusy(false);
    if (result.ok && typeof result.data.qr_payload === "string") setPayload(result.data.qr_payload);
    else setFailed(true);
  };

  const unavailable = t("budget.devices.loginQrError");
  return (
    <div className="budget-pair">
      {payload === null ? (
        <button type="button" className="budget-primary" disabled={busy} onClick={() => { void show(); }}>
          {t("budget.devices.showLoginQr")}
        </button>
      ) : (
        <>
          <QrCode payload={payload} label={t("budget.devices.loginQr")} unavailable={unavailable} />
          <div className="budget-actions">
            <button type="button" onClick={() => { setPayload(null); }}>{t("budget.devices.close")}</button>
          </div>
        </>
      )}
      {failed ? <p className="budget-notice" role="alert">{unavailable}</p> : null}
    </div>
  );
}

export function ReceiptDevices({ api, locale, revision, onAccessLoss, focusRevision = 0 }: {
  api: DeviceApi; locale: string; revision: number; onAccessLoss: AccessBarrier; focusRevision?: number;
}) {
  const [hidden, setHidden] = useState(true);
  const [devices, setDevices] = useState<ReceiptDevice[]>([]);
  const [error, setError] = useState("");
  const [listState, setListState] = useState<"reading" | "read" | "failed">("reading");
  const [notice, setNotice] = useState("");
  const [pairing, setPairing] = useState<ReceiptPair | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const [busy, setBusy] = useState(false);
  const [listRevision, setListRevision] = useState(0);
  const listGeneration = useRef(0);
  const actionGeneration = useRef(0);
  const sectionRef = useRef<HTMLElement>(null);

  const hide = useCallback(() => {
    listGeneration.current += 1;
    actionGeneration.current += 1;
    setHidden(true);
    setDevices([]);
    setPairing(null);
    setNotice("");
    setBusy(false);
  }, []);

  useEffect(() => {
    const generation = ++listGeneration.current;
    void api.receiptDevices().then((result) => {
      if (onAccessLoss(result, true) || generation !== listGeneration.current) return;
      if (!result.ok && result.status === 404) {
        hide();
        return;
      }
      setHidden(false);
      setListState(result.ok ? "read" : "failed");
      // A read that fails says nothing about the devices, so the ones already shown keep their buttons.
      if (result.ok) setDevices(Array.isArray(result.data) ? result.data : []);
    });
    return () => { listGeneration.current += 1; };
  }, [api, revision, listRevision, onAccessLoss, hide]);

  useEffect(() => () => {
    actionGeneration.current += 1;
    // Another account's API must not inherit this one's list.
    setDevices([]);
    setListState("reading");
  }, [api]);

  useEffect(() => {
    if (hidden || focusRevision === 0) return;
    sectionRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, [hidden, focusRevision]);

  useEffect(() => {
    if (pairing === null) return;
    setNow(Date.now());
    const timer = setInterval(() => { setNow(Date.now()); }, 1000);
    return () => { clearInterval(timer); };
  }, [pairing]);

  useEffect(() => {
    if (pairing === null) return;
    const timer = setTimeout(() => { setPairing(null); }, Math.max(0, pairing.expires_at * 1000 - Date.now()));
    return () => { clearTimeout(timer); };
  }, [pairing]);

  const run = async <T,>(action: () => Promise<BudgetResult<T>>, accept: (data: T) => void, message: string) => {
    const generation = ++actionGeneration.current;
    setBusy(true);
    setError("");
    setNotice("");
    const result = await action();
    if (onAccessLoss(result) || generation !== actionGeneration.current) return;
    setBusy(false);
    if (result.ok) accept(result.data);
    else if (result.status === 404) hide();
    else setError(message);
  };

  const readAgain = () => {
    setListState("reading");
    setListRevision((current) => current + 1);
  };

  const closePairing = () => {
    setPairing(null);
    readAgain();
  };

  if (hidden) return null;
  const title = t("budget.devices.title");
  return (
    <section className="budget-devices" aria-label={title} ref={sectionRef}>
      <header>
        <h3>{title}</h3>
        <button type="button" className="budget-primary" disabled={busy}
          onClick={() => { void run(api.pairReceiptDevice, setPairing, t("budget.devices.pairError")); }}>{t("budget.devices.add")}</button>
      </header>
      {error === "" ? null : <p className="budget-notice" role="alert">{error}</p>}
      {listState === "failed" ? (
        <div className="budget-notice budget-entries-action" role="alert">
          <span>{t("budget.devices.listError")}</span>
          <button type="button" onClick={() => {
            // The button stays until an answer comes, in case this request hangs.
            setListRevision((current) => current + 1);
          }}>{t("budget.receipts.retry")}</button>
        </div>
      ) : null}
      <StatusLine text={notice === "" ? null : notice} />
      {pairing === null ? null : (
        <div className="budget-pair">
          <p className="budget-muted">{t("budget.devices.code")}</p>
          <p className="budget-pair-code">{pairing.code}</p>
          <QrCode payload={pairing.qr_payload} label={t("budget.devices.qr")} unavailable={t("budget.devices.unavailable")} />
          <p className="budget-muted">
            {t("budget.devices.expires", { time: formatExpiry(pairing.expires_at * 1000, now, locale) })} · {t("budget.devices.remainingLabel")} <span role="timer">{formatCountdown(pairing.expires_at * 1000, now)}</span>
          </p>
          <div className="budget-actions">
            <button type="button" onClick={closePairing}>{t("budget.devices.close")}</button>
            <button type="button" disabled={busy} onClick={() => {
              void run(() => api.cancelReceiptPairCode(pairing.code_id), closePairing, t("budget.devices.cancelError"));
            }}>{t("budget.devices.cancel")}</button>
          </div>
        </div>
      )}
      {devices.length === 0 ? (listState === "read" ? <p className="budget-muted">{t("budget.devices.empty")}</p> : null) : (
        <ul className="budget-facts">
          {devices.map((device) => (
            <li key={device.token_id}>
              {device.device_name}
              {device.ended === true ? <span className="budget-muted">{t("budget.devices.ended")}</span> : null}
              <button type="button" disabled={busy} onClick={() => {
                void run(() => api.revokeReceiptDevice(device.token_id), (outcome) => {
                  listGeneration.current += 1;
                  setDevices((current) => current.filter((item) => item.token_id !== device.token_id));
                  if (outcome.presence_kept === true) {
                    setNotice(t("budget.devices.presenceKept", { device: device.device_name }));
                  }
                  // The phone may have renewed its access since the list was read: that newer entry has to show up.
                  readAgain();
                }, t("budget.devices.revokeError"));
              }}>{t("budget.devices.revoke")}</button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
