import React from "react";
import { createRoot } from "react-dom/client";
import "./player.css";
import { PlayerApp } from "./PlayerApp";

class PlayerErrorBoundary extends React.Component<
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
          background: "#08090d",
          color: "#f5f5f7",
        }}
      >
        <div style={{ maxWidth: 420, textAlign: "center", display: "grid", gap: 12 }}>
          <h2 style={{ margin: 0, fontSize: 18 }}>播放器页面出现异常</h2>
          <p style={{ margin: 0, fontSize: 13, opacity: 0.72 }}>{this.state.message}</p>
          <button
            type="button"
            className="pl-pill-btn"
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

const rootEl = document.getElementById("player-root");
if (rootEl) {
  createRoot(rootEl).render(
    <React.StrictMode>
      <PlayerErrorBoundary>
        <PlayerApp />
      </PlayerErrorBoundary>
    </React.StrictMode>
  );
}
