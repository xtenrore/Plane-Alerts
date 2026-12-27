import { useEffect, useMemo, useState } from "react";
import { Check, LocateFixed, Plus } from "lucide-react";
import { apiDelete, apiPatch, apiPost } from "@/lib/api";
import { errText, icaoTokens, plural } from "@/lib/format";
import { Button, CodeList, Empty, Field, Input, Note, PlaneGlyph, Segmented, Select, Skeleton, Switch, useNotify } from "@/ui/kit";
import { MapPicker, whereAmI } from "@/ui/MapPicker";
import { Confirm, Group, PageHead, SaveBar } from "@/ui/Shell";
import type { Profile, ProfilesRes } from "./types";
import { ALL, CAT_TYPE, type Draft, num, payload, PRESETS, problem, toDraft } from "./profile";

const SUGGEST = ["A388", "B744", "B748", "B77W", "A35K", "A124", "C17", "F35", "GLEX", "B52"], MUTE = ["B738", "A320", "A321", "A20N", "C172", "P28A"];
const airlineCodes = (raw: string) => [...new Set(raw.toUpperCase().split(/[\s,;]+/).filter((x) => /^[A-Z0-9]{2,3}$/.test(x)))];

interface AiDraft { status: string; message: string; question?: string; draft?: { name?: string; rules?: { custom_summary?: string[] } }; profile?: { id: string; name: string } | null; changes?: string[] }
function AiBox({ profiles, onDone }: { profiles: Profile[]; onDone: (id: string) => Promise<void> }) {
  const [text, setText] = useState(""), [name, setName] = useState(""), [into, setInto] = useState(""), [busy, setBusy] = useState(""), [res, setRes] = useState<AiDraft | null>(null), [err, setErr] = useState(""), notify = useNotify();
  const place = profiles.find((p) => p.is_active), to = res?.profile;
  const draft = async (where = into) => { setBusy("draft"); setErr(""); setInto(where); try { setRes(await apiPost("/api/v7/me/profiles/ai-draft", { prompt: text, profile_name: name.trim() || "My rules", profile_id: where || undefined })); } catch (e) { setErr(errText(e, "The draft could not be made.")); } finally { setBusy(""); } };
  const apply = async () => {
    setBusy("apply"); setErr("");
    try { const r = await apiPost<{ profile_id: string }>("/api/v7/me/profiles/ai-apply", { draft: res!.draft, ...(to ? { profile_id: to.id } : { latitude: place?.latitude ?? undefined, longitude: place?.longitude ?? undefined, activate: true }) }); notify("success", to ? `${to.name} is changed` : "Profile created and switched on"); setRes(null); setText(""); await onDone(r.profile_id); }
    catch (e) { setErr(errText(e, "The profile could not be saved.")); } finally { setBusy(""); }
  };
  const lines = to ? res?.changes : res?.draft?.rules?.custom_summary;
  return (
    <div className="ai-box">
      <Field label="Describe what you want to hear about" hint="Written in your own words. You see the rules before anything is saved.">{(id, d) => <textarea id={id} aria-describedby={d} className="in" maxLength={1000} value={text} placeholder={profiles.length ? `Add A380s and 747s to my ${profiles[0].name} profile` : "Only A380s and 747s below 10,000 ft, but not from my local airline"} onChange={(e) => { setText(e.target.value); setRes(null); }} />}</Field>
      {profiles.length ? <Select label="Where it goes" value={into} onChange={(v) => { setInto(v); setRes(null); }} options={[["", "Into the profile I name, or else a new one"], ...profiles.map((p): [string, string] => [p.id, `Into ${p.name}`]), ["new", "Into a new profile"]]} /> : null}
      {!into || into === "new" ? <Input label="Name for a new profile" value={name} onChange={setName} maxLength={40} placeholder="My rules" /> : null}
      <div className="row-act"><Button onClick={() => void draft()} busy={busy === "draft"} disabled={text.trim().length < 2}>Draft the rules</Button></div>
      {err ? <Note tone="bad">{err}</Note> : null}
      {res ? res.status === "ready" && res.draft ? <><b>{to ? `Changes to ${to.name}` : `New profile: ${res.draft.name || "My rules"}`}</b>{lines?.length ? <ul className="bul">{lines.map((l) => <li key={l}>{l}</li>)}</ul> : <p>{res.message}</p>}<div className="row-act">{to && !lines?.length ? null : <Button variant="ink" onClick={() => void apply()} busy={busy === "apply"}>{to ? `Change ${to.name}` : "Create this profile"}</Button>}{to ? <Button onClick={() => void draft("new")} busy={busy === "draft"}>Make a new profile instead</Button> : null}<Button variant="bare" onClick={() => setRes(null)}>Discard</Button></div></> : <Note tone="warn">{res.question || res.message}</Note> : null}
    </div>
  );
}

function Editor({ data, profile, onSaved, onGone, onDirty }: { data: ProfilesRes; profile?: Profile; onSaved: (id?: string) => Promise<void>; onGone: () => Promise<void>; onDirty: (d: boolean) => void }) {
  const base = useMemo(() => toDraft(profile), [profile]), [d, setD] = useState<Draft>(base), [busy, setBusy] = useState(""), [typeKey, setTypeKey] = useState(""), [typeAir, setTypeAir] = useState(""), [air, setAir] = useState(""), notify = useNotify();
  const baseKey = JSON.stringify(base);
  const [seenBase, setSeenBase] = useState(baseKey);
  const dirty = !profile || JSON.stringify(d) !== seenBase;
  // A background refresh may bring new server values. Adopt them only when there is nothing unsaved.
  useEffect(() => { if (baseKey !== seenBase && !(JSON.stringify(d) !== seenBase)) { setD(base); } if (baseKey !== seenBase && JSON.stringify(d) === seenBase) setSeenBase(baseKey); }, [baseKey]); // eslint-disable-line
  useEffect(() => { onDirty(dirty && Boolean(profile)); return () => onDirty(false); }, [dirty, onDirty, profile]);
  const set = <K extends keyof Draft>(k: K) => (v: Draft[K]) => setD((p) => ({ ...p, [k]: v }));
  const f = (patch: Partial<Draft["filter"]>) => setD((p) => ({ ...p, filter: { ...p.filter, ...patch } }));
  const cats = d.filter.selected_categories, bad = problem(d);
  const toggle = (c: string) => f({ selected_categories: c === ALL ? (cats.includes(ALL) ? [] : [ALL]) : cats.includes(c) ? cats.filter((x) => x !== c) : [...cats.filter((x) => x !== ALL), c] });
  const run = async (k: string, fn: () => Promise<void>, fail: string) => { setBusy(k); try { await fn(); } catch (e) { notify("error", errText(e, fail)); } finally { setBusy(""); } };
  const save = () => run("save", async () => {
    const body = payload(d, profile?.rules);
    const r = profile ? await apiPatch<{ profile: Profile }>(`/api/v7/me/profiles/${profile.id}`, body) : await apiPost<{ profile: Profile }>("/api/v7/me/profiles", { ...body, activate: true });
    if (d.mode !== (r.profile.location_mode || "fixed") || (d.mode === "live" && num(d.every) !== r.profile.location_interval_minutes)) await apiPatch("/api/v7/me/location/mode", { profile_id: r.profile.id, location_mode: d.mode, location_interval_minutes: num(d.every) || 5 });
    setSeenBase(JSON.stringify(d)); notify("success", profile ? "Saved" : "Profile created and switched on"); await onSaved(r.profile.id);
  }, "The profile could not be saved.");
  const lat = num(d.lat), lon = num(d.lon), ok = (v: number | null, m: number) => v !== null && Number.isFinite(v) && Math.abs(v) <= m;
  const place = (a: number, o: number) => setD((p) => ({ ...p, lat: String(a), lon: String(o) }));
  return (
    <div className="prof-ed">
      <div className="prof-top"><h2>{profile ? profile.name : "New profile"}</h2>{profile ? <div className="row-act">{profile.is_active ? <span className="loc">In use</span> : <Button size="sm" variant="ink" busy={busy === "act"} onClick={() => void run("act", async () => { await apiPost(`/api/v7/me/profiles/${profile.id}/activate`); notify("success", `${profile.name} is now in use`); await onSaved(profile.id); }, "Could not switch profile.")}>Use this profile</Button>}<Confirm ask={profile.is_active && data.profiles.length > 1 ? "Delete the one in use?" : "Really delete?"} busy={busy === "del"} onYes={() => void run("del", async () => {
        const next = profile.is_active ? data.profiles.find((x) => x.id !== profile.id) : undefined;
        await apiDelete(`/api/v7/me/profiles/${profile.id}`); if (next) await apiPost(`/api/v7/me/profiles/${next.id}/activate`);
        notify("success", next ? `Deleted. ${next.name} is now in use` : "Deleted"); await onGone();
      }, "Could not delete the profile.")}>Delete</Confirm></div> : null}</div>
      <Group title="Place" text="Click the map or drag the marker. The circle is how close an aircraft must come.">
        <Input label="Name" value={d.name} onChange={set("name")} maxLength={40} />
        <MapPicker lat={ok(lat, 90) ? lat : null} lon={ok(lon, 180) ? lon : null} radius={Math.min(250, Math.max(1, num(d.radius) || 15))} onPick={place} />
        <div className="cols"><Input label="Latitude" value={d.lat} onChange={set("lat")} inputMode="decimal" /><Input label="Longitude" value={d.lon} onChange={set("lon")} inputMode="decimal" /><Input label="Radius" value={d.radius} onChange={set("radius")} inputMode="decimal" unit="km" /></div>
        <input type="range" aria-label="Radius in kilometres" min={1} max={100} value={Math.min(100, num(d.radius) || 1)} onChange={(e) => set("radius")(e.target.value)} />
        <div className="row-act"><Button size="sm" busy={busy === "gps"} onClick={() => void run("gps", async () => { const p = await whereAmI(); place(+p.coords.latitude.toFixed(5), +p.coords.longitude.toFixed(5)); }, "Your position could not be found.")}>{busy === "gps" ? null : <LocateFixed aria-hidden />}Use my position</Button></div>
        <Field label="When you move">{() => <Segmented label="When you move" value={d.mode} onChange={set("mode")} options={[{ id: "fixed", label: "Stay here" }, { id: "live", label: "Follow me" }, { id: "smart_15km", label: "Follow when needed" }]} />}</Field>
        {d.mode !== "fixed" ? <><Note tone="warn">Phones stop sharing position when the app is closed. This only works while Plane Alerts is open.</Note>{d.mode === "live" ? <Input label="Update every" value={d.every} onChange={set("every")} inputMode="numeric" unit="min" /> : <p className="hint">Your position is read only when a matching aircraft could reach a 15 km circle around you.</p>}</> : null}
      </Group>
      <Group title="Aircraft" text="Pick groups, then fine-tune with type codes.">
        <div className="chips">{PRESETS.map((p) => <Button key={p.id} size="sm" onClick={() => f({ selected_categories: p.cats.filter((c) => c === ALL || data.available_categories.includes(c)) })}>{p.label}</Button>)}</div>
        <ul className="cats">{data.category_catalog.map((c) => { const on = cats.includes(c.name); return <li key={c.name}><button type="button" role="checkbox" aria-checked={on} onClick={() => toggle(c.name)}><PlaneGlyph type={CAT_TYPE[c.name]} size={40} /><span><b>{c.name}</b><small>{c.description}</small></span><i aria-hidden><Check /></i></button></li>; })}</ul>
        <CodeList label="Always include these types" codes={d.filter.custom_aircraft} onChange={(v) => f({ custom_aircraft: v })} suggestions={SUGGEST} placeholder="A388" />
        <CodeList label="Never alert for these types" codes={d.filter.disabled_types} onChange={(v) => f({ disabled_types: v })} suggestions={MUTE} placeholder="B738" />
      </Group>
      <Group title="Airlines to mute" text="Three-letter ICAO codes, such as THY or RYR.">
        <Field label="Mute everywhere">{(id) => <div className="with-btn"><input id={id} className="in code" value={air} placeholder="THY" onChange={(e) => setAir(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); setD((p) => ({ ...p, airlines: [...new Set([...p.airlines, ...airlineCodes(air)])] })); setAir(""); } }} /><Button disabled={!airlineCodes(air).length} onClick={() => { setD((p) => ({ ...p, airlines: [...new Set([...p.airlines, ...airlineCodes(air)])] })); setAir(""); }}>Add</Button></div>}</Field>
        {d.airlines.length ? <div className="chips">{d.airlines.map((a) => <Button key={a} size="sm" onClick={() => set("airlines")(d.airlines.filter((x) => x !== a))} aria-label={`Stop muting ${a}`}>{a} ×</Button>)}</div> : null}
        <div className="cols"><Input label="Only on this type" code value={typeKey} onChange={setTypeKey} placeholder="A320" maxLength={4} /><Input label="Mute these airlines" code value={typeAir} onChange={setTypeAir} placeholder="THY PGT" /><div className="field"><span className="field-label">&nbsp;</span><Button disabled={!icaoTokens(typeKey).length || !airlineCodes(typeAir).length} onClick={() => { const t = icaoTokens(typeKey)[0]; setD((p) => ({ ...p, byType: { ...p.byType, [t]: [...new Set([...(p.byType[t] ?? []), ...airlineCodes(typeAir)])] } })); setTypeKey(""); setTypeAir(""); }}>Add rule</Button></div></div>
        {Object.keys(d.byType).length ? <div className="chips">{Object.entries(d.byType).map(([t, a]) => <Button key={t} size="sm" aria-label={`Remove rule for ${t}`} onClick={() => { const n = { ...d.byType }; delete n[t]; set("byType")(n); }}>{t}: {a.join(", ")} ×</Button>)}</div> : null}
      </Group>
      <Group title="Limits" text="Leave empty for no limit.">
        <div className="cols"><Input label="Lowest height" unit="ft" value={d.minAlt} onChange={set("minAlt")} inputMode="numeric" /><Input label="Highest height" unit="ft" value={d.maxAlt} onChange={set("maxAlt")} inputMode="numeric" /><Input label="Lowest angle above horizon" unit="°" value={d.minElev} onChange={set("minElev")} inputMode="decimal" /></div>
        <Select label="In cloud or darkness" value={d.poor} onChange={(v) => set("poor")(v as Draft["poor"])} options={[["alert_with_warning", "Alert me and say it may be hard to see"], ["suppress", "Do not alert me"]]} />
        {data.receiver ? <Switch checked={d.receiver} onChange={set("receiver")} label="Use my receiver" hint={!d.receiver ? "Your receiver is not used. Positions come from the public sources." : data.receiver.heard ? "Aircraft your own receiver hears come first. The public sources fill in the rest." : "Your receiver has been silent for a minute, so the public sources are used until it is back."} /> : null}
        <Switch checked={d.notify} onChange={set("notify")} label="Send alerts for this profile" hint="Off keeps the list on Overview but stops the notifications." />
        {profile?.rules?.custom_summary?.length ? <Note>Written rules also apply: {profile.rules.custom_summary.join(". ")}.</Note> : null}
      </Group>
      {profile ? <SaveBar dirty={dirty} busy={busy === "save"} error={bad} onSave={() => void save()} onReset={() => setD(toDraft(profile))} /> : <div className="row-act"><Button variant="sign" size="lg" onClick={() => void save()} busy={busy === "save"} disabled={Boolean(bad)}>Create profile</Button>{bad ? <span className="hint">{bad}.</span> : null}</div>}
    </div>
  );
}

export function Profiles({ data, error, loading, reload, onDirty }: { data: ProfilesRes | null; error: string; loading: boolean; reload: () => Promise<void>; onDirty: (d: boolean) => void }) {
  const [sel, setSel] = useState<string | null>(null), [ai, setAi] = useState(false), [dirty, setDirty] = useState(false);
  const mark = useMemo(() => (d: boolean) => { setDirty(d); onDirty(d); }, [onDirty]);
  if (loading) return <><PageHead title="Profiles" /><Skeleton rows={6} height={60} /></>;
  if (!data) return <><PageHead title="Profiles" /><Empty title="Profiles did not load" action={<Button onClick={() => void reload()}>Try again</Button>}>{error}</Empty></>;
  const cur = sel === "new" ? undefined : data.profiles.find((p) => p.id === sel) ?? data.profiles.find((p) => p.is_active) ?? data.profiles[0];
  const pick = (id: string) => { if (dirty && !window.confirm("Leave without saving your changes?")) return; setSel(id); };
  return (
    <>
      <PageHead title="Profiles" actions={<Button onClick={() => setAi(!ai)} aria-expanded={ai}>Describe it in words</Button>}>A place, a radius and the aircraft you care about. One profile is in use at a time.</PageHead>
      {ai ? <AiBox profiles={data.profiles} onDone={async (id) => { setAi(false); await reload(); setSel(id); }} /> : null}
      <div className="prof">
        <div className="prof-list">{data.profiles.map((p) => <button key={p.id} type="button" aria-current={cur?.id === p.id ? "true" : undefined} onClick={() => pick(p.id)}><b>{p.name}{p.is_active ? <span className="lamp on" title="In use" /> : null}</b><span>{p.radius_km} km, {p.filter?.selected_categories.includes(ALL) ? "everything" : plural((p.filter?.selected_categories.length ?? 0), "group")}{p.notifications_enabled ? "" : ", muted"}</span></button>)}<Button size="sm" onClick={() => pick("new")}><Plus aria-hidden />New profile</Button></div>
        <Editor key={cur?.id ?? "new"} data={data} profile={cur} onDirty={mark} onSaved={async (id) => { await reload(); if (id) setSel(id); }} onGone={async () => { setSel(null); await reload(); }} />
      </div>
    </>
  );
}
