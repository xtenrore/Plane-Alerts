import { useEffect, useState } from "react";
import { AppWindow, Copy, Ellipsis, EllipsisVertical, Menu, MonitorDown, Share, SquarePlus } from "lucide-react";
import { install, useInstall } from "@/lib/install";
import { Button, Note, useNotify } from "@/ui/kit";
import { type Art, type Place, STEPS } from "./homescreen";
import "./homescreen.css";

const ICONS = { share: Share, dots: Ellipsis, vdots: EllipsisVertical, menu: Menu, plus: SquarePlus, install: MonitorDown, browser: AppWindow };
/** A small piece of the phone, with the place to tap marked in green. */
function Drawing({ art }: { art: Art }) {
  if (art.kind === "bar") { const I = ICONS[art.icon]; return <div className={`hs-art hs-bar ${art.at}`} aria-hidden><i className="hs-page" /><div><span>planealerts</span><b className="hs-tap"><I /></b></div></div>; }
  if (art.kind === "list") { const I = ICONS[art.icon]; return <div className="hs-art hs-list" aria-hidden><i /><b className="hs-tap"><span>{art.row}</span><I /></b><i /></div>; }
  if (art.kind === "add") return <div className="hs-art hs-add" aria-hidden><div><span>Cancel</span><b className="hs-tap">Add</b></div><p><img src="/icons/icon-192.png?v=fin" alt="" />Plane Alerts</p></div>;
  return <div className="hs-art hs-home" aria-hidden>{[0, 1, 2, 3].map((n) => <i key={n} />)}<b className="hs-tap"><img src="/icons/icon-192.png?v=fin" alt="" /></b><i /><i /><i /></div>;
}
function QrCode({ text }: { text: string }) {
  const [d, setD] = useState<{ n: number; path: string } | null>(null);
  useEffect(() => {
    let on = true;
    void import("qrcode-generator").then(({ default: qr }) => {
      const q = qr(0, "M"); q.addData(text); q.make(); const n = q.getModuleCount(); let path = "";
      for (let y = 0; y < n; y++) for (let x = 0; x < n; x++) if (q.isDark(y, x)) path += `M${x} ${y}h1v1h-1z`;
      if (on) setD({ n, path });
    }).catch(() => { /* the address is written below it */ });
    return () => { on = false; };
  }, [text]);
  return <div className="hs-qr">{d ? <svg viewBox={`-4 -4 ${d.n + 8} ${d.n + 8}`} role="img" aria-label="QR code with the address of this site" shapeRendering="crispEdges"><rect x={-4} y={-4} width={d.n + 8} height={d.n + 8} fill="#fff" /><path d={d.path} fill="#0b0d10" /></svg> : null}</div>;
}
export function HomeScreen({ place }: { place: Place }) {
  const offer = useInstall(), notify = useNotify(), address = `${location.origin}/app`;
  if (place === "desktop") return <div className="hs-desk"><QrCode text={address} /><p>Point the camera of your phone at the code. It opens <b>{location.host}</b>, and the steps for your phone are shown there.</p></div>;
  const copy = async () => { try { await navigator.clipboard.writeText(address); notify("success", "Address copied"); } catch { notify("error", `Copying is not allowed here. The address is ${address}`); } };
  return (
    <div className="hs">
      {offer === "done" ? <Note tone="go">Installed. Open Plane Alerts from the new icon.</Note> : offer === "ready" ? <Button variant="ink" size="lg" onClick={() => void install().catch(() => notify("error", "Your browser did not open its window. Use the steps below."))}><MonitorDown aria-hidden />Install the app</Button> : null}
      {offer === "done" ? null : <ol>{STEPS[place].map((s) => <li key={s.text}><Drawing art={s.art} /><div><b>{s.text}</b>{s.note ? <small>{s.note}</small> : null}</div></li>)}</ol>}
      {place.endsWith("_inside") ? <Button onClick={() => void copy()}><Copy aria-hidden />Copy the address</Button> : null}
    </div>
  );
}
