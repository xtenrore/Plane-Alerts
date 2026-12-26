import { useEffect, useMemo, useState } from "react";
import { apiPatch, apiPost } from "@/lib/api";
import { errText } from "@/lib/format";
import { typeName } from "@/lib/silhouette";
import { Button, CodeList, Empty, Field, Input, Note, Segmented, Select, Skeleton, Switch, useNotify } from "@/ui/kit";
import { Group, PageHead, SaveBar } from "@/ui/Shell";
import type { Rarity, Summary, SummaryArchive } from "./types";
import { useResource } from "./useResource";

const ZONES: string[] = (Intl as { supportedValuesOf?: (k: string) => string[] }).supportedValuesOf?.("timeZone") ?? ["Europe/Istanbul", "Europe/London", "Europe/Berlin", "America/New_York", "America/Los_Angeles", "Asia/Dubai", "Asia/Tokyo", "Australia/Sydney"];
export function ZoneInput({ value, onChange, label = "Time zone" }: { value: string; onChange: (v: string) => void; label?: string }) {
  return <><Input label={label} value={value} onChange={onChange} list="tz-list" autoComplete="off" /><datalist id="tz-list">{["UTC", ...ZONES].map((z) => <option key={z} value={z} />)}</datalist></>;
}
const status = (s: string) => ({ sent: "sent", failed: "failed", skipped: "off", pending: "waiting" }[s] ?? s ?? "off");
/** What really went out, and what did not. */
function outcome({ push_status: push, email_status: email }: { push_status?: string; email_status?: string }): ["success" | "error", string] {
  const by = [push === "sent" ? "as a notification" : "", email === "sent" ? "by email" : ""].filter(Boolean).join(" and ");
  const not = [push === "failed" ? "No device took the notification." : "", email === "failed" ? "The email did not go out." : ""].filter(Boolean).join(" ");
  if (by) return [not ? "error" : "success", `Summary sent ${by}.${not ? ` ${not}` : ""}`];
  return ["error", not || "Nothing went out. Turn on notifications on a device, or switch on email above."];
}
type Form = { r: Rarity; s: Summary };

export function SummaryTab({ onDirty }: { onDirty: (d: boolean) => void }) {
  const rar = useResource<{ rarity: Rarity; available_categories: string[] }>("/api/v7/me/rarity"), sum = useResource<{ settings: Summary }>("/api/v7/me/daily-summary"), hist = useResource<{ items: SummaryArchive[] }>("/api/v7/me/daily-summary/history");
  const base = useMemo<Form | null>(() => (rar.data && sum.data ? { r: rar.data.rarity, s: sum.data.settings } : null), [rar.data, sum.data]);
  const [f, setF] = useState<Form | null>(null), [busy, setBusy] = useState(""), [prev, setPrev] = useState<{ narrative: string; plane_count: number; local_date: string; push_status?: string; email_status?: string } | null>(null), notify = useNotify();
  useEffect(() => { if (base) setF(base); }, [base]);
  const dirty = Boolean(f && base && JSON.stringify(f) !== JSON.stringify(base));
  useEffect(() => { onDirty(dirty); return () => onDirty(false); }, [dirty, onDirty]);
  if (!f || !base) return <><PageHead title="Rarity and daily summary" />{rar.error || sum.error ? <Empty title="These settings did not load" action={<Button onClick={() => { void rar.reload(); void sum.reload(); }}>Try again</Button>}>{rar.error || sum.error}</Empty> : <Skeleton rows={6} height={56} />}</>;
  const r = (p: Partial<Rarity>) => setF({ ...f, r: { ...f.r, ...p } }), s = (p: Partial<Summary>) => setF({ ...f, s: { ...f.s, ...p } });
  const bad = !/^([01]\d|2[0-3]):[0-5]\d$/.test(f.s.send_local_time) ? "Choose a time" : !(f.s.max_planes >= 1 && f.s.max_planes <= 25) ? "List 1 to 25 aircraft" : !(f.r.novelty_window_days >= 1 && f.r.novelty_window_days <= 365) ? "The memory must be 1 to 365 days" : "";
  const save = async () => {
    setBusy("save");
    try {
      if (JSON.stringify(f.r) !== JSON.stringify(base.r)) await apiPatch("/api/v7/me/rarity", { preset: f.r.preset, min_rarity_score: f.r.min_rarity_score, categories: f.r.categories, always_rare_types: f.r.always_rare_types, always_rare_prefixes: f.r.always_rare_prefixes, ignore_types: f.r.ignore_types, novelty_window_days: f.r.novelty_window_days });
      if (JSON.stringify(f.s) !== JSON.stringify(base.s)) { const { last_sent_local_date: _, ...body } = f.s; await apiPatch("/api/v7/me/daily-summary", { enabled: body.enabled, send_local_time: body.send_local_time, timezone: body.timezone, deliver_push: body.deliver_push, deliver_email: body.deliver_email, max_planes: body.max_planes, include_ai_narrative: body.include_ai_narrative }); }
      await Promise.all([rar.reload(), sum.reload()]); notify("success", "Saved");
    } catch (e) { notify("error", errText(e, "The settings could not be saved.")); } finally { setBusy(""); }
  };
  const preview = async (deliver: boolean) => {
    setBusy(deliver ? "send" : "prev");
    try { const x = await apiPost<{ summary: NonNullable<typeof prev> }>("/api/v7/me/daily-summary/preview", { deliver }); setPrev(x.summary); if (deliver) { notify(...outcome(x.summary)); void hist.reload(); } }
    catch (e) { notify("error", errText(e, "The summary could not be made.")); } finally { setBusy(""); }
  };
  return (
    <>
      <PageHead title="Rarity and daily summary">Decide what counts as rare, and get one message a day with the best of it.</PageHead>
      <Group title="What is rare" text="Every pass gets a score from 0 to 100.">
        <Segmented label="Preset" value={f.r.preset} onChange={(v) => r({ preset: v })} options={[{ id: "rare_and_first_time", label: "Rare and first-time" }, { id: "ultra_rare", label: "Only the rarest" }, { id: "military_heavy", label: "Military and heavies" }, { id: "custom", label: "My own" }]} />
        <Field label={`Call it rare from a score of ${f.r.min_rarity_score}`} hint="A daily A320 scores near 10. A military transport passing for the first time scores above 80.">{(id, d) => <input id={id} aria-describedby={d} type="range" min={1} max={100} value={f.r.min_rarity_score} onChange={(e) => r({ min_rarity_score: +e.target.value })} />}</Field>
        <Input label="Treat an aircraft as new again after" unit="days" inputMode="numeric" value={String(f.r.novelty_window_days || "")} onChange={(v) => r({ novelty_window_days: Number(v.replace(/\D/g, "")) })} />
        <div className="field"><span className="field-label">Groups that can count as rare</span><div className="chips">{(rar.data?.available_categories ?? []).map((c) => { const on = f.r.categories.includes(c); return <Button key={c} size="sm" variant={on ? "ink" : "line"} aria-pressed={on} onClick={() => r({ categories: on ? f.r.categories.filter((x) => x !== c) : [...f.r.categories, c] })}>{c}</Button>; })}</div></div>
        <CodeList label="Always rare types" codes={f.r.always_rare_types} onChange={(v) => r({ always_rare_types: v })} suggestions={["A124", "B52", "U2", "C5M"]} placeholder="A124" />
        <Input label="Always rare callsigns starting with" hint="Separate with spaces, for example RCH or SAM." code value={f.r.always_rare_prefixes.join(" ")} onChange={(v) => r({ always_rare_prefixes: v.toUpperCase().split(/[\s,]+/) })} onBlur={() => r({ always_rare_prefixes: f.r.always_rare_prefixes.filter(Boolean) })} />
        <CodeList label="Never rare" codes={f.r.ignore_types} onChange={(v) => r({ ignore_types: v })} suggestions={["A320", "B738"]} placeholder="A320" />
      </Group>
      <Group title="Daily summary" text={f.s.last_sent_local_date ? `Last sent for ${f.s.last_sent_local_date}.` : "Nothing has been sent yet."}>
        <div className="switches"><Switch checked={f.s.enabled} onChange={(v) => s({ enabled: v })} label="Send me a summary every day" /><Switch checked={f.s.deliver_push} onChange={(v) => s({ deliver_push: v })} label="As a notification" disabled={!f.s.enabled} /><Switch checked={f.s.deliver_email} onChange={(v) => s({ deliver_email: v })} label="By email" disabled={!f.s.enabled} /><Switch checked={f.s.include_ai_narrative} onChange={(v) => s({ include_ai_narrative: v })} label="Include a short written story" disabled={!f.s.enabled} /></div>
        <div className="cols"><Input label="At" type="time" value={f.s.send_local_time.slice(0, 5)} onChange={(v) => s({ send_local_time: v })} /><ZoneInput value={f.s.timezone} onChange={(v) => s({ timezone: v })} /><Select label="List up to" value={String(f.s.max_planes)} onChange={(v) => s({ max_planes: +v })} options={[...new Set([3, 5, 10, 15, 20, 25, f.s.max_planes])].sort((a, b) => a - b).map((n) => [String(n), `${n} aircraft`])} /></div>
        {dirty ? <p className="hint">Previews use your saved settings.</p> : null}
        <div className="row-act"><Button onClick={() => void preview(false)} busy={busy === "prev"}>Preview today's</Button><Button onClick={() => void preview(true)} busy={busy === "send"}>Send it now</Button></div>
        {prev ? <div className="ai-box"><b>{prev.local_date}: {prev.plane_count} aircraft</b><p>{prev.narrative || "Nothing rare was recorded in this period."}</p></div> : null}
      </Group>
      <Group title="Earlier summaries">
        {hist.loading ? <Skeleton rows={3} /> : hist.error ? <Note tone="bad">{hist.error}</Note> : hist.data?.items.length ? <div className="arch">{hist.data.items.map((h) => <details key={h.id}><summary>{h.local_date}<span>{h.plane_count} aircraft. Push {status(h.push_status)}, email {status(h.email_status)}</span></summary><div className="body">{h.ai_narrative ? <p>{h.ai_narrative}</p> : null}{h.top_planes?.length ? <div className="tbl-wrap"><table className="tbl"><thead><tr><th>Time</th><th>Flight</th><th>Aircraft</th><th className="r">Rarity</th></tr></thead><tbody>{h.top_planes.map((p, i) => <tr key={i}><td className="num">{p.local_time}</td><td className="mono">{p.callsign}</td><td>{typeName(p.aircraft_type) || p.aircraft_type}</td><td className="r num">{p.rarity_score}</td></tr>)}</tbody></table></div> : null}</div></details>)}</div> : <Empty title="No summaries yet">The first one arrives at the time you choose above.</Empty>}
      </Group>
      <SaveBar dirty={dirty} busy={busy === "save"} error={bad} onSave={() => void save()} onReset={() => setF(base)} />
    </>
  );
}
