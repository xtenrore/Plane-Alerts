import React, { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { Ellipsis, LogOut, Monitor, Moon, Sun } from "lucide-react";
import { Sources } from "./Sources";
import { Brand, Button, Dialog, Segmented, useTheme } from "./kit";

export interface NavItem<T extends string> { id: T; label: string; icon: React.ComponentType<{ "aria-hidden"?: boolean }>; /** How many things wait there. */ count?: number }
/** Shared frame for the app and the admin area: a rail on desktop, a bar on phones. */
export function Shell<T extends string>({ items, active, onPick, who, extra, onLogout, children }: { items: NavItem<T>[]; active: T; onPick: (id: T) => void; who: string; extra?: React.ReactNode; onLogout: () => void; children: React.ReactNode }) {
  const [theme, setTheme] = useTheme(), [more, setMore] = useState(false), main = useRef<HTMLElement>(null), first = useRef(true);
  useEffect(() => { if (first.current) { first.current = false; return; } window.scrollTo(0, 0); main.current?.focus({ preventScroll: true }); }, [active]);
  const nav = (i: NavItem<T>, close = false) => <button key={i.id} type="button" className="nav-i" aria-current={active === i.id ? "page" : undefined} onClick={() => { onPick(i.id); if (close) setMore(false); }}><i.icon aria-hidden /><span>{i.label}</span>{i.count ? <em className="num" aria-label={`${i.count} waiting`}>{i.count}</em> : null}</button>;
  const bar = items.length > 5 ? items.slice(0, 4) : items, rest = items.slice(bar.length);
  const foot = <>
    <Segmented label="Colour theme" value={theme} onChange={setTheme} options={[{ id: "auto", label: "Auto" }, { id: "light", label: "Light" }, { id: "dark", label: "Dark" }]} />
    <div className="rail-who"><span title={who}>{who}</span><button type="button" className="icon-btn" onClick={onLogout} aria-label="Sign out" title="Sign out"><LogOut aria-hidden /></button></div>
  </>;
  return (
    <div className="shell">
      <a className="skip" href="#main">Skip to content</a>
      <aside className="rail"><Link to="/" className="brand"><Brand /></Link><nav aria-label="Sections">{items.map((i) => nav(i))}</nav><div className="rail-foot">{extra}{foot}</div></aside>
      <header className="mob-head"><Link to="/" className="brand"><Brand /></Link><button type="button" className="icon-btn" aria-label={`Theme: ${theme}. Change`} onClick={() => setTheme(theme === "auto" ? "light" : theme === "light" ? "dark" : "auto")}>{theme === "auto" ? <Monitor aria-hidden /> : theme === "light" ? <Sun aria-hidden /> : <Moon aria-hidden />}</button></header>
      <main id="main" ref={main} tabIndex={-1}><div className="view" key={active}>{children}</div><Sources /></main>
      <nav className="mob-bar" aria-label="Sections">{bar.map((i) => nav(i))}{rest.length ? <button type="button" className="nav-i" aria-current={rest.some((r) => r.id === active) ? "page" : undefined} onClick={() => setMore(true)}><Ellipsis aria-hidden /><span>More</span></button> : null}</nav>
      <Dialog open={more} onClose={() => setMore(false)} title="More" kind="sheet"><div className="more-list">{rest.map((i) => nav(i, true))}{extra}<Button variant="line" wide onClick={onLogout}><LogOut aria-hidden />Sign out</Button></div></Dialog>
    </div>
  );
}
export function PageHead({ title, children, actions }: { title: React.ReactNode; children?: React.ReactNode; actions?: React.ReactNode }) {
  return <header className="page-head"><div><h1>{title}</h1>{children ? <p>{children}</p> : null}</div>{actions ? <div className="page-act">{actions}</div> : null}</header>;
}
/** A labelled band of settings: explanation on the left, controls on the right. */
export function Group({ title, text, children }: { title: string; text?: React.ReactNode; children: React.ReactNode }) {
  return <section className="group"><div className="group-h"><h2>{title}</h2>{text ? <p>{text}</p> : null}</div><div className="group-b">{children}</div></section>;
}
/** Appears when a form differs from what is saved. */
export function SaveBar({ dirty, busy, onSave, onReset, error }: { dirty: boolean; busy: boolean; onSave: () => void; onReset: () => void; error?: string }) {
  useEffect(() => {
    if (!dirty) return;
    const f = (e: BeforeUnloadEvent) => { e.preventDefault(); };
    addEventListener("beforeunload", f); return () => removeEventListener("beforeunload", f);
  }, [dirty]);
  if (!dirty) return null;
  return <div className="savebar" role="region" aria-label="Unsaved changes"><span>{error || "Not saved yet"}</span><Button size="sm" variant="bare" onClick={onReset} disabled={busy}>Discard</Button><Button size="sm" variant="sign" onClick={onSave} busy={busy} disabled={Boolean(error)}>Save changes</Button></div>;
}
/** Two-step destructive button. */
export function Confirm({ children, ask, onYes, busy, size = "sm" }: { children: React.ReactNode; ask: string; onYes: () => void; busy?: boolean; size?: "sm" | "md" }) {
  const [sure, setSure] = useState(false);
  useEffect(() => { if (!sure) return; const t = window.setTimeout(() => setSure(false), 5000); return () => clearTimeout(t); }, [sure]);
  return sure ? <Button size={size} variant="stop" busy={busy} onClick={() => { setSure(false); onYes(); }}>{ask}</Button> : <Button size={size} variant="stop-line" busy={busy} onClick={() => setSure(true)}>{children}</Button>;
}
