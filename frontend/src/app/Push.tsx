import { useState } from "react";
import { BellRing, Check, Send, X } from "lucide-react";
import { apiDelete, apiPatch, apiPost } from "@/lib/api";
import { ago, errText } from "@/lib/format";
import { Button, Dialog, Empty, Note, Segmented, Skeleton, Switch, useNotify } from "@/ui/kit";
import { Confirm, Group, PageHead } from "@/ui/Shell";
import type { PushSub, TelegramLink } from "./types";
import { useResource } from "./useResource";
import { HomeScreen } from "./HomeScreen";
import { isApple, type Place, whichPlace } from "./homescreen";
import { enablePush, pushReady } from "./push";

const ANDROID = ["Open Plane Alerts, go to Alerts and press Turn on notifications, then Allow.", "In the Android settings, set battery use to Unrestricted for Plane Alerts and for your browser. Otherwise alerts can come late."];
const APPLE = ["Go to Alerts and press Turn on notifications, then Allow. It has to be the app from the Home Screen, not a browser tab."];
const PLACES: [Place, string][] = [["ios_safari", "iPhone, Safari"], ["ios_other", "iPhone, other browser"], ["ipad", "iPad"], ["android_chrome", "Android, Chrome"], ["samsung", "Samsung Internet"], ["firefox", "Android, Firefox"], ["desktop", "Computer"]];
const THEN = (p: Place) => (p === "desktop" ? ["Press Turn on notifications on this page, then Allow.", "Check that your system allows notifications from the browser: System Settings on a Mac, Settings and Notifications on Windows.", "Keep the browser running. Alerts arrive even when no tab is open."] : isApple(p) ? APPLE : ANDROID);
/** The guide for this very browser stands in for its group, for example the newest Safari for all of Safari. */
const mine = whichPlace(), group: Place = PLACES.some(([p]) => p === mine) ? mine : mine === "ios_safari_new" ? "ios_safari" : isApple(mine) ? "ios_other" : "android_chrome";
export function PushGuide({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [d, setD] = useState<Place>(group), r = pushReady(), shown = d === group ? mine : d;
  const lamp = (ok: boolean, yes: string, no: string) => <span className={`tag ${ok ? "go" : "warn"}`}>{ok ? <Check size={14} aria-hidden /> : <X size={14} aria-hidden />}{ok ? yes : no}</span>;
  return (
    <Dialog open={open} onClose={onClose} title="Get alerts on this device" sub="We picked the guide that fits. Change it if we guessed wrong.">
      <div className="ob"><Segmented label="Device" value={d} onChange={setD} options={PLACES.map(([id, label]) => ({ id, label }))} />
        {shown === "desktop" || (r.standalone && d === group) ? null : <HomeScreen place={shown} />}
        <ol className="steps">{THEN(shown).map((s) => <li key={s}><span>{s}</span></li>)}</ol>
        <div><p className="field-label" style={{ marginBottom: 8 }}>This browser</p><div className="ready">{lamp(r.secure, "Secure connection", "Not on HTTPS")}{lamp(r.supported, "Supports push", "No push support here")}{lamp(r.permission === "granted", "Permission given", r.permission === "denied" ? "Permission blocked" : "Not asked yet")}{lamp(r.standalone, "Installed", "Running in a tab")}</div></div></div>
    </Dialog>
  );
}
export function Push({ onChange }: { onChange: () => void }) {
  const subs = useResource<{ subscriptions: PushSub[] }>("/api/v7/push/subscriptions"), tg = useResource<TelegramLink>("/api/v7/push/legacy-telegram");
  const [busy, setBusy] = useState(""), [err, setErr] = useState(""), [guide, setGuide] = useState(false), notify = useNotify();
  const run = async (k: string, fn: () => Promise<void>, fail: string) => { setBusy(k); setErr(""); try { await fn(); } catch (e) { setErr(errText(e, fail)); } finally { setBusy(""); } };
  const list = subs.data?.subscriptions ?? [], active = list.filter((s) => s.is_active).length;
  return (
    <>
      <PageHead title="Alerts" actions={<Button onClick={() => setGuide(true)}>Show me how</Button>}>Alerts go straight to your devices. Turn them on once on each one.</PageHead>
      {err ? <Note tone="bad">{err}</Note> : null}
      <Group title="This device" text="Your browser will ask for permission.">
        <div className="row-act"><Button variant="sign" busy={busy === "on"} onClick={() => void run("on", async () => { await enablePush(); notify("success", "This device now gets alerts"); await subs.reload(); onChange(); }, "Notifications could not be turned on.")}>{busy === "on" ? null : <BellRing aria-hidden />}Turn on notifications</Button>
          <Button disabled={!active} busy={busy === "test"} onClick={() => void run("test", async () => { const r = await apiPost<{ ok: boolean; result: { delivered: number; failed: number } }>("/api/v7/push/test", {}); r.ok ? notify("success", `Sent to ${r.result.delivered} of ${r.result.delivered + r.result.failed} devices`) : setErr("The test did not reach any device. Turn notifications on again on the device that is missing."); await subs.reload(); }, "The test could not be sent.")}>{busy === "test" ? null : <Send aria-hidden />}Send a test</Button></div>
      </Group>
      <Group title="Your devices" text={subs.data ? `${active} receiving alerts.` : undefined}>
        {subs.error ? <Note tone="bad">{subs.error}</Note> : subs.loading ? <Skeleton rows={2} height={56} /> : list.length ? <ul className="rows">{list.map((s) => <li key={s.id}><div className="rw"><b>{s.device_label || `${s.browser} on ${s.platform.replace("ios_pwa", "iPhone or iPad")}`}</b><span>{s.browser}, last alert {ago(s.last_push_at)}{/^HTTP 40[13]/.test(s.last_error) ? ". Open this site there once to connect it again" : s.last_error ? `. ${s.last_error}` : ""}</span></div><span className={`tag ${s.is_active ? "go" : "bad"}`}>{s.is_active ? "Working" : "Stopped"}</span><Confirm ask="Really remove?" busy={busy === s.id} onYes={() => void run(s.id, async () => { await apiDelete(`/api/v7/push/subscriptions/${s.id}`); notify("success", "Device removed"); await subs.reload(); onChange(); }, "Could not remove the device.")}>Remove</Confirm></li>)}</ul> : <Empty title="No devices yet">Turn on notifications here, then do the same on your phone.</Empty>}
      </Group>
      <Group title="Telegram" text="The original bot still works and can run next to push.">
        {tg.data?.linked ? <Switch checked={tg.data.enabled} disabled={busy === "tg"} label={`Also send to ${tg.data.link?.telegram_username ? `@${tg.data.link.telegram_username}` : "Telegram"}`} hint={tg.data.enabled ? "Off stops Telegram messages. Push is not affected." : "Off. This happens by itself when the bot is blocked in Telegram: unblock it there, then turn this on."} onChange={(v) => void run("tg", async () => { await apiPatch("/api/v7/push/legacy-telegram", { enabled: v }); notify("success", v ? "Telegram is on" : "Telegram is off"); await tg.reload(); }, "Telegram could not be changed.")} />
          : tg.loading ? <Skeleton rows={1} /> : tg.error ? <Note tone="bad">{tg.error}</Note> : <p>No Telegram account is linked. You can use the bot on its own at <a href="https://t.me/PlaneSpotterXYZBot" target="_blank" rel="noreferrer">@PlaneSpotterXYZBot</a>.</p>}
      </Group>
      <PushGuide open={guide} onClose={() => setGuide(false)} />
    </>
  );
}
