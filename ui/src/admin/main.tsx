import React from "react";
import { createRoot } from "react-dom/client";
import "./styles/editorial.css";
import { installAdminPluginHost } from "./lib/pluginHost";
import { App } from "./App";

class AdminErrorBoundary extends React.Component<
  { children: React.ReactNode },
  { hasError: boolean; message: string }
> {
  state = { hasError: false, message: "" };

  static getDerivedStateFromError(error: unknown) {
    return {
      hasError: true,
      message: error instanceof Error ? error.message : String(error || "未知渲染异常"),
    };
  }

  render() {
    if (!this.state.hasError) return this.props.children;
    return (
      <div
        style={{
          minHeight: "100vh",
          display: "grid",
          placeItems: "center",
          padding: 24,
          background: "#0d0e12",
          color: "#f5f5f7",
        }}
      >
        <div className="ed-cell" style={{ maxWidth: 440, textAlign: "center", display: "grid", gap: 12 }}>
          <h2 style={{ margin: 0, fontSize: 18 }}>管理后台页面出现异常</h2>
          <p style={{ margin: 0, fontSize: 13, color: "var(--ink-soft)" }}>{this.state.message}</p>
          <button
            type="button"
            className="ed-btn ed-btn--primary"
            style={{ justifySelf: "center" }}
            onClick={() => window.location.reload()}
          >
            刷新页面
          </button>
        </div>
      </div>
    );
  }
}

installAdminPluginHost();

const rootEl = document.getElementById("admin-root");
if (rootEl) {
  createRoot(rootEl).render(
    <React.StrictMode>
      <AdminErrorBoundary>
        <App />
      </AdminErrorBoundary>
    </React.StrictMode>
  );
}
