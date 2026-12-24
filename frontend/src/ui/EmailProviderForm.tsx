import { useState } from "react";
import { apiPost } from "@/lib/api";
import { errText } from "@/lib/format";
import { Button, Input, Note, Select, useNotify } from "./kit";
/** Used by users for their own sender and by admins for the server's. */
export function EmailProviderForm({ url, types, defaultFrom = "", onDone }: { url: string; types: [string, string][]; defaultFrom?: string; onDone: () => Promise<void> }) {
  const [t, setT] = useState(types[0][0]), [name, setName] = useState(""), [from, setFrom] = useState(defaultFrom), [host, setHost] = useState(""), [port, setPort] = useState("587"), [user, setUser] = useState(""), [secret, setSecret] = useState(""), [busy, setBusy] = useState(false), [err, setErr] = useState(""), notify = useNotify();
  const smtp = t === "custom_smtp", local = t === "local_smtp";
  const send = async (e: React.FormEvent) => {
    e.preventDefault(); setBusy(true); setErr("");
    try { await apiPost(url, { name: name || types.find(([k]) => k === t)![1], provider_type: t, from_email: from, config: smtp ? { host: host.trim(), port: Number(port), username: user || from, starttls: Number(port) !== 465 } : {}, secrets: local ? {} : smtp ? { password: secret } : { api_key: secret }, enabled: true }); notify("success", "Sender added"); setSecret(""); setName(""); await onDone(); }
    catch (x) { setErr(errText(x, "The sender could not be added.")); } finally { setBusy(false); }
  };
  return (
    <form onSubmit={(e) => void send(e)} style={{ display: "grid", gap: 18 }}>
      <div className="cols"><Select label="Service" value={t} onChange={setT} options={types} /><Input label="Label" value={name} onChange={setName} maxLength={80} placeholder="Optional" /><Input label="From address" type="email" value={from} onChange={setFrom} required /></div>
      {smtp ? <div className="cols"><Input label="Server" value={host} onChange={setHost} placeholder="smtp.example.com" required /><Input label="Port" value={port} onChange={setPort} inputMode="numeric" pattern="[0-9]+" hint="587 or 465" required /><Input label="Username" value={user} onChange={setUser} autoComplete="off" hint="Empty uses the from address." /></div> : null}
      {local ? null : <Input label={smtp ? "Password" : "API key"} type="password" value={secret} onChange={setSecret} autoComplete="new-password" hint="Stored encrypted and never shown again." required />}
      {err ? <Note tone="bad">{err}</Note> : null}
      <div><Button type="submit" variant="ink" busy={busy}>Add sender</Button></div>
    </form>
  );
}
