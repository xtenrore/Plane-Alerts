import { lazy, Suspense, useEffect } from "react";
import { BrowserRouter, Navigate, Route, Routes, useLocation } from "react-router-dom";
import { AuthProvider } from "@/lib/auth";
import { ToastProvider } from "@/ui/kit";
import { LandingPage } from "@/pages/landing";

const AuthPage = lazy(() => import("@/pages/AuthPage").then((m) => ({ default: m.AuthPage })));
const Developers = lazy(() => import("@/pages/Developers").then((m) => ({ default: m.Developers })));
const Dashboard = lazy(() => import("@/app/Dashboard").then((m) => ({ default: m.Dashboard })));
const AdminPage = lazy(() => import("@/admin/AdminPage").then((m) => ({ default: m.AdminPage })));

function ScrollTop() {
  const { pathname, hash } = useLocation();
  useEffect(() => { if (!hash) window.scrollTo(0, 0); }, [pathname, hash]);
  return null;
}
const Wait = () => <div className="page-wait" role="status"><span className="sr">Loading</span></div>;

export function App() {
  return (
    <BrowserRouter>
      <AuthProvider><ToastProvider>
        <ScrollTop />
        <Suspense fallback={<Wait />}>
          <Routes>
            <Route path="/" element={<LandingPage />} />
            <Route path="/developers" element={<Developers />} />
            <Route path="/auth" element={<AuthPage />} />
            <Route path="/setup" element={<AuthPage />} />
            <Route path="/app" element={<Dashboard />} />
            <Route path="/summaries" element={<Dashboard />} />
            <Route path="/settings/*" element={<Dashboard />} />
            <Route path="/admin-v7" element={<AdminPage />} />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </Suspense>
      </ToastProvider></AuthProvider>
    </BrowserRouter>
  );
}
