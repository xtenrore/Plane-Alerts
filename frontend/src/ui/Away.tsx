import { useEffect, useRef, useState } from "react";
import { useLocation } from "react-router-dom";
import { look, stage, useReach } from "@/lib/reach";
import { Brand, Button, PlaneGlyph } from "./kit";
import "./away.css";

const time = (t: number) => new Date(t).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
/** What people see while the server does not answer: first a thin line, after a minute a page of its own. */
export function Away() {
  const r = useReach(), [t, setT] = useState(Date.now()), [seen, setSeen] = useState(false), [busy, setBusy] = useState(false), { pathname } = useLocation(), box = useRef<HTMLDialogElement>(null);
  const s = stage(r, t), app = /^\/(app|summaries|settings)/.test(pathname), full = s === "page" && !(seen && app), left = Math.max(0, Math.ceil((r.next - t) / 1000));
  useEffect(() => { if (r.away === null) { setSeen(false); return; } setT(Date.now()); const i = window.setInterval(() => setT(Date.now()), 1000); return () => clearInterval(i); }, [r.away]);
  // A dialog of its own lies over everything, also over other open windows, so nobody can sign in or save meanwhile.
  useEffect(() => { const d = box.current; if (full && d && !d.open) { d.showModal(); d.querySelector<HTMLElement>("h2")?.focus(); } }, [full]);
  if (!s) return null;
  const again = async () => { setBusy(true); await look(); setBusy(false); setT(Date.now()); };
  if (!full) return <div className="away-line" role="status"><span>{r.offline ? "You are offline." : "Reconnecting."}</span> {s === "page" ? <>{r.last ? `This is what was known at ${time(r.last)}. ` : ""}Nothing can be changed.</> : null}</div>;
  return (
    <dialog ref={box} className="away" aria-labelledby="away-h" onCancel={(e) => e.preventDefault()}>
      <header className="brand"><Brand /></header>
      <main>
        <div className="away-hold" aria-hidden><svg viewBox="0 0 640 170"><path d="M120 20H520A65 65 0 0 1 520 150H120A65 65 0 0 1 120 20Z" /></svg><span><i><PlaneGlyph type="A20N" size={40} heading={90} /></i></span></div>
        <h2 id="away-h" tabIndex={-1}>{r.offline ? "You are offline." : "We are in a holding pattern."}</h2>
        <p>{r.offline ? "This device has no internet. Check the Wi-Fi or mobile data. Alerts reach you again as soon as you are back." : "Our server is not answering. Alerts are paused. You do not need to do anything."}</p>
        <dl><div><dt>Last contact</dt><dd className="num">{r.last ? time(r.last) : "none since you opened this page"}</dd></div><div><dt>Next try</dt><dd className="num" aria-live="off">{busy || !left ? "now" : `in ${left} s`}</dd></div></dl>
        <div className="row-act"><Button variant="ink" busy={busy} onClick={() => void again()}>Try now</Button>{app ? <Button onClick={() => { box.current?.close(); setSeen(true); }}>Look at the last list</Button> : null}</div>
      </main>
    </dialog>
  );
}
