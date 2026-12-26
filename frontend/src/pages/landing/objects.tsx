import { API } from "@/lib/api";
import photo from "../../assets/landing-photo.webp";
import { useEffect, useState } from "react";

/* Six real things, each made of its own material: glass, paper, a camera screen, listing paper, a chat and a circuit board. */

export function Phone() {
  return (
    <div className="ph">
      <div className="ph-body"><i className="ph-key k1" /><i className="ph-key k2" /><i className="ph-key k3" /><i className="ph-key k4" />
        <div className="ph-glass">
          <div className="ph-top"><span>17:42</span><b className="ph-isl" /><span className="ph-sig"><svg viewBox="0 0 62 14"><g fill="currentColor"><rect x="0" y="9" width="3" height="4" rx="1" /><rect x="4.6" y="6.6" width="3" height="6.4" rx="1" /><rect x="9.2" y="3.8" width="3" height="9.2" rx="1" /><rect x="13.8" y="1" width="3" height="12" rx="1" /><path d="M23 5.400a8.700 8.700 0 0 1 12 0l-1.500 1.600a6.500 6.500 0 0 0-9 0Zm2.700 2.900a4.800 4.800 0 0 1 6.600 0L29 11.900Z" /><rect x="42" y="1.500" width="17" height="11" rx="3.400" fill="none" stroke="currentColor" opacity=".45" /><rect x="43.600" y="3.100" width="11.500" height="7.800" rx="1.900" /><rect x="60" y="5" width="1.600" height="4" rx=".8" opacity=".5" /></g></svg></span></div>
          <div className="ph-date">Thursday 24 December</div><div className="ph-time">17:42</div>
        </div>
      </div>
      <div className="ph-note"><img src="/icons/icon-192.png?v=fin" alt="" width={44} height={44} /><div><p><b>SIA322 (A388) approaching</b><time>now</time></p><span>CPA 2.1 km · ETA 4m 10s · 11,200 ft · 298 kt · Profile: Home</span></div></div>
    </div>
  );
}

const STRIPS: [string, string, string, string, string][] = [
  ["04", "SIA322", "A388", "2.1", "high"], ["11", "CLX74R", "B748", "6.4", "medium"], ["19", "RCH284", "C17", "8.9", "medium"], ["33", "DLH4KT", "A20N", "3.0", "low"], ["52", "UPS209", "B763", "11.2", "low"],
];
/** Paper progress strips in their holders, the way a control tower still keeps its traffic in order. */
export function StripBay() {
  return (
    <div className="bay">
      <div className="bay-head"><span>min</span><span>flight</span><span>type</span><span>closest</span><span>sure</span></div>
      {STRIPS.map(([m, f, t, c, k]) => <div key={f} className={`strip ${k}`}><i /><div><b>{m}</b><strong>{f}</strong><span>{t}</span><span>{c} km</span><em>{k}</em></div></div>)}
    </div>
  );
}

export function CameraBack() {
  return (
    <div className="cam">
      <div className="cam-top"><i className="cam-shoe" /><i className="cam-dial" /><i className="cam-dial two" /></div>
      <div className="cam-body">
        <div className="cam-eye"><i /></div>
        <div className="cam-screen"><img src={photo} alt="" width={1500} height={1000} />
          <span className="cam-af"><i /><i /><i /><i /></span>
          <div className="cam-osd"><span>1/2000</span><span>f/8</span><span>ISO 200</span><span>400 mm</span></div>
        </div>
        <div className="cam-side"><i className="cam-btn" /><i className="cam-stick" /><i className="cam-wheel"><b /></i><i className="cam-btn" /><i className="cam-btn low" /></div>
      </div>
    </div>
  );
}

const Q = "/api/v1/visibility?lat=0&lon=0";
interface Vis { solar_elevation_deg?: number; is_dark?: boolean; is_twilight?: boolean; cloud_cover_pct?: number | null; badge_text?: string; timestamp_utc?: string }
/** Tractor-fed listing paper with a live answer printed on it. */
export function Printout() {
  const [r, setR] = useState<{ status: number; ms: number; body: Vis } | null>(null), [bad, setBad] = useState(false);
  useEffect(() => {
    let on = true; const t = performance.now();
    fetch(API + Q, { headers: { Accept: "application/json" } }).then(async (x) => { const body = await x.json(); if (on) setR({ status: x.status, ms: performance.now() - t, body }); }).catch(() => { if (on) setBad(true); });
    return () => { on = false; };
  }, []);
  const b = r?.body, rows: [string, string][] = b && r.status === 200 ? [["latitude", "0.0"], ["longitude", "0.0"], ["timestamp_utc", `"${String(b.timestamp_utc ?? "").slice(0, 19)}Z"`], ["solar_elevation_deg", String(b.solar_elevation_deg)], ["is_dark", String(b.is_dark)], ["is_twilight", String(b.is_twilight)], ["cloud_cover_pct", String(b.cloud_cover_pct ?? null)], ["badge_text", `"${b.badge_text ?? ""}"`]] : [];
  return (
    <div className="lst"><i className="lst-h" /><i className="lst-h r" />
      <pre>{`GET ${Q}\n`}<b>{bad ? "no answer from the server just now" : r ? `HTTP ${r.status}   ${Math.round(r.ms)} ms` : "..."}</b>{"\n\n"}{rows.length ? <>{"{\n"}{rows.map(([k, v], i) => `  "${k}": ${v}${i < rows.length - 1 ? "," : ""}\n`)}{"}"}</> : "\n\n\n\n\n\n\n\n\n"}</pre>
    </div>
  );
}

export function ChatWindow() {
  return (
    <div className="tg">
      <div className="tg-head"><svg viewBox="0 0 24 24" className="tg-back"><path d="M15 5l-7 7 7 7" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" /></svg><img src="/icons/icon-192.png?v=fin" alt="" width={40} height={40} /><p><b>Plane Alerts</b><span>bot</span></p></div>
      <div className="tg-wall">
        <span className="tg-day">Today</span>
        <div className="tg-b in"><b>SIA322 (A388) approaching</b><br />CPA 2.1 km · ETA 4m 10s · 11,200 ft · 298 kt<br />Type: <code>A388</code> · Rarity: 93/100<br /><u>Track live</u><time>17:42</time></div>
        <div className="tg-b out">/next60<time>17:43 <svg viewBox="0 0 18 10"><path d="M1 5.500 4 8.500 10.500 1.500M7.500 8 8 8.500 14.500 1.500" fill="none" stroke="currentColor" strokeWidth="1.500" strokeLinecap="round" /></svg></time></div>
      </div>
      <div className="tg-foot"><span>Message</span><svg viewBox="0 0 24 24"><path d="M12 15a3 3 0 0 0 3-3V6a3 3 0 0 0-6 0v6a3 3 0 0 0 3 3Zm6-3a6 6 0 0 1-12 0M12 18v3" fill="none" stroke="currentColor" strokeWidth="1.700" strokeLinecap="round" /></svg></div>
    </div>
  );
}

const PINS = Array.from({ length: 20 }, (_, i) => i);
function Board() {
  return (
    <svg className="pi" viewBox="0 0 850 560" aria-hidden>
      <rect x="4" y="4" width="842" height="552" rx="30" fill="#0b6b3a" /><rect x="4" y="4" width="842" height="552" rx="30" fill="none" stroke="#0a5a31" strokeWidth="4" />
      <g fill="none" stroke="#138a4d" strokeWidth="3"><path d="M330 330V430H250V500M360 330V450H420V520M250 250H150V350H70M250 280H180V390H90M460 200H560V130M460 230H600V330M400 160V110H330M430 330V390H580V430" /><path d="M300 160V120H200M340 160V95H520" /></g>
      {[[34, 34], [34, 526], [618, 34], [618, 526]].map(([x, y]) => <g key={`${x}${y}`}><circle cx={x} cy={y} r="19" fill="#d9c98d" /><circle cx={x} cy={y} r="11" fill="#fff" /></g>)}
      <rect x="66" y="16" width="532" height="46" rx="3" fill="#15181b" />{PINS.map((i) => <g key={i} fill="#d8c27a"><rect x={76 + i * 26} y="22" width="11" height="11" /><rect x={76 + i * 26} y="44" width="11" height="11" /></g>)}
      <rect x="250" y="160" width="212" height="172" rx="8" fill="#c9ced2" /><rect x="262" y="172" width="188" height="148" rx="4" fill="#dfe3e6" /><path d="M262 172h188l-60 148H262Z" fill="#eceff1" /><text x="356" y="238" textAnchor="middle" fontSize="17" fontWeight="700" fill="#69737a">QUAD CORE</text><text x="356" y="262" textAnchor="middle" fontSize="15" fill="#69737a">64-BIT</text>
      <rect x="96" y="160" width="112" height="130" rx="4" fill="#191c1f" /><text x="152" y="230" textAnchor="middle" fontSize="15" fill="#8a9298">8 GB</text>
      <rect x="500" y="190" width="86" height="86" rx="4" fill="#191c1f" /><rect x="510" y="340" width="70" height="70" rx="4" fill="#191c1f" />
      <g fill="#b9bfc4"><rect x="668" y="28" width="186" height="140" rx="5" /><rect x="668" y="206" width="186" height="140" rx="5" /><rect x="680" y="386" width="174" height="146" rx="5" /></g>
      <g fill="#8f979d"><rect x="668" y="28" width="186" height="14" /><rect x="668" y="206" width="186" height="14" /><rect x="680" y="386" width="174" height="14" /></g><g fill="#1c5fd0"><rect x="842" y="48" width="12" height="44" /><rect x="842" y="106" width="12" height="44" /></g><g fill="#22272b"><rect x="842" y="226" width="12" height="44" /><rect x="842" y="284" width="12" height="44" /><rect x="838" y="414" width="16" height="92" /></g>
      <g fill="#b9bfc4"><rect x="70" y="506" width="84" height="54" rx="8" /><rect x="214" y="500" width="70" height="60" rx="4" /><rect x="330" y="500" width="70" height="60" rx="4" /></g>
      {[[480, 110], [510, 110], [540, 110], [480, 440], [480, 466], [120, 330], [146, 330], [220, 110], [600, 440], [600, 470], [560, 440]].map(([x, y]) => <g key={`${x}-${y}`}><rect x={x} y={y} width="17" height="10" fill="#b28f5f" /><rect x={x} y={y} width="4" height="10" fill="#dfe3e6" /><rect x={x + 13} y={y} width="4" height="10" fill="#dfe3e6" /></g>)}
      <circle cx="56" cy="440" r="6" fill="#37e07f" /><circle cx="56" cy="462" r="6" fill="#e3362b" />
    </svg>
  );
}
export function PiAndTerminal() {
  return (
    <div className="rig"><Board />
      <div className="term"><div className="term-bar"><i /><i /><i /><span>pi@raspberrypi: ~</span></div>
        <pre><b>$ sudo bash setup-raspberry-pi.sh</b>{`\nRaspberry Pi: Raspberry Pi 5 Model B Rev 1.0\nRAM: 8063 MB; available install filesystem: 51840 MB\nDetected local ADS-B service: readsb\nInstalling the latest stable release...\nCloning into '/opt/plane-alerts'...`}<br /><i className="term-c" /></pre></div>
    </div>
  );
}
