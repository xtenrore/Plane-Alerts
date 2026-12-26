import { useState } from "react";
import { Copy } from "lucide-react";
import { Link } from "react-router-dom";
import { apiDelete, apiPost, copyToClipboard } from "@/lib/api";
import { ago, errText, int } from "@/lib/format";
import { Button, Field, Input, Note, Skeleton, useNotify } from "@/ui/kit";
import { Confirm, Group } from "@/ui/Shell";
import { useResource } from "./useResource";

interface Access { keys: { id: string; name: string; shown: string; created_at: string; last_used_at: string | null }[]; most_keys: number; per_minute: number; per_day: number; most_per_minute: number; most_per_day: number; used_today: number; asked: { id: string; want_minute: number; want_day: number; created_at: string } | null }
/** Keys for the public API, what is left of today, and a way to ask the owner for more. */
export function ApiKeys() {
  const res = useResource<Access>("/api/v7/me/api-access"), notify = useNotify(), [name, setName] = useState(""), [made, setMade] = useState(""), [busy, setBusy] = useState(""), [err, setErr] = useState(""), [more, setMore] = useState(false), [min, setMin] = useState(""), [day, setDay] = useState(""), [why, setWhy] = useState("");
  const run = async (k: string, fn: () => Promise<void>) => { setBusy(k); setErr(""); try { await fn(); await res.reload(); } catch (e) { setErr(errText(e, "That did not work.")); } finally { setBusy(""); } };
  const a = res.data, whole = (v: string, most: number) => /^\d+$/.test(v) && Number(v) >= 1 && Number(v) <= most, ready = a && whole(min, a.most_per_minute) && whole(day, a.most_per_day) && why.trim().length >= 10;
  return (
    <Group title="API keys" text={<>For your own programs. The API also works without a key. <Link to="/developers">See what it can do</Link>.</>}>
      {!a ? res.error ? <Note tone="bad">{res.error}</Note> : <Skeleton rows={2} /> : <>
        <p>With a key you can ask <b className="num">{int(a.per_minute)}</b> times a minute and <b className="num">{int(a.per_day)}</b> times a day. Used today: <b className="num">{int(a.used_today)}</b>.</p>
        {err ? <Note tone="bad">{err}</Note> : null}
        {made ? <Note tone="go"><b>Copy your key now. It is not shown again.</b><br /><code style={{ overflowWrap: "anywhere" }}>{made}</code><br /><Button size="sm" onClick={async () => ((await copyToClipboard(made)) ? notify("success", "Copied") : notify("error", "Copying is blocked in this browser. Select the key instead."))}><Copy aria-hidden />Copy</Button></Note> : null}
        {a.keys.length ? <ul className="rows">{a.keys.map((k) => <li key={k.id}><div className="rw"><b>{k.name}</b><span><code>{k.shown}</code>, {k.last_used_at ? `last used ${ago(k.last_used_at)}` : "not used yet"}</span></div><Confirm ask="Really delete?" busy={busy === k.id} onYes={() => void run(k.id, async () => { await apiDelete(`/api/v7/me/api-keys/${k.id}`); setMade(""); notify("success", "Key deleted"); })}>Delete</Confirm></li>)}</ul> : null}
        {a.keys.length < a.most_keys ? <form className="cols" onSubmit={(e) => { e.preventDefault(); void run("new", async () => { setMade((await apiPost<{ key: string }>("/api/v7/me/api-keys", { name })).key); setName(""); }); }}><Input label="New key for" value={name} onChange={setName} maxLength={60} placeholder="My screen at home" required /><div className="field"><span className="field-label">&nbsp;</span><Button type="submit" busy={busy === "new"} disabled={!name.trim()}>Create key</Button></div></form> : <p>You have all {a.most_keys} keys. Delete one to make another.</p>}
        {a.asked ? <Note>You asked for {int(a.asked.want_minute)} a minute and {int(a.asked.want_day)} a day {ago(a.asked.created_at)}. You get a message when it is answered.</Note> : more ? <form style={{ display: "grid", gap: 18 }} onSubmit={(e) => { e.preventDefault(); void run("ask", async () => { await apiPost("/api/v7/me/api-access/ask", { per_minute: Number(min), per_day: Number(day), reason: why }); setMore(false); setWhy(""); notify("success", "Request sent"); }); }}>
          <div className="cols"><Input label="A minute" inputMode="numeric" value={min} onChange={setMin} hint={`Up to ${int(a.most_per_minute)}`} required /><Input label="A day" inputMode="numeric" value={day} onChange={setDay} hint={`Up to ${int(a.most_per_day)}`} required /></div>
          <Field label="What do you need it for?" hint="The owner reads this and decides.">{(id, d) => <textarea id={id} aria-describedby={d} className="in" minLength={10} maxLength={2000} value={why} onChange={(e) => setWhy(e.target.value)} required />}</Field>
          <div className="row-act"><Button type="submit" variant="ink" busy={busy === "ask"} disabled={!ready}>Send request</Button><Button onClick={() => setMore(false)}>Cancel</Button></div></form> : <div><Button onClick={() => { setMore(true); setMin(String(a.per_minute)); setDay(String(a.per_day)); }}>Ask for more</Button></div>}
      </>}
    </Group>
  );
}
