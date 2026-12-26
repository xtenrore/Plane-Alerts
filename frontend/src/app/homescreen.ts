/** Which browser is this, and how does it put a site on the Home Screen. */
export type Place = "ios_safari" | "ios_safari_new" | "ipad" | "ios_other" | "ios_inside" | "android_chrome" | "samsung" | "firefox" | "android_other" | "android_inside" | "desktop";
export type Art = { kind: "bar"; icon: "share" | "dots" | "vdots" | "menu"; at: "top" | "bottom" } | { kind: "list"; row: string; icon: "plus" | "share" | "install" | "browser" } | { kind: "home" } | { kind: "add" };
export interface Step { text: string; note?: string; art: Art }

export interface Where { ua: string; platform: string; touch: number }
const here = (): Where => ({ ua: navigator.userAgent, platform: navigator.platform, touch: navigator.maxTouchPoints });
const INSIDE = /FBAN|FBAV|FB_IAB|Instagram|Line\/|Snapchat|musical_ly|BytedanceWebview|TikTok|Twitter|LinkedInApp|Pinterest|WhatsApp|MicroMessenger/i;

export function whichPlace({ ua, platform, touch }: Where = here()): Place {
  const pad = /iPad/.test(ua) || (platform === "MacIntel" && touch > 1);
  if (pad || /iPhone|iPod/.test(ua)) {
    if (INSIDE.test(ua) || !/Safari\//.test(ua) || /GSA\//.test(ua)) return "ios_inside"; // a window inside another app has no Home Screen button
    if (/CriOS|FxiOS|EdgiOS|OPiOS|OPT\/|DuckDuckGo|Brave/.test(ua)) return "ios_other";
    return pad ? "ipad" : Number(/Version\/(\d+)/.exec(ua)?.[1] ?? 0) >= 26 ? "ios_safari_new" : "ios_safari";
  }
  if (/Android/.test(ua)) {
    if (INSIDE.test(ua) || /; wv\)/.test(ua)) return "android_inside";
    if (/SamsungBrowser/.test(ua)) return "samsung";
    if (/Firefox/.test(ua)) return "firefox";
    return /Chrome\//.test(ua) && !/OPR|EdgA|DuckDuckGo|YaBrowser|UCBrowser|Vivaldi/.test(ua) ? "android_chrome" : "android_other";
  }
  return "desktop";
}
export const isApple = (p: Place) => p.startsWith("ios") || p === "ipad";
/** Web push on an iPhone needs iOS 16.4. Safari still tells its real version, the system does not any more. */
export function tooOld({ ua }: Where = here()): boolean {
  const v = /Version\/(\d+)(?:\.(\d+))?/.exec(ua) ?? /OS (\d+)_(\d+)/.exec(ua);
  return Boolean(v && /iPhone|iPad|iPod/.test(ua) && Number(v[1]) + Number(v[2] ?? 0) / 100 < 16.04);
}

const row: Step = { text: "Scroll down and tap Add to Home Screen.", note: "Not there? Tap View More, or Edit Actions at the very bottom.", art: { kind: "list", row: "Add to Home Screen", icon: "plus" } };
const add: Step = { text: "Tap Add.", note: "If you see Open as Web App, leave it on.", art: { kind: "add" } };
const open: Step = { text: "Open Plane Alerts from the new icon.", note: "You may have to sign in once more there. Then setup goes on.", art: { kind: "home" } };
const share = (at: "top" | "bottom", text = "Tap the Share button."): Step => ({ text, art: { kind: "bar", icon: "share", at } });
export const STEPS: Record<Exclude<Place, "desktop">, Step[]> = {
  ios_safari: [share("bottom"), row, add, open],
  ios_safari_new: [{ text: "Tap the three dots next to the address, then Share.", note: "If you see the Share button already, tap that.", art: { kind: "bar", icon: "dots", at: "bottom" } }, row, add, open],
  ipad: [share("top", "Tap the Share button at the top right."), row, add, open],
  ios_other: [{ ...share("top", "Tap the Share button next to the address."), note: "In some browsers it is inside the menu." }, row, add, open],
  ios_inside: [{ text: "Open this page in Safari.", note: "You are inside another app. Look for Open in Safari in its menu, or copy the address below and paste it there.", art: { kind: "list", row: "Open in Safari", icon: "browser" } }, share("bottom", "In Safari, tap the Share button."), row, open],
  android_chrome: [{ text: "Tap the three dots at the top right.", art: { kind: "bar", icon: "vdots", at: "top" } }, { text: "Tap Add to Home screen, then Install.", note: "Some phones say Install app.", art: { kind: "list", row: "Add to Home screen", icon: "install" } }, open],
  samsung: [{ text: "Tap the menu at the bottom right.", art: { kind: "bar", icon: "menu", at: "bottom" } }, { text: "Tap Add page to, then Home screen.", art: { kind: "list", row: "Add page to", icon: "plus" } }, open],
  firefox: [{ text: "Tap the three dots next to the address.", art: { kind: "bar", icon: "vdots", at: "top" } }, { text: "Tap Install, or Add to Home screen.", art: { kind: "list", row: "Install", icon: "install" } }, open],
  android_other: [{ text: "Open the menu of your browser.", art: { kind: "bar", icon: "vdots", at: "top" } }, { text: "Tap Add to Home screen.", note: "Some browsers say Add to phone or Install app.", art: { kind: "list", row: "Add to Home screen", icon: "plus" } }, open],
  android_inside: [{ text: "Open this page in your browser.", note: "You are inside another app. Look for Open in browser in its menu, or copy the address below.", art: { kind: "list", row: "Open in browser", icon: "browser" } }, { text: "There, open the menu and tap Add to Home screen.", art: { kind: "list", row: "Add to Home screen", icon: "install" } }, open],
};
