import { useState } from "react";
import { apiDelete, apiPatch, apiPost } from "@/lib/api";
import { errText, int } from "@/lib/format";
import { Button, Empty, Input, Note, Skeleton, Switch, useNotify } from "@/ui/kit";
import { Confirm, Group, PageHead } from "@/ui/Shell";
import type { NodeRow } from "./types";
import { useResource } from "./useResource";

export function Nodes() {
  const res = useResource<{ nodes: NodeRow[] }>("/api/v7/nodes", 30_000), notify = useNotify();
  const [code, setCode] = useState(""), [handle, setHandle] = useState(""), [region, setRegion] = useState(""), [pub, setPub] = useState(false), [busy, setBusy] = useState(""), [err, setErr] = useState("");
  const run = async (k: string, fn: () => Promise<void>, fail: string) => { setBusy(k); setErr(""); try { await fn(); await res.reload(); } catch (e) { setErr(errText(e, fail)); } finally { setBusy(""); } };
  return (
    <>
      <PageHead title="Stations">Pair a Plane Alerts server you host yourself and reach it from anywhere.</PageHead>
      {err ? <Note tone="bad">{err}</Note> : null}
      <Group title="Pair a station" text={<>Install Plane Alerts on a PC or Raspberry Pi. Its setup page shows a six-digit code that lasts a few minutes.</>}>
        <form style={{ display: "grid", gap: 18 }} onSubmit={(e) => { e.preventDefault(); void run("pair", async () => { await apiPost("/api/v7/nodes/pair", { pairing_code: code, display_handle: handle, region_label: region, public_opt_in: pub }); notify("success", "Station paired"); setCode(""); }, "Pairing did not work. Check the code and try again."); }}>
          <div className="cols"><Input label="Pairing code" code value={code} onChange={(v) => setCode(v.replace(/\D/g, "").slice(0, 6))} inputMode="numeric" required autoComplete="off" /><Input label="Name on the board" value={handle} onChange={setHandle} maxLength={40} placeholder="@yourname" /><Input label="Region" value={region} onChange={setRegion} maxLength={60} placeholder="Marmara" hint="Keep it broad." /></div>
          <Switch checked={pub} onChange={setPub} label="Show on the public board" hint="Shares totals, name and region. You can change this later." />
          <div><Button type="submit" variant="sign" busy={busy === "pair"} disabled={code.length !== 6}>Pair station</Button></div>
        </form>
      </Group>
      <Group title="Your stations">
        {res.loading ? <Skeleton rows={2} height={60} /> : res.error && !res.data ? <Note tone="warn">{res.error}</Note> : res.data?.nodes.length ? <ul className="rows">{res.data.nodes.map((n) => <li key={n.id}><div className="rw"><b><span className={`lamp ${n.is_online ? "on" : "off"}`} /> {n.node_name || n.display_handle}</b><span>{n.is_online ? "Online" : "Offline"}, {int(n.total_passes_detected)} passes, {int(n.total_rare_passes)} rare{n.region_label ? `, ${n.region_label}` : ""}</span></div><Button size="sm" busy={busy === `p${n.id}`} onClick={() => void run(`p${n.id}`, async () => { await apiPatch(`/api/v7/nodes/${n.id}`, { public_opt_in: !n.public_opt_in }); notify("success", n.public_opt_in ? "Taken off the public board" : "Now on the public board"); }, "Could not change the station.")}>{n.public_opt_in ? "Take off the board" : "Show on the board"}</Button><Confirm ask="Really unpair?" busy={busy === n.id} onYes={() => void run(n.id, async () => { await apiDelete(`/api/v7/nodes/${n.id}`); notify("success", "Station unpaired"); }, "Could not unpair the station.")}>Unpair</Confirm></li>)}</ul> : <Empty title="No stations paired">You do not need one. This server already watches the sky for you.</Empty>}
      </Group>
    </>
  );
}
