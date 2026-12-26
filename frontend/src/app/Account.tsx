import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { apiDelete, apiPatch, apiPost } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { ago, errText, stamp } from "@/lib/format";
import { Button, Field, Input, Note, Skeleton, useNotify } from "@/ui/kit";
import { Confirm, Group, PageHead } from "@/ui/Shell";
import { ZoneInput } from "./SummaryTab";
import { useResource } from "./useResource";

interface Session { id: string; ip_address: string; device_label: string; created_at: string; last_seen_at: string; is_current: boolean }
export function Account() {
  const { user, refresh } = useAuth(), nav = useNavigate(), notify = useNotify(), ses = useResource<{ sessions: Session[] }>("/api/v7/auth/sessions");
  const [name, setName] = useState(user?.display_name ?? ""), [tz, setTz] = useState(user?.timezone ?? "UTC"), [cur, setCur] = useState(""), [next, setNext] = useState(""), [busy, setBusy] = useState(""), [err, setErr] = useState(""), [title, setTitle] = useState(""), [desc, setDesc] = useState("");
  const wishes = useResource<{ requests: { id: string; title: string; answer: string; status: "open" | "approved" | "declined"; created_at: string }[] }>("/api/v7/me/requests");
  const run = async (k: string, fn: () => Promise<void>, fail: string) => { setBusy(k); setErr(""); try { await fn(); } catch (e) { setErr(errText(e, fail)); window.scrollTo({ top: 0, behavior: "smooth" }); } finally { setBusy(""); } };
  return (
    <>
      <PageHead title="Account">{user?.email}, member since {stamp(user?.created_at).split(",")[0]}.</PageHead>
      {err ? <Note tone="bad">{err}</Note> : null}
      <Group title="You"><form style={{ display: "grid", gap: 18 }} onSubmit={(e) => { e.preventDefault(); void run("me", async () => { await apiPatch("/api/v7/auth/me", { display_name: name, timezone: tz }); await refresh(); notify("success", "Saved"); }, "Could not save."); }}><div className="cols"><Input label="Name" value={name} onChange={setName} maxLength={60} required /><ZoneInput value={tz} onChange={setTz} /></div><div><Button type="submit" variant="ink" busy={busy === "me"} disabled={name === user?.display_name && tz === user?.timezone}>Save</Button></div></form></Group>
      <Group title="Password" text="Changing it signs out your other devices."><form style={{ display: "grid", gap: 18 }} onSubmit={(e) => { e.preventDefault(); void run("pw", async () => { await apiPost("/api/v7/auth/change-password", { current_password: cur, new_password: next }); setCur(""); setNext(""); notify("success", "Password changed"); await refresh(); await ses.reload(); }, "The password was not changed."); }}><div className="cols"><Input label="Current password" type="password" value={cur} onChange={setCur} autoComplete="current-password" required /><Input label="New password" type="password" value={next} onChange={setNext} autoComplete="new-password" minLength={8} hint="At least 8 characters." required /></div><div><Button type="submit" variant="ink" busy={busy === "pw"}>Change password</Button></div></form></Group>
      <Group title="Signed-in devices" text="Remove anything you do not recognise.">
        {ses.loading ? <Skeleton rows={2} /> : ses.error ? <Note tone="bad">{ses.error}</Note> : <ul className="rows">{ses.data?.sessions.map((s) => <li key={s.id}><div className="rw"><b>{s.device_label || "Unknown device"}</b><span>{s.ip_address}, last used {ago(s.last_seen_at)}</span></div>{s.is_current ? <span className="loc">This device</span> : <Confirm ask="Sign it out?" busy={busy === s.id} onYes={() => void run(s.id, async () => { await apiDelete(`/api/v7/auth/sessions/${s.id}`); notify("success", "Signed out"); await ses.reload(); }, "Could not sign it out.")}>Sign out</Confirm>}</li>)}</ul>}
        <div><Confirm size="md" ask="Sign out everywhere, here too?" busy={busy === "all"} onYes={() => void run("all", async () => { await apiPost("/api/v7/auth/logout-all"); await refresh(); nav("/auth"); }, "Could not sign out.")}>Sign out everywhere</Confirm></div>
      </Group>
      <Group title="Something missing?" text="Your wish goes to the owner. You get a message when it is approved."><form style={{ display: "grid", gap: 18 }} onSubmit={(e) => { e.preventDefault(); void run("req", async () => { await apiPost("/api/v7/me/requests", { title, description: desc }); setTitle(""); setDesc(""); notify("success", "Request sent"); await wishes.reload(); }, "The request was not sent."); }}><Input label="What would you like?" value={title} onChange={setTitle} minLength={3} maxLength={120} required /><Field label="Details (optional)">{(id) => <textarea id={id} className="in" maxLength={2000} value={desc} onChange={(e) => setDesc(e.target.value)} />}</Field><div><Button type="submit" busy={busy === "req"}>Send request</Button></div></form>{wishes.data?.requests.length ? <ul className="rows">{wishes.data.requests.map((r) => <li key={r.id}><div className="rw"><b>{r.title}</b><span>{r.answer || `Sent ${ago(r.created_at)}`}</span></div><span className={`tag ${r.status === "approved" ? "go" : ""}`}>{{ open: "Waiting", approved: "Approved", declined: "Declined" }[r.status]}</span>{r.status === "open" ? <Confirm ask="Take it back?" busy={busy === r.id} onYes={() => void run(r.id, async () => { await apiDelete(`/api/v7/me/requests/${r.id}`); await wishes.reload(); }, "Could not take it back.")}>Take back</Confirm> : null}</li>)}</ul> : null}</Group>
    </>
  );
}
