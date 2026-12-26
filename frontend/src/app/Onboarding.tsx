import { useCallback, useEffect, useRef, useState } from "react";
import { ArrowDown, LocateFixed, X } from "lucide-react";
import { apiGet, apiPatch, apiPost } from "@/lib/api";
import { errText } from "@/lib/format";
import { clamp, useStill } from "@/lib/scrub";
import { Brand, Button, Field, Input, Note, PlaneGlyph, Switch, useNotify } from "@/ui/kit";
import { MapPicker, whereAmI } from "@/ui/MapPicker";
import { num } from "./profile";
import { HomeScreen } from "./HomeScreen";
import { isApple, tooOld, whichPlace } from "./homescreen";
import { enablePush, standalone } from "./push";
import type { Profile, ProfilesRes, Summary } from "./types";
import { useResource } from "./useResource";
import "./onboarding.css";

const STEPS = ["home_screen", "place", "aircraft", "alerts"] as const;
const HEADS = ["First, put it on your phone.", "Where do you look up?", "What gets you off the sofa?", "How do we reach you?"];
const PICKS = [
  { id: "all", label: "Everything", text: "Every aircraft inside your circle. Busy near an airport.", cats: ["All Aircraft"], show: ["A20N", "AT76", "B789"], demo: ["DLH4KT", "A20N", "8,400"] },
  { id: "rare_military", label: "Military and rare", text: "Fighters, tankers, government and test aircraft.", cats: ["Military", "Government", "Experimental"], show: ["F16", "C130", "C17"], demo: ["RCH284", "C17", "17,000"] },
  { id: "heavies_cargo", label: "Heavies and cargo", text: "A380s, 747s, 777s, Antonovs and freighters.", cats: ["Large Airliners", "Cargo"], show: ["B77W", "B748", "A388"], demo: ["SIA322", "A388", "11,200"] },
  { id: "biz_heli", label: "Business jets and helicopters", text: "Private jets and rotorcraft.", cats: ["Business Jets", "Helicopters"], show: ["EC35", "C56X", "GLF6"], demo: ["NJE512K", "C56X", "21,000"] },
];
function chosen(p?: Profile) {
  const { selected_categories: groups = [], custom_aircraft: types = [] } = p?.filter ?? {};
  return groups.includes("All Aircraft") ? "every aircraft" : [...groups, ...types].join(", ") || "nothing yet";
}
export function Onboarding({ onClose, onDone, existing }: { onClose: () => void; onDone: () => Promise<void>; existing?: Profile }) {
  const [i, setI] = useState(() => (standalone() ? 1 : 0)), [lat, setLat] = useState(existing?.latitude?.toString() ?? ""), [lon, setLon] = useState(existing?.longitude?.toString() ?? ""), [rad, setRad] = useState(String(existing?.radius_km ?? 15)), [src, setSrc] = useState("map_pick"), [pick, setPick] = useState(existing ? "" : "heavies_cargo"), [daily, setDaily] = useState<boolean | null>(null), [push, setPush] = useState<"" | "busy" | "on">(""), [busy, setBusy] = useState(""), [err, setErr] = useState(""), notify = useNotify();
  // The first step is only for a browser tab. An iPhone gives alerts to the app on the Home Screen alone, so there it takes a second yes to go on without it.
  const [first] = useState(() => (standalone() ? 1 : 0)), [device] = useState(whichPlace), apple = isApple(device), [without, setWithout] = useState<"" | "asked" | "yes">(apple ? "" : "yes"), ready = first === 1 || without === "yes", last = STEPS.length - 1;
  // Running it again starts from what is there now, and only what the person changes is saved.
  const now = useResource<{ settings: Summary }>(existing ? "/api/v7/me/daily-summary" : null).data?.settings, wantDaily = daily ?? (existing ? Boolean(now?.enabled) : true);
  const a = num(lat), o = num(lon), r = num(rad), placed = a !== null && o !== null && Math.abs(a) <= 90 && Math.abs(o) <= 180 && r !== null && r >= 1 && r <= 250;
  const box = useRef<HTMLDialogElement>(null), view = useRef<HTMLDivElement>(null), secs = useRef<(HTMLElement | null)[]>([]), arc = useRef<SVGPathElement>(null), trail = useRef<SVGSVGElement>(null), craft = useRef<HTMLSpanElement>(null), still = useStill();
  const save = useRef<(n: number) => void>(() => {}), sent = useRef(-1);
  save.current = (n) => { if (sent.current === n) return; sent.current = n; setErr(""); void apiPatch("/api/v7/me/onboarding", { step: STEPS[n], ...(placed ? { extra: { selected_lat: a, selected_lon: o, radius_km: r } } : {}) }).catch(() => {}); };

  useEffect(() => { const d = box.current!; if (!d.open) { d.showModal(); d.querySelector<HTMLElement>("section h2")?.focus({ preventScroll: true }); } document.body.style.overflow = "hidden"; return () => { document.body.style.overflow = ""; }; }, []);

  /** Each step rides the same arc as the front page: in from the right, level while you use it, down and out to the left. */
  const paint = useCallback(() => {
    const v = view.current; if (!v) return;
    const V = v.clientHeight, W = v.clientWidth, top = v.scrollTop, list = secs.current.filter((s): s is HTMLElement => Boolean(s && !s.hidden));
    let best = 0, near = Infinity, at = 0;
    list.forEach((s, k) => {
      const t = s.offsetTop - top, end = t + s.offsetHeight - V, p = t > 0 ? t / V : end < 0 ? end / V : 0, card = s.firstElementChild as HTMLElement;
      if (Math.abs(p) < near) { near = Math.abs(p); best = secs.current.indexOf(s); } if (k) at += clamp(1 - (s.offsetTop - top) / V);
      card.style.visibility = Math.abs(p) > 0.98 ? "hidden" : "visible";
      if (still || Math.abs(p) < 0.0005 || Math.abs(p) > 1) { card.style.transform = "none"; return; }
      card.style.transform = `translate3d(${(p * W * 1.12).toFixed(1)}px,${(-(t > 0 ? t : end) + p * p * V * 0.46).toFixed(1)}px,0) rotate(${(p * 10).toFixed(2)}deg)`;
    });
    setI(best);
    const path = arc.current, f = clamp((at + 0.32) / (last - first + 0.64));
    if (path && craft.current && trail.current) {
      const L = path.getTotalLength(), q = path.getPointAtLength(L * f), n = path.getPointAtLength(Math.min(L, L * f + 2)), svg = path.ownerSVGElement!, kx = svg.clientWidth / 1000, ky = svg.clientHeight / 100;
      craft.current.style.transform = `translate(${q.x * kx}px,${q.y * ky}px) rotate(${f >= 1 ? 0 : (Math.atan2((n.y - q.y) * ky, (n.x - q.x) * kx) * 180) / Math.PI + 90}deg)`; trail.current.style.clipPath = `inset(-20px -20px -20px ${q.x * kx}px)`;
    }
  }, [still, first, last]);
  useEffect(() => { const size = () => { const v = view.current; if (v) { v.style.setProperty("--v", `${v.clientHeight}px`); paint(); } }; size(); const ro = new ResizeObserver(size); ro.observe(view.current!); secs.current.forEach((s) => s && ro.observe(s)); return () => ro.disconnect(); }, [paint, placed, ready]);
  // A step that scrolls away gives up the focus; hand it to the scroller so the keyboard keeps working.
  useEffect(() => { const t = window.setTimeout(() => { if (!document.activeElement || document.activeElement === document.body) view.current?.focus({ preventScroll: true }); }, 120); return () => clearTimeout(t); }, [i]);
  const step = useRef<(d: number) => void>(() => {});
  useEffect(() => {
    const f = (e: KeyboardEvent) => { const t = e.target as HTMLElement; if ((e.key === "PageDown" || e.key === "PageUp") && !t.closest?.(".leaflet-container, [type=range]")) { e.preventDefault(); step.current(e.key === "PageDown" ? 1 : -1); } };
    addEventListener("keydown", f); return () => removeEventListener("keydown", f);
  }, []);
  // Tell the server where the person is once the page has come to rest, not for every step it passes.
  useEffect(() => { const t = window.setTimeout(() => save.current(i), 350); return () => clearTimeout(t); }, [i]);
  const go = (n: number) => {
    const s = secs.current[n], v = view.current; if (!s || !v || s.hidden) return;
    v.scrollTo({ top: s.offsetTop, behavior: still ? "instant" : "smooth" });
    let tries = 0; const wait = () => { if (Math.abs(v.scrollTop - s.offsetTop) < 3 || v.scrollTop + v.clientHeight >= v.scrollHeight - 2) s.querySelector<HTMLElement>("h2")?.focus({ preventScroll: true }); else if (tries++ < 90) requestAnimationFrame(wait); }; requestAnimationFrame(wait);
  };
  // The next step only exists once "without" is saved, so go there after it has been drawn.
  const goOn = useRef(false), silent = apple && first === 0;
  useEffect(() => { if (goOn.current && ready) { goOn.current = false; go(1); } });
  const next = () => { if (i > 0 || ready) go(i + 1); else if (!without) setWithout("asked"); else { goOn.current = true; setWithout("yes"); } }, stuck = i > 0 && !placed;
  step.current = (d) => go(clamp(i + d, first, last));
  const demo = (PICKS.find((p) => p.id === pick) ?? PICKS[0]).demo, away = Math.max(0.8, Math.min(r ?? 15, 60) * 0.24).toFixed(1);
  const skip = async () => { setBusy("skip"); try { await apiPatch("/api/v7/me/onboarding", { step: "skipped", completed: true }); onClose(); } catch (e) { setErr(errText(e, "Could not skip.")); } finally { setBusy(""); } };
  const finish = async () => {
    setBusy("done"); setErr("");
    try {
      const cats = PICKS.find((p) => p.id === pick)?.cats, filter = { selected_categories: cats ?? [], custom_aircraft: [], disabled_types: [] };
      // Read the profiles again: a retry after a failure must not create a second one.
      const cur = existing ?? (await apiGet<ProfilesRes>("/api/v7/me/profiles")).profiles.find((p) => p.is_active);
      if (cur) await apiPatch(`/api/v7/me/profiles/${cur.id}`, { latitude: a, longitude: o, radius_km: r, ...(cats ? { filter: { ...filter, custom_aircraft: cur.filter?.custom_aircraft ?? [], disabled_types: cur.filter?.disabled_types ?? [] } } : {}) });
      else await apiPost("/api/v7/me/profiles", { name: "Home", latitude: a, longitude: o, radius_km: r, filter, rules: {}, activate: true });
      if (!existing || (daily !== null && daily !== now?.enabled)) await apiPatch("/api/v7/me/daily-summary", { enabled: wantDaily, ...(existing ? {} : { timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC" }) });
      await apiPatch("/api/v7/me/onboarding", { step: "completed", pwa_acknowledged: standalone(), location_choice: src, profile_preset: pick || undefined, completed: true });
      notify("success", "You are set. We are watching."); await onDone(); onClose();
    } catch (e) { setErr(errText(e, "Setup could not be saved. Try again.")); } finally { setBusy(""); }
  };
  return (
    <dialog ref={box} className="su" aria-label="Set up Plane Alerts" onCancel={(e) => { e.preventDefault(); onClose(); }}>
      <header className="su-head"><span className="brand"><Brand /></span><span className="su-n" aria-live="polite">{i + 1 - first} of {STEPS.length - first}</span><div><Button variant="bare" size="sm" busy={busy === "skip"} onClick={() => void skip()}>Skip setup</Button><button type="button" className="icon-btn" aria-label="Close" onClick={onClose}><X aria-hidden /></button></div></header>
      <div className="su-arc" aria-hidden><svg viewBox="0 0 1000 100" preserveAspectRatio="none"><path ref={arc} d="M1000 96 Q500 -74 0 96" /></svg><svg ref={trail} className="on" viewBox="0 0 1000 100" preserveAspectRatio="none"><path d="M1000 96 Q500 -74 0 96" /></svg><span ref={craft}><PlaneGlyph type={demo[1]} size={38} /></span></div>
      <div className="su-view" ref={view} onScroll={paint} tabIndex={-1}><div className="su-track">
        {first === 0 ? <section ref={(e) => { secs.current[0] = e; }} inert={i !== 0} aria-label={HEADS[0]}><div className="su-step">
          <div className="su-l"><h2 tabIndex={-1}>{device === "ipad" ? "First, put it on your iPad." : HEADS[0]}</h2><p>{apple ? "Alerts on an iPhone or iPad only work from the Home Screen. It takes four taps, and there is nothing to download." : device === "desktop" ? "Aircraft pass while you are away from the desk. You can also go on here and get alerts on this computer." : "It opens like an app, and alerts arrive more reliably. There is nothing to download from a store."}</p>
            {apple && tooOld() ? <Note tone="warn">This device needs iOS 16.4 or newer for alerts. Look in Settings, General, Software Update.</Note> : null}</div>
          <div className="su-r"><HomeScreen place={device} /></div>
        </div></section> : null}
        <section ref={(e) => { secs.current[1] = e; }} hidden={!ready} inert={i !== 1} aria-label={HEADS[1]}><div className="su-step">
          <div className="su-l"><h2 tabIndex={-1}>{HEADS[1]}</h2><p>Click the map, or type the numbers. It never appears on the public pages.</p>
            <Button busy={busy === "gps"} onClick={async () => { setBusy("gps"); setErr(""); try { const p = await whereAmI(); setLat(p.coords.latitude.toFixed(5)); setLon(p.coords.longitude.toFixed(5)); setSrc("gps"); } catch (e) { setErr(errText(e, "Not found.")); } finally { setBusy(""); } }}>{busy === "gps" ? null : <LocateFixed aria-hidden />}Use my position</Button>
            <div className="cols"><Input label="Latitude" value={lat} onChange={setLat} inputMode="text" /><Input label="Longitude" value={lon} onChange={setLon} inputMode="text" /></div>
            <Field label={`Circle of ${rad} km around you`} hint="15 km is a good start. You can see a large jet at that distance on a clear day.">{(id, d) => <input id={id} aria-describedby={d} type="range" min={3} max={60} value={Math.min(60, r ?? 15)} onChange={(e) => setRad(e.target.value)} />}</Field></div>
          <div className="su-r"><MapPicker wheel={false} lat={a !== null && o !== null ? a : null} lon={o} radius={r && r >= 1 ? Math.min(r, 250) : 15} onPick={(x, y) => { setLat(String(x)); setLon(String(y)); setSrc("map_pick"); }} /></div>
        </div></section>
        <section ref={(e) => { secs.current[2] = e; }} hidden={!placed || !ready} inert={i !== 2} aria-label={HEADS[2]}><div className="su-step">
          <div className="su-l"><h2 tabIndex={-1}>{HEADS[2]}</h2><p>{pick ? "A starting point. You can fine-tune it by type later." : `Now: ${chosen(existing)}. Pick one below to change it, or go on to keep it.`}</p>{existing && pick ? <Button size="sm" onClick={() => setPick("")}>Keep what I have</Button> : null}</div>
          <div className="su-r su-picks">{PICKS.map((p) => <button key={p.id} type="button" aria-pressed={pick === p.id} onClick={() => setPick(p.id)}><span><b>{p.label}</b><small>{p.text}</small></span><i aria-hidden>{p.show.map((t) => <PlaneGlyph key={t} type={t} metresPerPx={1.02} heading={-90} />)}</i></button>)}</div>
        </div></section>
        <section ref={(e) => { secs.current[3] = e; }} hidden={!placed || !ready} inert={i !== 3} aria-label={HEADS[3]}><div className="su-step">
          <div className="su-l"><h2 tabIndex={-1}>{HEADS[3]}</h2><p>{push === "on" ? "This device gets alerts now. Do the same on your phone if you are on a computer." : silent ? "This tab cannot send alerts. Add Plane Alerts to your Home Screen, open it there and turn them on under Alerts." : "Your browser will ask for permission."}</p>
            {push === "on" ? <b className="su-ok">Notifications are on</b> : silent ? <Button onClick={() => go(0)}>Show me how</Button> : <Button variant="ink" size="lg" busy={push === "busy"} onClick={async () => { setPush("busy"); setErr(""); try { await enablePush(); setPush("on"); } catch (e) { setPush(""); setErr(errText(e, "Notifications could not be turned on.")); } }}>Turn on notifications</Button>}
            <Switch checked={wantDaily} disabled={Boolean(existing && !now)} onChange={setDaily} label="Send a daily summary" hint="One message with the rarest aircraft of the day." /></div>
          <div className="su-r su-demo"><p>With what you chose, one looks like this:</p><div className="su-note"><img src="/icons/icon-192.png?v=fin" alt="" width={46} height={46} /><div><b>{demo[0]} ({demo[1]}) approaching</b><span>CPA {away} km · ETA 4m 10s · {demo[2]} ft · Profile: {existing?.name ?? "Home"}</span></div></div></div>
        </div></section>
      </div></div>
      <footer className="su-foot">{err ? <Note tone="bad">{err}</Note> : null}{i === 0 && without === "asked" ? <Note tone="warn"><b>Live alerts will not work here.</b> You can look at the list of flights, but this device stays silent.</Note> : null}
        <div>{i === first ? <span /> : <Button variant="bare" onClick={() => go(i - 1)}>Back</Button>}{i === 0 && !ready ? <span className="su-hint">Setup goes on in the app.</span> : i < last ? <button type="button" className="su-hint" disabled={stuck} onClick={() => go(i + 1)}>{!stuck ? <>Scroll down to continue<ArrowDown aria-hidden /></> : lat || lon ? "That is not a place on Earth yet. Check both numbers." : "Choose a place, then scroll down to continue."}</button> : null}{i === 0 && !ready ? <Button onClick={next}>{without === "asked" ? "Go on without alerts" : "Continue without it"}</Button> : i < last ? <Button variant="ink" disabled={stuck} onClick={next}>Next</Button> : <Button variant="ink" busy={busy === "done"} disabled={!placed} onClick={() => void finish()}>Start watching</Button>}</div></footer>
    </dialog>
  );
}
