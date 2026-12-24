import React, { createContext, useCallback, useContext, useEffect, useId, useMemo, useRef, useState } from "react";
import { CircleAlert, CircleCheck, LoaderCircle, Plus, TriangleAlert, X } from "lucide-react";
import { outline, shapeFor } from "@/lib/silhouette";
import { icaoTokens } from "@/lib/format";

type Variant = "sign" | "pick" | "ink" | "line" | "bare" | "stop" | "stop-line";
interface BtnProps extends React.ButtonHTMLAttributes<HTMLButtonElement> { variant?: Variant; size?: "sm" | "md" | "lg"; busy?: boolean; wide?: boolean }
export function Button({ variant = "line", size = "md", busy, wide, className = "", children, disabled, type = "button", ...rest }: BtnProps) {
  return (
    <button type={type} className={`btn ${variant} ${size} ${wide ? "wide" : ""} ${className}`} disabled={disabled || busy} aria-busy={busy || undefined} {...rest}>
      {busy ? <LoaderCircle className="spin" aria-hidden /> : null}{children}
    </button>
  );
}

export function Field({ label, hint, error, children, className = "" }: { label: string; hint?: React.ReactNode; error?: string; children: (id: string, describedBy?: string) => React.ReactNode; className?: string }) {
  const id = useId(), d = hint || error ? `${id}-d` : undefined;
  return (
    <div className={`field ${className}`}>
      <label htmlFor={id}>{label}</label>
      {children(id, d)}
      {error ? <span className="bad" id={d}>{error}</span> : hint ? <span className="hint" id={d}>{hint}</span> : null}
    </div>
  );
}
interface InputProps extends Omit<React.InputHTMLAttributes<HTMLInputElement>, "onChange"> { label: string; hint?: React.ReactNode; error?: string; onChange: (v: string) => void; unit?: string; code?: boolean; wrapClass?: string }
export function Input({ label, hint, error, onChange, unit, code, wrapClass, ...rest }: InputProps) {
  return (
    <Field label={label} hint={hint} error={error} className={wrapClass}>
      {(id, d) => {
        const el = <input id={id} aria-describedby={d} aria-invalid={error ? true : undefined} className={`in ${code ? "code" : ""}`} onChange={(e) => onChange(e.target.value)} {...rest} />;
        return unit ? <div className="in-unit">{el}<span>{unit}</span></div> : el;
      }}
    </Field>
  );
}
export function Select({ label, hint, value, onChange, options, disabled }: { label: string; hint?: string; value: string; onChange: (v: string) => void; options: [string, string][]; disabled?: boolean }) {
  return (
    <Field label={label} hint={hint}>
      {(id, d) => <select id={id} aria-describedby={d} className="in" value={value} disabled={disabled} onChange={(e) => onChange(e.target.value)}>{options.map(([v, t]) => <option key={v} value={v}>{t}</option>)}</select>}
    </Field>
  );
}
export function Switch({ checked, label, hint, onChange, disabled }: { checked: boolean; label: string; hint?: string; onChange: (v: boolean) => void; disabled?: boolean }) {
  return (
    <button type="button" role="switch" aria-checked={checked} className="switch" disabled={disabled} onClick={() => onChange(!checked)}>
      <b>{label}</b><i aria-hidden />{hint ? <small>{hint}</small> : null}
    </button>
  );
}
export function Segmented<T extends string>({ label, value, onChange, options }: { label: string; value: T; onChange: (v: T) => void; options: { id: T; label: string; count?: number }[] }) {
  return (
    <div className="seg" role="group" aria-label={label}>
      {options.map((o) => <button key={o.id} type="button" aria-pressed={value === o.id} onClick={() => onChange(o.id)}>{o.label}{o.count !== undefined ? <span className="num">{o.count}</span> : null}</button>)}
    </div>
  );
}
export function Note({ tone, children }: { tone?: "bad" | "go" | "warn"; children: React.ReactNode }) {
  const I = tone === "go" ? CircleCheck : tone === "warn" ? TriangleAlert : CircleAlert;
  return <div className={`note ${tone || ""}`} role={tone === "bad" ? "alert" : "status"}><I aria-hidden /><div>{children}</div></div>;
}
export function Empty({ title, children, action }: { title: string; children?: React.ReactNode; action?: React.ReactNode }) {
  return <div className="empty"><b>{title}</b>{children ? <p>{children}</p> : null}{action}</div>;
}
export function Skeleton({ rows = 4, height = 44 }: { rows?: number; height?: number }) {
  return <div aria-hidden style={{ display: "grid", gap: 10 }}>{Array.from({ length: rows }, (_, i) => <div key={i} className="skel" style={{ height }} />)}</div>;
}

export function Dialog({ open, onClose, title, sub, children, kind = "modal", wide }: { open: boolean; onClose: () => void; title: React.ReactNode; sub?: React.ReactNode; children: React.ReactNode; kind?: "modal" | "sheet"; wide?: boolean }) {
  const ref = useRef<HTMLDialogElement>(null), id = useId();
  useEffect(() => {
    const d = ref.current; if (!d) return;
    if (open && !d.open) { d.showModal(); d.querySelector<HTMLElement>("[data-first]")?.focus(); document.body.style.overflow = "hidden"; }
    if (!open && d.open) d.close();
    return () => { if (!document.querySelector(`dialog[open]:not([aria-labelledby="${id}"])`)) document.body.style.overflow = ""; };
  }, [open]);
  if (!open) return null;
  return (
    <dialog ref={ref} className={`${kind} ${wide ? "wide" : ""}`} aria-labelledby={id} onCancel={(e) => { e.preventDefault(); if (e.target === e.currentTarget) onClose(); /* a dialog inside this one closes alone */ }} onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="dlg-head"><div><h2 id={id}>{title}</h2>{sub ? <p>{sub}</p> : null}</div><button type="button" className="icon-btn" aria-label="Close" onClick={onClose}><X aria-hidden /></button></div>
      <div className="dlg-body">{children}</div>
    </dialog>
  );
}

type Tone = "success" | "error";
export type Notify = (tone: Tone, text: string) => void;
const ToastCtx = createContext<Notify>(() => {});
export const useNotify = () => useContext(ToastCtx);
export function ToastProvider({ children }: { children: React.ReactNode }) {
  const [items, setItems] = useState<{ id: number; tone: Tone; text: string }[]>([]);
  const seq = useRef(0), box = useRef<HTMLDivElement>(null);
  const drop = useCallback((id: number) => setItems((p) => p.filter((t) => t.id !== id)), []);
  const notify = useCallback<Notify>((tone, text) => {
    const id = ++seq.current;
    setItems((p) => [...p.slice(-2), { id, tone, text }]);
    window.setTimeout(() => drop(id), tone === "error" ? 8000 : 4500);
  }, [drop]);
  // Popover puts toasts in the top layer, so they stay visible over open dialogs.
  useEffect(() => {
    const el = box.current as (HTMLDivElement & { showPopover?: () => void; hidePopover?: () => void }) | null;
    if (!el?.showPopover) return;
    try { if (el.matches(":popover-open")) el.hidePopover?.(); if (items.length) el.showPopover(); } catch { /* unsupported */ }
  }, [items]);
  return (
    <ToastCtx.Provider value={notify}>
      {children}
      <div ref={box} className="toasts" popover="manual" aria-live="polite">
        {items.map((t) => <div key={t.id} className={`toast ${t.tone}`} role={t.tone === "error" ? "alert" : "status"}>{t.tone === "error" ? <CircleAlert aria-hidden /> : <CircleCheck aria-hidden />}<span>{t.text}</span><button type="button" aria-label="Dismiss" onClick={() => drop(t.id)}><X aria-hidden /></button></div>)}
      </div>
    </ToastCtx.Provider>
  );
}

/** Aircraft drawn from its real dimensions. `metresPerPx` keeps several aircraft on one scale. */
export function PlaneGlyph({ type, category, size = 28, metresPerPx, heading = 0, className = "" }: { type?: string | null; category?: string | null; size?: number; metresPerPx?: number; heading?: number; className?: string }) {
  const s = useMemo(() => shapeFor(type, category), [type, category]);
  const d = useMemo(() => outline(s), [s]);
  const box = Math.max(s.span, s.len) * 1.04, px = metresPerPx ? box / metresPerPx : size;
  return <svg className={`glyph ${className}`} width={px} height={px} viewBox={`${-box / 2} ${-box / 2} ${box} ${box}`} aria-hidden style={{ rotate: `${heading}deg`, flex: "none" }}><path d={d} /></svg>;
}

/** An airliner's fin with a notification dot. */
export function Brand() {
  return <><svg viewBox="0 0 64 64" aria-hidden><path className="fin" d="M4 58C15 56 20 50 24.5 41L40 7H57L53 58Z" /><circle className="dot" cx="15" cy="17" r="9.5" /></svg>Plane Alerts</>;
}

/** Editable list of short codes. */
export function CodeList({ label, hint, codes, onChange, suggestions = [], placeholder }: { label: string; hint?: string; codes: string[]; onChange: (c: string[]) => void; suggestions?: string[]; placeholder?: string }) {
  const [draft, setDraft] = useState(""), [err, setErr] = useState("");
  const add = (raw: string) => {
    const t = icaoTokens(raw);
    if (!t.length) { setErr("Codes are 2 to 4 letters or digits, for example A388."); return; }
    onChange([...new Set([...codes, ...t])]); setDraft(""); setErr("");
  };
  const left = suggestions.filter((s) => !codes.includes(s));
  return (
    <div style={{ display: "grid", gap: 10 }}>
      <Field label={label} hint={hint} error={err}>
        {(id, d) => <div className="with-btn"><input id={id} aria-describedby={d} className="in code" value={draft} placeholder={placeholder} onChange={(e) => { setDraft(e.target.value); setErr(""); }} onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); add(draft); } }} /><Button onClick={() => add(draft)} disabled={!draft.trim()}><Plus aria-hidden />Add</Button></div>}
      </Field>
      {codes.length ? <div className="chips">{codes.map((c) => <span key={c} className="chip"><code>{c}</code><button type="button" aria-label={`Remove ${c}`} onClick={() => onChange(codes.filter((x) => x !== c))}><X aria-hidden /></button></span>)}</div> : null}
      {left.length ? <div className="suggest">Common: {left.map((c) => <button key={c} type="button" onClick={() => add(c)}>{c}</button>)}</div> : null}
    </div>
  );
}

export function useTheme(): [string, (t: string) => void] {
  const [t, set] = useState(() => document.documentElement.dataset.theme || "auto");
  const apply = (v: string) => {
    set(v);
    try { if (v === "auto") { delete document.documentElement.dataset.theme; localStorage.removeItem("pa-theme"); } else { document.documentElement.dataset.theme = v; localStorage.setItem("pa-theme", v); } } catch { /* storage blocked */ }
  };
  return [t, apply];
}
