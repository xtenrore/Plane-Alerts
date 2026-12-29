import { Component, lazy, type ReactNode, Suspense, useEffect } from "react";
import { BrowserRouter, Navigate, Route, Routes, useLocation } from "react-router-dom";
import { apiGet, pauseMs } from "@/lib/api";
import { AuthProvider } from "@/lib/auth";
import { Button, Empty, ToastProvider } from "@/ui/kit";
import { Away } from "@/ui/Away";
import { Wait } from "@/ui/Wait";
import { LandingPage } from "@/pages/landing";

/** After an update the parts of the old version are gone. The page then loads itself again, once the server answers. */
async function startOver(e: unknown): Promise<never> {
  let last = 0; try { last = Number(sessionStorage.getItem("pa-over")); sessionStorage.setItem("pa-over", String(Date.now())); } catch { throw e; }
  if (Date.now() - last < 60_000) throw e;
  for (let n = 0; ; n++) {
    try { await apiGet("/api/v7/auth/config"); break; } catch { await new Promise((r) => setTimeout(r, pauseMs(n))); }
  }
  location.reload();
  return new Promise<never>(() => {});
}
const part = <T,>(load: () => Promise<T>) => load().catch(startOver);
const AuthPage = lazy(() => part(() => import("@/pages/AuthPage")).then((m) => ({ default: m.AuthPage })));
const Developers = lazy(() => part(() => import("@/pages/Developers")).then((m) => ({ default: m.Developers })));
const Legal = lazy(() => part(() => import("@/pages/Legal")).then((m) => ({ default: m.Legal })));
const Dashboard = lazy(() => part(() => import("@/app/Dashboard")).then((m) => ({ default: m.Dashboard })));
const AdminPage = lazy(() => part(() => import("@/admin/AdminPage")).then((m) => ({ default: m.AdminPage })));

function ScrollTop() {
  const { pathname, hash } = useLocation();
  useEffect(() => { if (!hash) window.scrollTo(0, 0); }, [pathname, hash]);
  return null;
}
class Stopped extends Component<{ children: ReactNode }, { bad: boolean }> {
  state = { bad: false };
  static getDerivedStateFromError() { return { bad: true }; }
  render() { return this.state.bad ? <div className="page-wait"><Empty title="This page stopped working" action={<Button onClick={() => location.reload()}>Load it again</Button>}>Your settings are safe on the server.</Empty></div> : this.props.children; }
}

export function App() {
  return (
    <BrowserRouter>
      <AuthProvider><ToastProvider>
        <ScrollTop /><Away />
        <Stopped><Suspense fallback={<Wait />}>
          <Routes>
            <Route path="/" element={<LandingPage />} />
            <Route path="/developers" element={<Developers />} />
            {["/privacy", "/terms", "/kvkk", "/cookies", "/data-deletion", "/contact"].map((p) => <Route key={p} path={p} element={<Legal />} />)}
            <Route path="/auth" element={<AuthPage />} />
            <Route path="/setup" element={<AuthPage />} />
            <Route path="/app" element={<Dashboard />} />
            <Route path="/summaries" element={<Dashboard />} />
            <Route path="/settings/*" element={<Dashboard />} />
            <Route path="/admin-v7" element={<AdminPage />} />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </Suspense></Stopped>
      </ToastProvider></AuthProvider>
    </BrowserRouter>
  );
}
