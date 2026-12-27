import { useState } from "react";
import { apiDelete, apiPost } from "@/lib/api";
import { errText } from "@/lib/format";
import { Button, Empty, Note, Skeleton, useNotify } from "@/ui/kit";
import { EmailProviderForm } from "@/ui/EmailProviderForm";
import { Confirm, Group, PageHead } from "@/ui/Shell";
import type { EmailProvider } from "./types";
import { ApiKeys } from "./ApiKeys";
import { OwnKeys } from "./OwnKeys";
import { useResource } from "./useResource";

export function Email() {
  const res = useResource<{ providers: EmailProvider[]; hosted_default_from: string }>("/api/v7/me/email-providers"), [busy, setBusy] = useState(""), [msg, setMsg] = useState<{ tone: "go" | "bad"; text: string } | null>(null), notify = useNotify();
  return (
    <>
      <PageHead title="Advanced settings" actions={<Button busy={busy === "test"} onClick={async () => { setBusy("test"); setMsg(null); try { const r = await apiPost<{ ok: boolean; provider_type: string; error?: string }>("/api/v7/me/email-providers/test", {}); setMsg(r.ok ? { tone: "go", text: "Test email sent. Check your inbox and the spam folder." } : { tone: "bad", text: r.error || "The test email was not accepted." }); } catch (e) { setMsg({ tone: "bad", text: errText(e, "The test could not be sent.") }); } finally { setBusy(""); } }}>Send a test email</Button>}>
        Your own email sender, keys of other services, and keys for our API. Nothing here is needed for alerts. Your daily summary is sent by this server{res.data?.hosted_default_from ? <> from <b>{res.data.hosted_default_from}</b></> : null}. Add your own sender if you would rather use yours.</PageHead>
      {msg ? <Note tone={msg.tone}>{msg.text}</Note> : null}
      <Group title="Your email senders" text="Tried before the server's own.">
        {res.loading ? <Skeleton rows={2} /> : res.error ? <Note tone="bad">{res.error}</Note> : res.data?.providers.length ? <ul className="rows">{res.data.providers.map((p) => <li key={p.id}><div className="rw"><b>{p.name}</b><span>{p.from_email}{p.last_error ? `. Last error: ${p.last_error}` : ""}</span></div><span className={`tag ${p.enabled ? "go" : ""}`}>{p.enabled ? "On" : "Off"}</span><Confirm ask="Really remove?" busy={busy === p.id} onYes={async () => { setBusy(p.id); try { await apiDelete(`/api/v7/me/email-providers/${p.id}`); notify("success", "Sender removed"); await res.reload(); } catch (e) { notify("error", errText(e, "Could not remove the sender.")); } finally { setBusy(""); } }}>Remove</Confirm></li>)}</ul> : <Empty title="None added">Nothing to set up. The server's sender is used.</Empty>}
      </Group>
      <Group title="Add a sender"><EmailProviderForm url="/api/v7/me/email-providers" types={[["custom_smtp", "SMTP server"], ["resend", "Resend"], ["brevo", "Brevo"]]} onDone={res.reload} /></Group>
      <OwnKeys />
      <ApiKeys />
    </>
  );
}
