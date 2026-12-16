import React, { useMemo, useState } from "react";
import {
  AlertTriangle,
  BellRinging01,
  CheckCircle,
  Globe02,
  Monitor01,
  Phone01,
  Share04,
} from "@untitledui/icons";
import { Badge, Button, NativeDialog } from "@/components/base/ui-primitives";

type BrowserGuideId = "safari_ios" | "chrome_google_ios" | "chrome_android" | "other_android" | "desktop";

interface GuideDefinition {
  id: BrowserGuideId;
  label: string;
  deviceTag: string;
  icon: "phone" | "globe" | "desktop";
  summary: string;
  steps: { title: string; detail: string }[];
  tip: string;
}

const GUIDES: GuideDefinition[] = [
  {
    id: "safari_ios",
    label: "Safari (iPhone / iPad)",
    deviceTag: "iOS 16.4+",
    icon: "phone",
    summary: "Apple delivers native lock-screen push notifications for Plane Alerts once added to your Home Screen ($0, no App Store needed).",
    steps: [
      {
        title: "Open Plane Alerts in Safari",
        detail: "Make sure you are viewing this HTTPS address directly inside Apple Safari (not inside an in-app browser).",
      },
      {
        title: "Tap the Share icon",
        detail: "Tap the Share icon (square with upward arrow) at the bottom bar of Safari.",
      },
      {
        title: "Tap 'Add to Home Screen'",
        detail: "Scroll down the share sheet, tap 'Add to Home Screen', then tap 'Add' in the top right.",
      },
      {
        title: "Launch from your Home Screen & Enable Push",
        detail: "Close Safari, open the new Plane Alerts icon on your Home Screen, and tap 'Enable Native Push' below.",
      },
    ],
    tip: "iOS requires the app to be launched from the Home Screen icon before Apple reveals the native Notification permission prompt.",
  },
  {
    id: "chrome_google_ios",
    label: "Chrome / Google (iPhone)",
    deviceTag: "iOS",
    icon: "phone",
    summary: "On iPhone, Chrome and the Google app support Add to Home Screen on iOS 16.4+, or you can tap Share to open in Safari.",
    steps: [
      {
        title: "Tap the Share icon in the top-right address bar",
        detail: "In Chrome for iOS, look for the Share icon next to the URL bar (or tap the three dots in the Google app).",
      },
      {
        title: "Choose 'Add to Home Screen'",
        detail: "Scroll the iOS share sheet and tap 'Add to Home Screen'. If the option is hidden in the Google app, choose 'Open in Safari' first.",
      },
      {
        title: "Open Plane Alerts from your Home Screen",
        detail: "Launch the installed Plane Alerts icon so iOS grants standalone PWA notification privileges.",
      },
      {
        title: "Tap 'Enable Native Push' and test",
        detail: "Allow notifications when iOS prompts you, then click 'Send Test Push Now' to confirm lock-screen delivery.",
      },
    ],
    tip: "If you opened the link inside Gmail or Instagram, always tap 'Open in Safari' first.",
  },
  {
    id: "chrome_android",
    label: "Chrome (Android)",
    deviceTag: "Android",
    icon: "phone",
    summary: "Android Chrome supports native OS push notifications immediately, and installing to Home Screen gives a full-screen app icon.",
    steps: [
      {
        title: "Tap 'Enable Native Push' right now",
        detail: "Tap Allow when Android Chrome asks to send notifications for Plane Alerts.",
      },
      {
        title: "Optional: Install full-screen app",
        detail: "Tap the 3-dot menu (⋮) in Chrome's top-right corner and select 'Install app' or 'Add to Home screen'.",
      },
      {
        title: "Verify Android notification channel",
        detail: "Tap 'Send Test Push Now' below. Your phone should vibrate and show the Plane Alerts card on the lock screen.",
      },
    ],
    tip: "If notifications don't pop up on Android, check Settings -> Apps -> Chrome -> Notifications.",
  },
  {
    id: "other_android",
    label: "Samsung / Firefox / Edge",
    deviceTag: "Android",
    icon: "globe",
    summary: "Standard W3C Web Push works natively on Samsung Internet, Firefox Mobile, and Microsoft Edge for Android.",
    steps: [
      {
        title: "Ensure HTTPS connection",
        detail: "Open Plane Alerts via https://planealerts.xtenrore.com (or pair your local LAN Pi to our cloud relay with zero port forwarding).",
      },
      {
        title: "Tap the browser menu -> Add page to Home screen",
        detail: "In Samsung Internet tap the bottom menu (≡) -> Add page to -> Home screen. In Firefox tap ⋮ -> Install.",
      },
      {
        title: "Enable Push & Send Test",
        detail: "Click 'Enable Native Push' below, allow permission, and verify with 'Send Test Push Now'.",
      },
    ],
    tip: "Make sure battery optimization isn't force-sleeping your browser in Android Settings.",
  },
  {
    id: "desktop",
    label: "Desktop (Chrome / Safari / Edge / Firefox)",
    deviceTag: "macOS · Win · Linux",
    icon: "desktop",
    summary: "Desktop browsers deliver OS Notification Center banners even when the Plane Alerts tab is closed.",
    steps: [
      {
        title: "Click 'Enable Native Push' below",
        detail: "Your browser will ask permission near the address bar. Click Allow.",
      },
      {
        title: "If previously blocked, click the lock/tune icon",
        detail: "Click the site settings icon to the left of the URL bar, change Notifications from Block to Allow, and reload.",
      },
      {
        title: "Check OS Do Not Disturb / Focus",
        detail: "Click 'Send Test Push Now' and confirm your browser is allowed in macOS Notifications or Windows Focus Assist.",
      },
    ],
    tip: "On macOS Safari 16+, native push works right in desktop Safari or via File -> Add to Dock.",
  },
];

function detectInitialGuide(): BrowserGuideId {
  const ua = navigator.userAgent.toLowerCase();
  const isIOS = /iphone|ipad|ipod/.test(ua);
  const isAndroid = /android/.test(ua);
  if (isIOS) {
    if (ua.includes("crios") || ua.includes("gsa/")) return "chrome_google_ios";
    return "safari_ios";
  }
  if (isAndroid) {
    if (ua.includes("samsungbrowser") || ua.includes("firefox") || ua.includes("edga")) return "other_android";
    return "chrome_android";
  }
  return "desktop";
}

export function PushGuideModal({
  open,
  onClose,
  onEnablePush,
  onSendTestPush,
  enabling,
  testing,
  activeCount,
  feedback,
}: {
  open: boolean;
  onClose: () => void;
  onEnablePush: () => Promise<void>;
  onSendTestPush: () => Promise<void>;
  enabling: boolean;
  testing: boolean;
  activeCount: number;
  feedback?: { tone: "success" | "error"; text: string } | null;
}) {
  const [selected, setSelected] = useState<BrowserGuideId>(() => detectInitialGuide());
  const guide = useMemo(() => GUIDES.find((g) => g.id === selected) || GUIDES[0], [selected]);

  const isSecure = typeof window !== "undefined" ? window.isSecureContext : false;
  const hasPush = typeof window !== "undefined" && "serviceWorker" in navigator && "PushManager" in window;
  const permission = typeof Notification !== "undefined" ? Notification.permission : "unsupported";
  const isStandalone =
    typeof window !== "undefined" &&
    (window.matchMedia("(display-mode: standalone)").matches ||
      (navigator as unknown as { standalone?: boolean }).standalone === true);

  return (
    <NativeDialog
      open={open}
      onClose={onClose}
      title="Guide me through — Native Push Setup"
      subtitle="Pick your browser below to get native Android, iPhone, or Desktop notifications with zero Telegram required."
    >
      {/* Live browser readiness status */}
      <div className="mb-5 flex flex-wrap items-center gap-2 rounded-xl border border-[#1e2d45] bg-[#09101f] p-3">
        <Badge tone={isSecure ? "success" : "warning"}>
          {isSecure ? <CheckCircle className="size-3.5" aria-hidden="true" /> : <AlertTriangle className="size-3.5" aria-hidden="true" />}
          {isSecure ? "HTTPS Ready" : "LAN HTTP Mode (Pair to Cloud for iOS/Android Push)"}
        </Badge>
        <Badge tone={permission === "granted" ? "success" : permission === "denied" ? "danger" : "neutral"}>
          Permission: {permission}
        </Badge>
        <Badge tone={isStandalone ? "brand" : "neutral"}>
          {isStandalone ? "Installed Home Screen PWA" : "Browser Tab"}
        </Badge>
        <Badge tone={activeCount > 0 ? "success" : "neutral"}>
          {activeCount} Connected Device{activeCount === 1 ? "" : "s"}
        </Badge>
      </div>

      {/* Browser selector */}
      <div className="mb-4">
        <div className="mb-2 text-xs font-medium uppercase tracking-wider text-[#9cb3cc]">
          1. Select your browser
        </div>
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3">
          {GUIDES.map((item) => {
            const active = item.id === selected;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setSelected(item.id)}
                className={`flex items-center gap-2.5 rounded-xl border px-3 py-2.5 text-left transition-colors cursor-pointer ${
                  active
                    ? "border-[#38bdf8] bg-[#38bdf8]/12 text-[#eef4fb]"
                    : "border-[#1e2d45] bg-[#101a2e] text-[#9cb3cc] hover:border-[#2e4466] hover:text-[#eef4fb]"
                }`}
              >
                {item.icon === "phone" ? (
                  <Phone01 className="size-4 shrink-0 text-[#38bdf8]" aria-hidden="true" />
                ) : item.icon === "desktop" ? (
                  <Monitor01 className="size-4 shrink-0 text-[#38bdf8]" aria-hidden="true" />
                ) : (
                  <Globe02 className="size-4 shrink-0 text-[#38bdf8]" aria-hidden="true" />
                )}
                <div className="min-w-0">
                  <div className="truncate text-xs font-semibold">{item.label}</div>
                  <div className="text-[11px] text-[#7e98b6]">{item.deviceTag}</div>
                </div>
              </button>
            );
          })}
        </div>
      </div>

      {/* Step-by-step instructions */}
      <div className="rounded-xl border border-[#1e2d45] bg-[#0a1222] p-4">
        <p className="text-sm text-[#c8d8ea]">{guide.summary}</p>
        <ol className="mt-4 space-y-3">
          {guide.steps.map((st, idx) => (
            <li key={st.title} className="flex gap-3">
              <span className="flex size-6 shrink-0 items-center justify-center rounded-full bg-[#38bdf8]/15 font-mono text-xs font-semibold text-[#38bdf8]">
                {idx + 1}
              </span>
              <div>
                <div className="flex items-center gap-1.5 text-sm font-semibold text-[#eef4fb]">
                  {st.title}
                  {st.title.toLowerCase().includes("share") ? (
                    <Share04 className="size-3.5 text-[#38bdf8]" aria-hidden="true" />
                  ) : null}
                </div>
                <p className="mt-0.5 text-xs leading-relaxed text-[#9cb3cc]">{st.detail}</p>
              </div>
            </li>
          ))}
        </ol>
        <div className="mt-4 rounded-lg border border-[#233654] bg-[#101c33] px-3 py-2 text-xs text-[#a9c2dd]">
          <strong className="text-[#eef4fb]">Tip:</strong> {guide.tip}
        </div>
      </div>

      {/* Live Action Footer */}
      {feedback ? (
        <div
          role={feedback.tone === "error" ? "alert" : "status"}
          className={`mt-4 flex items-center gap-2 rounded-xl border px-3.5 py-2.5 text-xs ${
            feedback.tone === "success"
              ? "border-emerald-400/45 bg-emerald-500/12 text-emerald-200"
              : "border-rose-400/45 bg-rose-500/12 text-rose-200"
          }`}
        >
          {feedback.tone === "success" ? (
            <CheckCircle className="size-4 shrink-0 text-emerald-400" aria-hidden="true" />
          ) : (
            <AlertTriangle className="size-4 shrink-0 text-rose-400" aria-hidden="true" />
          )}
          <span>{feedback.text}</span>
        </div>
      ) : null}

      <div className="mt-5 flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap gap-2">
          <Button onClick={() => void onEnablePush()} disabled={enabling || !isSecure || !hasPush}>
            <BellRinging01 className="size-4" aria-hidden="true" />
            {enabling ? "Connecting..." : "Enable Native Push"}
          </Button>
          <Button
            variant="secondary"
            onClick={() => void onSendTestPush()}
            disabled={testing || activeCount === 0}
          >
            {testing ? "Sending..." : "Send Test Push Now"}
          </Button>
        </div>
        <Button variant="ghost" onClick={onClose}>
          Close
        </Button>
      </div>
    </NativeDialog>
  );
}
