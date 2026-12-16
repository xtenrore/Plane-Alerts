import React from "react";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { AuthProvider } from "@/providers/auth-context";
import { LandingPage } from "@/pages/landing-page";
import { AuthPage } from "@/pages/auth-page";
import { DashboardPage } from "@/pages/dashboard-page";
import { AdminPage } from "@/pages/admin-page";

export function App() {
  return (
    <BrowserRouter>
      <AuthProvider>
        <Routes>
          <Route path="/" element={<LandingPage />} />
          <Route path="/auth" element={<AuthPage />} />
          <Route path="/setup" element={<AuthPage />} />
          <Route path="/app" element={<DashboardPage />} />
          <Route path="/summaries" element={<DashboardPage />} />
          <Route path="/settings/*" element={<DashboardPage />} />
          <Route path="/admin-v7" element={<AdminPage />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </AuthProvider>
    </BrowserRouter>
  );
}
