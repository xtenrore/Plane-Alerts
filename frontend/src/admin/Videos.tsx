import { useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { ChevronDown, Copy, ExternalLink, Upload } from "lucide-react";
import { apiDelete, apiPatch, apiPost, copyToClipboard } from "@/lib/api";
import { errText, int, plural } from "@/lib/format";
import { useResource } from "@/app/useResource";
import { Button, Dialog, Empty, Field, Input, Note, Segmented, Skeleton, useNotify } from "@/ui/kit";
import { Confirm, Group, PageHead } from "@/ui/Shell";

type Status = "draft" | "approved" | "scheduled" | "uploading" | "published" | "failed" | "rejected";
interface Video { id: string; name: string; title: string; description: string; tags: string[]; size: number; rev: number; status: Status; publish_at: string | null; note: string; tries: number; youtube_id: string; published_at: string | null; privacy: string; processed: boolean; views: number | null; likes: number | null; watched_pct: number | null; has_file: boolean; has_cover: boolean; fixed: boolean; hidden: boolean; reject_reason: string; problem: string; sent_pct: number | null }
interface Account { redirect_address: string; address_problem: string; has_file: boolean; file_shown: string; address_missing: boolean; connected: boolean; channel: string; channel_id: string; trouble: string; paused_until: string | null; pause_why: string; locked: string; figures_note: string; can_manage: boolean; subscribers: number | null }
export interface AllVideos { enabled: boolean; timezone: string; next_day: string; videos: Video[]; waiting: { name: string; why: string }[]; folder: string; used_bytes: number; most_bytes: number; keep_days: number; youtube: Account }
type Run = (key: string, what: () => Promise<string>) => Promise<boolean>;

const BASE = "/api/v7/admin/videos", API: string = (import.meta.env.VITE_API_BASE ?? "").replace(/\/$/, "");
const CONSOLE = "https://console.cloud.google.com";
const SAYS: Record<string, string> = {
  cancelled: "You did not allow it, so nothing is connected. Press Connect YouTube to try again.",
  expired: "This sign-in took longer than ten minutes, or it was started in another browser. Press Connect YouTube again.",
  signin: "You were signed out here in the meantime. Press Connect YouTube again.",
  rights: "Google shows a list with boxes. Tick all of them, otherwise videos cannot be uploaded.",
  nochannel: "This Google account has no YouTube channel. Choose the account of your channel, or create a channel first.",
  setup: "YouTube is not switched on in your Google project yet. Do step 2, wait five minutes, then press Connect YouTube again.",
  file: "Google does not know this file. Download it again in step 4 and upload it here.",
  address: "The address from step 4 is missing in your Google project, or it is not exactly the same.",
  failed: "Google did not finish the sign-in. Press Connect YouTube again.",
};
const gb = (b: number) => (b >= 1e8 ? `${(b / 1024 ** 3).toFixed(1)} GB` : `${Math.max(b ? 1 : 0, Math.round(b / 1024 ** 2))} MB`);
const when = (iso: string | null, zone: string) => (iso ? new Date(iso).toLocaleString("en-GB", { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZone: zone }) : "");
const place = (zone: string) => (zone === "UTC" ? "UTC" : `${zone.split("/").pop()!.replace(/_/g, " ")} time`);

const Out = ({ to, children }: { to: string; children: React.ReactNode }) => <a href={to} target="_blank" rel="noreferrer">{children}<ExternalLink aria-hidden /></a>;

/** Everything until the channel is connected: what to do at Google, the file, and the one button. */
function Connect({ y, run, busy }: { y: Account; run: Run; busy: string }) {
  const notify = useNotify(), pick = useRef<HTMLInputElement>(null), [err, setErr] = useState(""), [steps, setSteps] = useState(!y.has_file);
  const read = async (f?: File) => {
    if (!f) return;
    setErr("");
    if (f.size > 64 * 1024) { setErr("This file is too big. The file from Google is only a few lines long."); return; }
    try { const text = await f.text(); if (await run("file", async () => { await apiPost(`${BASE}/youtube/file`, { text }); return "File saved"; })) setSteps(false); } catch { setErr("This file cannot be read."); }
  };
  const go = () => void run("go", async () => { location.assign((await apiPost<{ url: string }>(`${BASE}/youtube/connect`)).url); return "Opening Google"; });
  return (
    <section className="vd-con">
      <h2>Connect YouTube</h2>
      <p>You do this once. It is free and takes about ten minutes. Use the Google account that owns your channel.</p>
      {y.address_problem ? <Note tone="bad">{y.address_problem}</Note> : null}
      {steps ? <ol className="steps">
        <li><div><b>Create a project.</b> Open <Out to={`${CONSOLE}/projectcreate`}>Google Cloud</Out>, type the name Plane Alerts and press Create. You do not need a card.</div></li>
        <li><div><b>Switch on two things.</b> Open <Out to={`${CONSOLE}/apis/library/youtube.googleapis.com`}>YouTube Data API v3</Out> and press Enable. Do the same with the <Out to={`${CONSOLE}/apis/library/youtubeanalytics.googleapis.com`}>YouTube Analytics API</Out>. Your new project must be selected at the top.</div></li>
        <li><div><b>Fill in the consent screen.</b> Open <Out to={`${CONSOLE}/auth/overview`}>Google Auth Platform</Out> and press Get started. App name: Plane Alerts. Choose your email and External. Afterwards open <Out to={`${CONSOLE}/auth/audience`}>Audience</Out> and press Publish app, so that it says In production. Otherwise the connection ends every 7 days.</div></li>
        <li><div><b>Create the client.</b> Open <Out to={`${CONSOLE}/auth/clients`}>Clients</Out>, press Create client and choose Web application. Under Authorized redirect URIs press Add URI and paste exactly this address:
          <div className="vd-adr"><code>{y.redirect_address || "No address yet"}</code><Button size="sm" disabled={!y.redirect_address} onClick={async () => ((await copyToClipboard(y.redirect_address)) ? notify("success", "Copied") : notify("error", "Copying is blocked in this browser."))}><Copy aria-hidden />Copy</Button></div>
          Press Create, then Download JSON at once. Google shows the secret only this one time.</div></li>
        <li><div><b>Upload the file here.</b> It is stored encrypted and never shown again.</div></li>
      </ol> : null}
      <input ref={pick} type="file" hidden accept=".json,application/json" aria-label="File from Google" onChange={(e) => { void read(e.target.files?.[0]); e.target.value = ""; }} />
      {y.has_file ? <div className="vd-file"><div><b>File from Google</b><span>Project {y.file_shown}</span></div><Button size="sm" busy={busy === "file"} onClick={() => pick.current?.click()}>Use another file</Button><Confirm ask="Really delete?" busy={busy === "nofile"} onYes={() => void run("nofile", async () => { await apiDelete(`${BASE}/youtube/file`); setSteps(true); return "File deleted"; })}>Delete</Confirm></div> : null}
      {y.has_file && y.address_missing ? <Note tone="warn">The address from step 4 is not in this file. If you added it at Google later, that is fine. Otherwise add it there first.</Note> : null}
      {err ? <Note tone="bad">{err}</Note> : null}
      <div className="row-act">{y.has_file ? <Button variant="ink" size="lg" busy={busy === "go"} disabled={Boolean(y.address_problem)} onClick={go}>Connect YouTube</Button> : <Button variant="ink" size="lg" busy={busy === "file"} onClick={() => pick.current?.click()}><Upload aria-hidden />Upload the file</Button>}{y.has_file ? <Button variant="bare" onClick={() => setSteps(!steps)}>{steps ? "Hide the steps" : "Show the steps"}</Button> : null}</div>
      {y.has_file ? <p className="hint">Google may say that it has not verified this app. That is normal, because the app is your own. Press Advanced, then Go to Plane Alerts, and tick all boxes.</p> : null}
    </section>
  );
}

/** From us until it is published, then from YouTube. */
function Player({ v }: { v: Video }) {
  const [on, setOn] = useState(false), cover = v.has_cover ? `${API}${BASE}/${v.id}/cover?v=${v.rev}` : undefined;
  // A private video does not play in the embed, so as long as our copy is here it is shown instead.
  if (v.youtube_id && v.status === "published" && v.privacy !== "gone" && (v.privacy !== "private" || !v.has_file)) return (
    <div className="vd-play">{on || !cover ? <iframe src={`https://www.youtube-nocookie.com/embed/${v.youtube_id}?playsinline=1&rel=0${on ? "&autoplay=1" : ""}`} title={v.title} loading="lazy" allow="autoplay; encrypted-media; fullscreen; picture-in-picture" allowFullScreen referrerPolicy="strict-origin-when-cross-origin" /> : <button type="button" onClick={() => setOn(true)} aria-label={`Play ${v.title}`}><img src={cover} alt="" /><span>Play</span></button>}</div>
  );
  return <div className="vd-play">{v.has_file ? <video key={v.rev} src={`${API}${BASE}/${v.id}/file?v=${v.rev}${cover ? "" : "#t=0.1"}`} poster={cover} controls playsInline preload="metadata" aria-label={v.title} /> : <p>{v.privacy === "gone" ? "No longer on YouTube" : "The file was deleted"}</p>}</div>;
}
function Tag({ v, zone }: { v: Video; zone: string }) {
  if (v.status === "published") return v.privacy === "public" ? <span className="tag go">On YouTube</span> : v.privacy === "gone" ? <span className="tag">No longer on YouTube</span> : v.hidden ? <span className="tag">Unpublished</span> : v.privacy ? <span className="tag bad">{v.privacy === "unlisted" ? "Unlisted" : "Private"} on YouTube</span> : <span className="tag">Uploaded</span>;
  const words: Record<string, [string, string]> = { draft: ["", "Draft"], approved: ["go", "Next in line"], scheduled: ["go", when(v.publish_at, zone)], uploading: ["", v.sent_pct !== null ? `Uploading, ${v.sent_pct}%` : "Uploading"], failed: ["bad", "Not published"], rejected: ["", "Rejected"] };
  return <span className={`tag num ${words[v.status][0]}`}>{words[v.status][1]}</span>;
}

function Edit({ v, onClose, run, busy }: { v: Video; onClose: () => void; run: Run; busy: string }) {
  const [title, setTitle] = useState(v.title), [text, setText] = useState(v.description), [tags, setTags] = useState(v.tags.join(", "));
  const save = async () => { if (await run("edit", async () => { await apiPatch(`${BASE}/${v.id}`, { rev: v.rev, title, description: text, tags: tags.split(",").map((t) => t.trim()).filter(Boolean) }); return "Saved"; })) onClose(); };
  return (
    <Dialog open onClose={onClose} title="Title and text">
      <form style={{ display: "grid", gap: 18 }} onSubmit={(e) => { e.preventDefault(); void save(); }}>
        <Input label="Title" value={title} onChange={setTitle} error={title.length > 100 ? "YouTube takes 100 characters." : undefined} hint={`${title.length} of 100 characters`} />
        <Field label="Description">{(id) => <textarea id={id} className="in" rows={7} maxLength={5000} value={text} onChange={(e) => setText(e.target.value)} />}</Field>
        <Input label="Tags" value={tags} onChange={setTags} hint="Put a comma between them." />
        <div className="row-act"><Button type="submit" variant="ink" busy={busy === "edit"} disabled={!title.trim() || title.length > 100}>Save</Button><Button onClick={onClose}>Cancel</Button></div>
      </form>
    </Dialog>
  );
}
function Approve({ v, all, onClose, run, busy }: { v: Video | null; all: AllVideos; onClose: () => void; run: Run; busy: string }) {
  const drafts = all.videos.filter((x) => x.status === "draft" && !x.problem), [how, setHow] = useState<"now" | "later">(v ? "now" : "later"), [day, setDay] = useState(all.next_day), [time, setTime] = useState("18:00");
  // What was on the page when this opened. A video that arrives now is not approved without having been seen.
  const [seen] = useState(() => drafts.map((x) => ({ id: x.id, rev: x.rev }))), later = !v || how === "later";
  const send = async () => {
    const ok = await run("approve", async () => {
      if (v) { await apiPost(`${BASE}/${v.id}/approve`, { rev: v.rev, at: later ? `${day}T${time}` : null }); return "Approved"; }
      const r = await apiPost<{ approved: number; left_out: number }>(`${BASE}/approve-all`, { videos: seen, day, time });
      return `${plural(r.approved, "video")} approved${r.left_out ? `, ${r.left_out} left out because they changed` : ""}`;
    });
    if (ok) onClose();
  };
  return (
    <Dialog open onClose={onClose} title={v ? "Approve this video" : `Approve ${plural(seen.length, "video")}, one a day`} sub={v ? v.title : "In the order of the list. Days that already have a video are left out."}>
      <form style={{ display: "grid", gap: 18 }} onSubmit={(e) => { e.preventDefault(); void send(); }}>
        {v ? <Segmented label="When" value={how} onChange={setHow} options={[{ id: "now", label: "As soon as possible" }, { id: "later", label: "At a time" }]} /> : null}
        {later ? <div className="cols"><Input label={v ? "Day" : "First day"} type="date" required value={day} onChange={setDay} /><Input label="Time" type="time" required value={time} onChange={setTime} hint={place(all.timezone)} /></div> : null}
        <p>It becomes public on YouTube and is marked as not made for children.{later ? " Until then you can take it back." : ""}{all.youtube.connected ? "" : " It waits until YouTube is connected."}</p>
        <div className="row-act"><Button type="submit" variant="ink" busy={busy === "approve"}>Approve</Button><Button onClick={onClose}>Cancel</Button></div>
      </form>
    </Dialog>
  );
}

const WHY = ["The start is boring", "Looks wrong", "Voice or sound", "The text is not right"];
function Reject({ v, onClose, run, busy }: { v: Video; onClose: () => void; run: Run; busy: string }) {
  const [why, setWhy] = useState("");
  const send = async () => { if (await run("reject", async () => { await apiPost(`${BASE}/${v.id}/reject`, { reason: why }); return "Rejected"; })) onClose(); };
  return (
    <Dialog open onClose={onClose} title="Reject this video" sub={v.title}>
      <form style={{ display: "grid", gap: 18 }} onSubmit={(e) => { e.preventDefault(); void send(); }}>
        <div className="row-act">{WHY.map((t) => <Button key={t} size="sm" onClick={() => setWhy((p) => (p.includes(t) ? p : p.trim() ? `${p.trim()}\n${t}` : t))}>{t}</Button>)}</div>
        <Field label="What should be better?" hint="You can leave this empty. The next videos are made with it in mind.">{(id, d) => <textarea id={id} aria-describedby={d} className="in" rows={4} maxLength={1000} value={why} onChange={(e) => setWhy(e.target.value)} />}</Field>
        <div className="row-act"><Button type="submit" variant="ink" busy={busy === "reject"}>Reject</Button><Button onClick={onClose}>Cancel</Button></div>
      </form>
    </Dialog>
  );
}

export function Videos({ res }: { res: ReturnType<typeof useResource<AllVideos>> }) {
  const notify = useNotify(), [q, setQ] = useSearchParams(), came = q.get("youtube"), [said, setSaid] = useState(""), [show, setShow] = useState<"all" | "draft" | "plan" | "done">("all"), [reject, setReject] = useState<Video | null>(null), [edit, setEdit] = useState<Video | null>(null), [approve, setApprove] = useState<Video | "all" | null>(null), [old, setOld] = useState(false), [busy, setBusy] = useState("");
  const d = res.data, moving = d?.videos.some((v) => v.status === "uploading" || v.status === "approved"), { reload } = res;
  // Back from Google: say what happened once, and take it out of the address so that a reload does not say it again.
  useEffect(() => { if (!came) return; if (came === "connected") { notify("success", "YouTube is connected"); setSaid(""); } else setSaid(SAYS[came] ?? SAYS.failed); setQ({ tab: "videos" }, { replace: true }); void reload(); }, [came, notify, setQ, reload]);
  useEffect(() => { if (!moving) return; const t = window.setInterval(() => { if (!document.hidden) void reload(); }, 5000); return () => clearInterval(t); }, [moving, reload]);
  const run: Run = async (key, what) => { setBusy(key); setSaid(""); try { notify("success", await what()); return true; } catch (e) { notify("error", errText(e, "That did not work.")); return false; } finally { setBusy(""); await reload(); } };
  if (!d?.enabled) return <><PageHead title="Videos" />{res.error ? <Note tone="warn">{res.error}</Note> : <Skeleton rows={3} height={110} />}</>;
  const y = d.youtube, zone = d.timezone, count = (...s: Status[]) => d.videos.filter((v) => s.includes(v.status)).length, drafts = count("draft"), ready = d.videos.filter((v) => v.status === "draft" && !v.problem).length;
  const live = d.videos.filter((v) => v.status !== "rejected" && (show === "all" || (show === "draft" ? v.status === "draft" : show === "done" ? v.status === "published" : ["approved", "scheduled", "uploading", "failed"].includes(v.status)))), rejected = d.videos.filter((v) => v.status === "rejected");
  const post = (v: Video, what: string, text: string) => void run(`${what}${v.id}`, async () => { await apiPost(`${BASE}/${v.id}/${what}`); return text; });
  const remove = (v: Video) => <Confirm size="md" ask="Delete the file?" busy={busy === `del${v.id}`} onYes={() => void run(`del${v.id}`, async () => { await apiDelete(`${BASE}/${v.id}`); return "Deleted"; })}>Delete</Confirm>;
  const acts = (v: Video) => <div className="row-act">
    {v.status === "draft" ? <Button variant="ink" disabled={Boolean(v.problem)} onClick={() => setApprove(v)}>Approve</Button> : null}
    {v.status === "failed" ? <Button variant="ink" busy={busy === `retry${v.id}`} disabled={!v.has_file} onClick={() => post(v, "retry", "In line again")}>Try again</Button> : null}
    {["draft", "approved", "scheduled", "failed"].includes(v.status) && !v.fixed ? <Button onClick={() => setEdit(v)}>Change text</Button> : null}
    {v.status === "approved" || v.status === "scheduled" ? <Button busy={busy === `back${v.id}`} onClick={() => post(v, "back", "Back in the drafts")}>Take back</Button> : null}
    {v.status === "draft" || v.status === "failed" ? <Button variant="bare" busy={busy === `reject${v.id}`} onClick={() => setReject(v)}>Reject</Button> : null}
    {v.status === "published" && v.privacy === "public" && y.can_manage ? <Confirm size="md" ask="Really unpublish?" busy={busy === `unpublish${v.id}`} onYes={() => post(v, "unpublish", "Only you can see it now")}>Unpublish</Confirm> : null}
    {v.status === "published" && v.hidden && y.can_manage ? <Button variant="ink" busy={busy === `republish${v.id}`} onClick={() => post(v, "republish", "Public again")}>Make public again</Button> : null}
    {v.status === "published" && v.privacy !== "gone" ? <a className="btn line md" href={v.privacy === "public" ? `https://www.youtube.com/watch?v=${v.youtube_id}` : `https://studio.youtube.com/video/${v.youtube_id}/edit`} target="_blank" rel="noreferrer">{v.privacy === "public" ? "Open on YouTube" : "Open YouTube Studio"}<ExternalLink aria-hidden /></a> : null}
  </div>;
  return (
    <>
      <PageHead title={y.trouble || y.locked ? "YouTube needs you." : count("failed") ? `${plural(count("failed"), "video")} not published.` : drafts ? `${plural(drafts, "video")} to watch.` : count("scheduled", "approved", "uploading") ? "All set." : "Videos"} actions={ready > 1 ? <Button variant="ink" onClick={() => setApprove("all")}>Approve all, one a day</Button> : undefined}>Nothing goes to YouTube before you approve it.</PageHead>
      {res.error ? <Note tone="warn">{res.error}</Note> : null}
      {said ? <Note tone="bad">{said}</Note> : null}
      {y.connected ? <div className="vd-on"><div><b>Connected: {y.channel}</b><span>{y.subscribers === null ? "" : `${plural(y.subscribers, "subscriber")}. `}{y.trouble || y.locked || y.paused_until ? "Waiting" : count("scheduled") ? `Next one ${when(d.videos.filter((v) => v.status === "scheduled")[0].publish_at, zone)}` : "Nothing planned"}</span></div>{y.trouble || !y.can_manage ? <Button variant="ink" busy={busy === "go"} onClick={() => void run("go", async () => { location.assign((await apiPost<{ url: string }>(`${BASE}/youtube/connect`)).url); return "Opening Google"; })}>Connect again</Button> : null}<Confirm size="md" ask="Really disconnect?" busy={busy === "off"} onYes={() => void run("off", async () => { await apiPost(`${BASE}/youtube/disconnect`); return "Disconnected"; })}>Disconnect</Confirm></div> : <Connect y={y} run={run} busy={busy} />}
      {y.trouble ? <Note tone="bad">{y.trouble} Approved videos wait until then.</Note> : y.connected && !y.can_manage ? <Note>To unpublish videos from here, press Connect again and tick all boxes. Planned videos stay planned.</Note> : null}
      {y.locked || y.paused_until ? <Note tone={y.locked ? "bad" : "warn"}>{y.locked || y.pause_why}{y.paused_until && !y.locked ? ` It goes on ${when(y.paused_until, zone)}.` : ""} <Button size="sm" busy={busy === "goon"} onClick={() => void run("goon", async () => { await apiPost(`${BASE}/youtube/go-on`); return "It goes on"; })}>Go on now</Button></Note> : null}
      {d.videos.length ? <div className="vd-seg"><Segmented label="Show" value={show} onChange={setShow} options={[{ id: "all", label: "All" }, { id: "draft", label: "Drafts", count: drafts }, { id: "plan", label: "Planned", count: count("approved", "scheduled", "uploading", "failed") }, { id: "done", label: "Published", count: count("published") }]} /></div> : null}
      {live.length ? <ul className="vd">{live.map((v) => <li key={v.id}><Player v={v} /><div className="vd-b">
        <div className="vd-h"><Tag v={v} zone={zone} /><h2>{v.title}</h2>{v.description ? <p>{v.description}</p> : null}{v.tags.length ? <small>{v.tags.join(", ")}</small> : null}</div>
        {v.status === "published" ? <><dl><div><dt>Views</dt><dd className="num">{int(v.views)}</dd></div><div><dt>Likes</dt><dd className="num">{int(v.likes)}</dd></div>{y.figures_note ? null : <div><dt>Watched on average</dt><dd className="num">{v.watched_pct === null ? "After a day or two" : `${Math.round(v.watched_pct)}%`}</dd></div>}</dl><small>Published {when(v.published_at, zone)}. {v.has_file ? (v.privacy === "public" ? `Our copy is deleted after ${d.keep_days} days.` : "Our copy stays as long as the video is not public.") : "Our copy is deleted."}</small></> : null}
        {v.problem ? <Note tone="warn">{v.problem} Press Change text.</Note> : v.note ? <Note tone={v.status === "failed" ? "bad" : "warn"}>{v.note}</Note> : null}
        {acts(v)}</div></li>)}</ul>
        : <Empty title={d.videos.length ? "None of this kind" : "No videos yet"}>{d.videos.length ? "" : "New ones show up here by themselves as soon as they are in the folder."}</Empty>}
      {rejected.length ? <section className="rq-old"><button type="button" aria-expanded={old} onClick={() => setOld(!old)}><b>Rejected</b><span className="num">{rejected.length}</span><ChevronDown aria-hidden /></button>{old ? <ul className="rows">{rejected.map((v) => <li key={v.id}><div className="rw"><b>{v.title}</b><span>{v.reject_reason || "No reason given"}</span></div><Button busy={busy === `back${v.id}`} onClick={() => post(v, "back", "Back in the drafts")}>Put back</Button>{remove(v)}</li>)}</ul> : null}</section> : null}
      <Group title="Storage" text={`${gb(d.used_bytes)} of ${gb(d.most_bytes)} in use. A published video is deleted here after ${d.keep_days} days, if it is public on YouTube.`}>
        <div className="vd-bar" role="img" aria-label={`${Math.round((100 * d.used_bytes) / d.most_bytes)}% in use`}><i style={{ width: `${Math.min(100, (100 * d.used_bytes) / d.most_bytes)}%` }} /></div>
        {d.used_bytes > 0.9 * d.most_bytes ? <Note tone="warn">Almost full. New videos wait until you delete some, for example rejected ones.</Note> : null}
        {d.waiting.length ? <ul className="rows">{d.waiting.map((w) => <li key={w.name + w.why}><div className="rw"><b>{w.name}</b><span>{w.why}</span></div><span className="tag">Waits in the folder</span></li>)}</ul> : null}
        <p className="hint">Folder: <code>{d.folder}</code>. Each video needs a file name.mp4 and a file name.json with title, description, tags and order. name.jpg is the cover picture and can be left out.</p>
        {y.figures_note ? <p className="hint">Watched on average is missing: {y.figures_note}</p> : null}
      </Group>
      {edit ? <Edit key={edit.id} v={edit} onClose={() => setEdit(null)} run={run} busy={busy} /> : null}
      {reject ? <Reject key={reject.id} v={reject} onClose={() => setReject(null)} run={run} busy={busy} /> : null}
      {approve ? <Approve v={approve === "all" ? null : approve} all={d} onClose={() => setApprove(null)} run={run} busy={busy} /> : null}
    </>
  );
}
